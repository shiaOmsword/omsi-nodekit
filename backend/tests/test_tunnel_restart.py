import json
from types import SimpleNamespace

import pytest

from app.agent.tunnel_errors import TunnelPreflightError
from app.agent.tunnel_restart import TunnelRestarter
from app.entities import Node


@pytest.fixture
def migration(tmp_path, node, renderer):
    data = node.model_dump()
    data["panel"]["installation"] = "managed"
    data["tunnels"] = [{"name": "nd", "host": "203.0.113.10", "ssh_port": 2222}]
    previous = Node.model_validate(data)
    data["tunnels"][0]["host"] = "203.0.113.20"
    current = Node.model_validate(data)

    unit = "omsi-test-node-nd.service"
    path = tmp_path / unit
    old_content = renderer.tunnel_unit(previous, 0)
    new_content = renderer.tunnel_unit(current, 0)
    path.write_text(old_content, encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps({"node": previous.export_config(), "other": "preserved"}), encoding="utf-8"
    )
    state = SimpleNamespace(
        active=True, trusted=True, fail=False, calls=[], checks=[], new=new_content
    )

    def command(args):
        state.calls.append(args)
        if args[:2] == ["systemctl", "show"]:
            return {"FragmentPath": str(path), "DropInPaths": "", "NeedDaemonReload": "no"}[args[3]]
        if args[:2] == ["systemctl", "restart"]:
            state.active = not (state.fail and path.read_text(encoding="utf-8") == state.new)
        if args[:2] == ["systemctl", "stop"]:
            state.active = False
        return ""

    def status(args):
        state.checks.append(args)
        if args[:2] == ["test", "-L"]:
            return 1
        if args[:2] == ["test", "-e"]:
            return 0
        if "ssh-keygen" in args:
            return 0 if state.trusted else 1
        if "is-active" in args:
            return 0 if state.active else 1
        if "is-enabled" in args:
            return 0
        raise AssertionError(args)

    context = SimpleNamespace(
        node=current.export_config(),
        directory=lambda: tmp_path,
        unit=lambda name: f"omsi-test-node-{name}.service",
        policy={
            **renderer.policy.model_dump(),
            "unit_directory": str(tmp_path),
            "readiness_attempts": 1,
            "readiness_interval": 0,
        },
        discovery={"metadata_bytes": 100000},
        payload={
            "files": {unit: new_content},
            "options": {"tunnel_restart": {"names": ["nd"]}},
            "runtime": {"tunnel_ssh": renderer.ssh.model_dump()},
        },
        command=command,
        status=status,
        emit=lambda *args: None,
    )
    host = SimpleNamespace(require_endpoint=lambda *args: None, port_open=lambda port: state.active)
    return SimpleNamespace(
        restarter=TunnelRestarter(context, host),
        state=state,
        context=context,
        unit=unit,
        path=path,
        manifest=manifest,
        old=old_content,
        new=new_content,
        renderer=renderer,
    )


def test_host_migration_updates_owned_unit_and_manifest(migration):
    m = migration
    m.restarter.apply()
    assert m.path.read_text(encoding="utf-8") == m.new
    saved = json.loads(m.manifest.read_bytes())
    assert saved["node"]["tunnels"] == m.context.node["tunnels"]
    assert saved["other"] == "preserved"
    assert ["systemctl", "daemon-reload"] in m.state.calls
    assert ["systemctl", "restart", m.unit] in m.state.calls
    assert any("[203.0.113.20]:2222" in args for args in m.state.checks)
    assert not any("enable" in args or "disable" in args for args in m.state.calls)

    before = m.manifest.read_bytes()
    m.state.calls.clear()
    m.restarter.apply()
    assert ["systemctl", "restart", m.unit] in m.state.calls
    assert ["systemctl", "daemon-reload"] not in m.state.calls
    assert m.manifest.read_bytes() == before


@pytest.mark.parametrize("reason", ["unknown_key", "operator_unit", "mismatched_payload"])
def test_migration_rejects_untrusted_or_unowned_changes(migration, reason):
    m = migration
    if reason == "unknown_key":
        m.state.trusted = False
    elif reason == "operator_unit":
        m.path.write_text(m.old + "# operator edit\n", encoding="utf-8")
    else:
        m.context.node["tunnels"][0]["target_port"] = 8443
    before = m.path.read_bytes(), m.manifest.read_bytes()
    with pytest.raises(TunnelPreflightError):
        m.restarter.apply()
    assert (m.path.read_bytes(), m.manifest.read_bytes()) == before
    assert not any(args[:2] == ["systemctl", "restart"] for args in m.state.calls)
    assert ["systemctl", "daemon-reload"] not in m.state.calls


def test_failed_host_migration_restores_previous_unit(migration):
    m = migration
    before = m.manifest.read_bytes()
    m.state.fail = True
    with pytest.raises(RuntimeError):
        m.restarter.apply()
    assert m.path.read_text(encoding="utf-8") == m.old
    assert m.manifest.read_bytes() == before
    assert m.state.active
    assert m.state.calls.count(["systemctl", "restart", m.unit]) == 2


@pytest.mark.parametrize(
    "changes",
    [
        {"ssh_port": 22},
        {"ssh_port": 2200},
        {"user": "new-user"},
        {"target_port": 8443},
        {"identity_file": "/home/omsi/.ssh/new-key"},
        {"known_hosts_file": "/home/omsi/.ssh/known-hosts-new"},
        {"host_key_policy": "accept-new"},
        {
            "ssh_port": 2223,
            "user": "new-user",
            "identity_file": "/home/new-user/.ssh/new-key",
            "known_hosts_file": "/home/new-user/.ssh/known_hosts",
            "host_key_policy": "accept-new",
            "target_port": 8443,
        },
    ],
)
def test_migration_accepts_connection_settings(migration, changes):
    m = migration
    m.context.node["tunnels"][0].update(changes)
    new = Node.model_validate(m.context.node)
    m.new = m.state.new = m.context.payload["files"][m.unit] = m.renderer.tunnel_unit(new, 0)
    m.restarter.apply()
    assert m.path.read_text() == m.new
    assert json.loads(m.manifest.read_bytes())["node"]["tunnels"] == m.context.node["tunnels"]
    tunnel = m.context.node["tunnels"][0]
    endpoint = (
        tunnel["host"] if tunnel["ssh_port"] == 22 else f"[{tunnel['host']}]:{tunnel['ssh_port']}"
    )
    assert [
        "runuser",
        "-u",
        tunnel["user"],
        "--",
        "ssh-keygen",
        "-F",
        endpoint,
        "-f",
        tunnel["known_hosts_file"],
    ] in m.state.checks
    assert not any("enable" in args or "disable" in args for args in m.state.calls)
