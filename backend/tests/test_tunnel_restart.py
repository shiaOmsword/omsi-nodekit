import copy
import json
from types import SimpleNamespace

import pytest

from app.agent.tunnel_errors import TunnelPreflightError
from app.agent.tunnel_manager import loopback_outbound, routed_template
from app.agent.tunnel_pool import pool_template
from app.agent.tunnel_restart import TunnelRestarter
from app.entities import Node
from tests.test_tunnels import template


@pytest.fixture
def migration(tmp_path, node, renderer, monkeypatch):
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
        active=True,
        trusted=True,
        fail=False,
        calls=[],
        checks=[],
        new=new_content,
        authenticated=[],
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
    monkeypatch.setattr(
        "app.agent.tunnel_restart.strict_authenticate",
        lambda context, tunnel: state.authenticated.append(copy.deepcopy(tunnel)),
    )
    host = SimpleNamespace(require_endpoint=lambda *args: None, port_open=lambda port: state.active)
    return SimpleNamespace(
        restarter=TunnelRestarter(context, host),
        state=state,
        context=context,
        host=host,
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
    assert m.state.authenticated == m.context.node["tunnels"]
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
    original_unit = m.old.replace("\n", "\r\n").encode("utf-8")
    m.path.write_bytes(original_unit)
    m.state.fail = True
    with pytest.raises(RuntimeError):
        m.restarter.apply()
    assert m.path.read_bytes() == original_unit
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


def set_changes(m, **changes):
    m.context.node["tunnels"][0].update(changes)
    new = Node.model_validate(m.context.node)
    m.new = m.state.new = m.context.payload["files"][m.unit] = m.renderer.tunnel_unit(new, 0)


@pytest.mark.parametrize("foreign_edit", [False, True])
def test_restart_upgrades_exact_legacy_tls_unit(migration, foreign_edit):
    m = migration
    set_changes(m, tls={"port": 4444, "server_name": "exit.example.test", "ca_file": "/etc/ca.pem"})
    manifest = json.loads(m.manifest.read_bytes())
    manifest["node"]["tunnels"] = copy.deepcopy(m.context.node["tunnels"])
    m.manifest.write_text(json.dumps(manifest), encoding="utf-8")
    legacy = m.new.replace(" -nocommands ", " ", 1)
    if foreign_edit:
        legacy += "# operator edit\n"
    m.path.write_text(legacy, encoding="utf-8")

    if foreign_edit:
        with pytest.raises(TunnelPreflightError):
            m.restarter.apply()
        assert m.path.read_text(encoding="utf-8") == legacy
        assert not any(args[:2] == ["systemctl", "restart"] for args in m.state.calls)
    else:
        m.restarter.apply()
        assert m.path.read_text(encoding="utf-8") == m.new
        assert m.state.authenticated == m.context.node["tunnels"]
        assert ["systemctl", "daemon-reload"] in m.state.calls
        assert ["systemctl", "restart", m.unit] in m.state.calls


@pytest.fixture
def port_migration(migration, monkeypatch):
    m = migration
    set_changes(m, local_port=16443)
    state = SimpleNamespace(config=template(), calls=[], probed=[], verified=[], fail=None)

    def request(path, data=None, **kwargs):
        state.calls.append(path)
        if path == "xray/":
            return {"xraySetting": copy.deepcopy(state.config)}
        if path == "inbounds/list":
            return [{"id": 1, "tag": "in-xhttp"}]
        if path == "xray/update":
            state.config = json.loads(data["xraySetting"])
        if path == "server/restartXrayService" and state.fail == "restart":
            state.fail = None
            raise RuntimeError("restart failed")

    manager = m.restarter.manager
    manager.database = SimpleNamespace(snapshot=lambda *args: None)
    manager.inspector = SimpleNamespace(database=lambda: m.path.parent / "x-ui.db")
    monkeypatch.setattr(
        "app.agent.xray_change.managed_api", lambda *args: SimpleNamespace(request=request)
    )

    def probe(outbound):
        state.probed.append(outbound)
        if state.fail == "probe":
            raise TunnelPreflightError("probe failed")

    def verify(proposed, **kwargs):
        assert state.config == proposed
        state.verified.append(kwargs)
        if state.fail == "runtime":
            raise TunnelPreflightError("runtime failed")

    monkeypatch.setattr(manager, "probe", probe)
    monkeypatch.setattr(manager, "verify", verify)
    monkeypatch.setattr(manager, "verify_return_traffic", probe)
    m.xray = state
    return m


def owned_single(m, *, flat=False, routed=True):
    state = m.xray
    if flat:
        state.config["outbounds"][-1]["settings"] = {
            "address": "203.0.113.12",
            "port": 443,
            "id": "private-uuid",
            "flow": "xtls-rprx-vision",
        }
    old = json.loads(m.manifest.read_bytes())["node"]["tunnels"][0]
    state.config, outbound, rule = routed_template(
        state.config, "exit", old, "ssh-test-node-nd", "in-xhttp" if routed else None
    )
    record = {
        "source_tag": "exit",
        "outbound": outbound,
        "rule": rule,
        "inbound_id": 1 if routed else None,
        "inbound_ids": [1] if routed else [],
    }
    path = m.path.parent / "tunnel-nd.json"
    path.write_text(json.dumps(record))
    return path, record


@pytest.mark.parametrize("flat,routed", [(False, True), (True, True), (False, False)])
def test_local_port_migration_changes_only_owned_outbound(port_migration, flat, routed):
    m = port_migration
    path, record = owned_single(m, flat=flat, routed=routed)
    previous = copy.deepcopy(m.xray.config)
    m.restarter.apply()
    expected = loopback_outbound(record["outbound"], "ssh-test-node-nd", 16443)
    assert m.xray.config == {**previous, "outbounds": previous["outbounds"][:-1] + [expected]}
    assert json.loads(path.read_bytes()) == {**record, "outbound": expected}
    assert m.xray.probed == [expected, expected]
    assert m.xray.calls.count("xray/update") == 1
    assert m.xray.calls.count("server/restartXrayService") == 1
    assert m.path.read_text() == m.new
    assert json.loads(m.manifest.read_bytes())["node"]["tunnels"] == m.context.node["tunnels"]


def test_local_port_migration_without_owned_outbound_does_not_restart_xray(port_migration):
    m = port_migration
    original = copy.deepcopy(m.xray.config)
    m.restarter.apply()
    assert m.xray.config == original
    assert "xray/update" not in m.xray.calls
    assert "server/restartXrayService" not in m.xray.calls
    assert m.path.read_text() == m.new


def test_local_port_migration_preserves_pool_and_other_member(port_migration):
    m = port_migration
    first = json.loads(m.manifest.read_bytes())["node"]["tunnels"][0]
    second = {**first, "name": "other", "local_port": 17443}
    m.context.node["tunnels"].append(second)
    manifest = json.loads(m.manifest.read_bytes())
    manifest["node"]["tunnels"].append(second)
    m.manifest.write_text(json.dumps(manifest))
    m.xray.config, record = pool_template(
        m.xray.config, "exit", "test-node", "nd-pool", [first, second], "in-xhttp"
    )
    record.update(pool_name="nd-pool", inbound_id=1, inbound_ids=[1])
    path = m.path.parent / "pool-nd-pool.json"
    path.write_text(json.dumps(record))
    previous = copy.deepcopy(m.xray.config)
    m.restarter.apply()
    saved = json.loads(path.read_bytes())
    expected = loopback_outbound(record["outbounds"][0], record["outbounds"][0]["tag"], 16443)
    assert saved == {**record, "outbounds": [expected, record["outbounds"][1]]}
    assert m.xray.config == {
        **previous,
        "outbounds": previous["outbounds"][:-2] + [expected, record["outbounds"][1]],
    }
    assert m.xray.probed == [expected, expected]


@pytest.mark.parametrize("failure", ["probe", "restart", "runtime", "service"])
def test_failed_port_migration_rolls_back_unit_xray_and_metadata(port_migration, failure):
    m = port_migration
    path, _ = owned_single(m)
    original = copy.deepcopy(m.xray.config)
    before = m.path.read_bytes(), m.manifest.read_bytes(), path.read_bytes()
    if failure == "service":
        m.state.fail = True
    else:
        m.xray.fail = failure
    with pytest.raises((RuntimeError, TunnelPreflightError)):
        m.restarter.apply()
    assert (m.path.read_bytes(), m.manifest.read_bytes(), path.read_bytes()) == before
    assert m.xray.config == original
    assert m.state.active


@pytest.mark.parametrize("reason", ["busy", "unowned", "drift", "metadata"])
def test_local_port_migration_refuses_conflicts_before_restart(port_migration, reason):
    m = port_migration
    path, record = owned_single(m)
    if reason == "busy":

        def busy(*args):
            raise RuntimeError("port busy")

        m.host.require_endpoint = busy
    elif reason == "unowned":
        m.xray.config["outbounds"].append(
            loopback_outbound(record["outbound"], "operator-owned", 15443)
        )
    elif reason == "drift":
        m.xray.config["outbounds"][-1]["streamSettings"]["realitySettings"]["serverName"] = (
            "changed"
        )
    else:
        path.write_text("{}")
    before = m.path.read_bytes(), m.manifest.read_bytes(), path.read_bytes()
    with pytest.raises(TunnelPreflightError):
        m.restarter.apply()
    assert (m.path.read_bytes(), m.manifest.read_bytes(), path.read_bytes()) == before
    assert not any(args[:2] == ["systemctl", "restart"] for args in m.state.calls)
    assert "xray/update" not in m.xray.calls


def test_migration_authentication_failure_leaves_working_unit(migration, monkeypatch):
    m = migration
    set_changes(m, host_key_policy="accept-new")

    def fail(*args):
        raise TunnelPreflightError("strict authentication failed")

    monkeypatch.setattr("app.agent.tunnel_restart.strict_authenticate", fail)
    before = m.path.read_bytes(), m.manifest.read_bytes()
    with pytest.raises(TunnelPreflightError):
        m.restarter.apply()
    assert (m.path.read_bytes(), m.manifest.read_bytes()) == before
    assert not any(args[:2] == ["systemctl", "restart"] for args in m.state.calls)


def test_authentication_arguments_reject_first_contact_even_when_accept_new(migration):
    from app.agent.tunnel_unit import ssh_arguments

    m = migration
    set_changes(m, ssh_port=2223, host_key_policy="accept-new")
    tunnel = m.context.node["tunnels"][0]
    args = ssh_arguments(
        tunnel,
        m.context.policy,
        m.context.payload["runtime"]["tunnel_ssh"],
        strict=True,
        control_master=True,
    )
    assert "StrictHostKeyChecking=yes" in args
    assert "StrictHostKeyChecking=accept-new" not in args
    assert "BatchMode=yes" in args
    assert "ControlMaster=yes" in args
    assert args[args.index("-p") + 1] == "2223"


def test_failed_manifest_write_rolls_back_owned_outbound(port_migration, monkeypatch):
    from app.agent.xray_change import XrayChange

    m = port_migration
    path, _ = owned_single(m)
    original = copy.deepcopy(m.xray.config)
    before = m.path.read_bytes(), m.manifest.read_bytes(), path.read_bytes()
    write = XrayChange.write

    def fail_manifest(self, path, raw, value):
        if path == m.manifest:
            raise OSError("manifest write failure")
        return write(self, path, raw, value)

    monkeypatch.setattr(XrayChange, "write", fail_manifest)
    with pytest.raises(OSError):
        m.restarter.apply()
    assert (m.path.read_bytes(), m.manifest.read_bytes(), path.read_bytes()) == before
    assert m.xray.config == original
    assert m.state.active


@pytest.mark.parametrize("connected", [True, False])
def test_strict_authentication_uses_private_control_socket(migration, monkeypatch, connected):
    import signal
    import sys

    from app.agent import tunnel_auth

    m = migration
    set_changes(m, host_key_policy="accept-new")
    launch = []
    check = []
    killed = []
    proc = SimpleNamespace(
        pid=1234, poll=lambda: None if connected else 255, wait=lambda **kwargs: None
    )
    monkeypatch.setitem(
        sys.modules,
        "pwd",
        SimpleNamespace(getpwnam=lambda user: SimpleNamespace(pw_uid=1000, pw_gid=1000)),
    )
    monkeypatch.setattr(tunnel_auth.os, "chown", lambda *args: None, raising=False)
    monkeypatch.setattr(tunnel_auth.os, "killpg", lambda *args: killed.append(args), raising=False)
    monkeypatch.setattr(tunnel_auth.Path, "is_socket", lambda self: True)
    monkeypatch.setattr(
        tunnel_auth.subprocess,
        "Popen",
        lambda args, **kwargs: launch.append((args, kwargs)) or proc,
    )
    m.context.status = lambda args: check.append(args) or 0
    tunnel = m.context.node["tunnels"][0]
    if connected:
        tunnel_auth.strict_authenticate(m.context, tunnel)
        assert killed == [(1234, signal.SIGTERM)]
        assert check and "-O" in check[0] and "check" in check[0]
    else:
        with pytest.raises(TunnelPreflightError):
            tunnel_auth.strict_authenticate(m.context, tunnel)
        assert not check
    args, kwargs = launch[0]
    assert args[:4] == ["runuser", "-u", tunnel["user"], "--"]
    assert args[-1] == f"{tunnel['user']}@{tunnel['host']}"
    assert "StrictHostKeyChecking=yes" in args
    assert "GlobalKnownHostsFile=none" in args
    assert "UpdateHostKeys=no" in args
    assert "-N" in args and "-T" in args and "-L" not in args and "-f" not in args
    assert kwargs["start_new_session"] is True


def set_tls_migration(migration, tls):
    m = migration
    manifest = json.loads(m.manifest.read_bytes())
    # Simulate a manifest written before TLS support existed.
    manifest["node"]["tunnels"][0].pop("tls", None)
    m.manifest.write_text(json.dumps(manifest), encoding="utf-8")
    desired = copy.deepcopy(manifest["node"])
    desired["tunnels"][0]["tls"] = tls
    current = Node.model_validate(desired)
    m.context.node = current.export_config()
    m.new = m.renderer.tunnel_unit(current, 0)
    m.state.new = m.new
    m.context.payload["files"][m.unit] = m.new


def test_transport_migration_reuses_same_ssh_identity_and_local_port(migration):
    m = migration
    tls = {"port": 4443, "server_name": "exit.example.com", "ca_file": "/etc/nodekit/ca.pem"}
    set_tls_migration(m, tls)
    m.restarter.apply()
    assert m.path.read_text(encoding="utf-8") == m.new
    assert "ProxyCommand=" in m.new
    assert json.loads(m.manifest.read_bytes())["node"]["tunnels"][0]["tls"] == tls
    assert m.state.authenticated[-1]["tls"] == tls
    assert any("[203.0.113.10]:2222" in args for args in m.state.checks)

    current = copy.deepcopy(m.context.node)
    current["tunnels"][0]["tls"] = None
    direct = Node.model_validate(current)
    m.context.node = direct.export_config()
    m.context.payload["files"][m.unit] = m.renderer.tunnel_unit(direct, 0)
    m.restarter.apply()
    assert m.path.read_text(encoding="utf-8") == m.old
    assert json.loads(m.manifest.read_bytes())["node"]["tunnels"][0]["tls"] is None


def test_transport_migration_failure_preserves_direct_tunnel(migration):
    m = migration
    set_tls_migration(m, {"port": 4443, "server_name": "exit.example.com"})
    before = m.path.read_bytes(), m.manifest.read_bytes()
    m.state.fail = True
    with pytest.raises(RuntimeError):
        m.restarter.apply()
    assert (m.path.read_bytes(), m.manifest.read_bytes()) == before
    assert m.state.active
