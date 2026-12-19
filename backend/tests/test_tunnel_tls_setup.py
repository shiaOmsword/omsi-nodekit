import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.agent import tls_pki, tunnel_tls_setup
from app.agent.tunnel_tls_setup import TLSListener, public_certificate
from app.config import Limits
from app.entities import ExecutionEvent, NodeFactory, StoredNode
from app.entities.network import TunnelTLSRequest
from app.services.tunnel_tls import TunnelTLSOperation, resolve_tls
from framework.entities import (
    ConflictError,
    EntityFactory,
    InfrastructureError,
    JsonCodec,
    ValidationError,
    YamlCodec,
)


@pytest.fixture
def setup():
    codec = YamlCodec()
    factory = NodeFactory(EntityFactory(codec, JsonCodec()), Limits())
    node = {
        "id": "ingress",
        "name": "Ingress",
        "ssh": {"host": "203.0.113.10", "sudo": True, "sudo_password": "secret"},
        "tunnels": [
            {
                "name": "nd-1",
                "host": "203.0.113.20",
                "local_port": 15001,
                "tls": {
                    "port": 4443,
                    "server_name": "exit.example.test",
                    "ca_file": "/etc/nodekit/tls/test.pem",
                },
            },
            {"name": "nd-2", "host": "203.0.113.20", "local_port": 15002},
        ],
    }
    exit_config = {
        "id": "exit",
        "name": "Exit",
        "ssh": {"host": "203.0.113.20"},
        "panel": {"installation": "auto"},
    }

    class Repository:
        def __init__(self):
            self.records = {
                doc["id"]: StoredNode.create(factory.from_yaml(codec.dumps(doc)), codec.dumps(doc))
                for doc in (node, exit_config)
            }

        def get(self, node_id):
            return self.records[node_id]

        def save_if_revision(self, stored, revision):
            assert self.get(stored.id).revision == revision
            self.records[stored.id] = stored

    repo = Repository()
    request = {
        "name": "nd-2",
        "exit_node_id": "exit",
        "exit_revision": repo.get("exit").revision,
    }
    return SimpleNamespace(
        codec=codec,
        factory=factory,
        repo=repo,
        node=factory.from_yaml(repo.get("ingress").yaml),
        request=request,
    )


class Executor:
    def __init__(self, fail=False, certificate="public"):
        self.calls = []
        self.fail, self.certificate = fail, certificate

    def execute(self, node, action, backup, options):
        self.calls.append((node, action, options))
        if action == "tunnel_tls_listener" and self.certificate:
            yield ExecutionEvent(certificate=self.certificate)
        elif action == "tunnel_tls_apply" and self.fail:
            raise RuntimeError("authentication failed")
        else:
            yield ExecutionEvent(message="ready")


def run(setup, executor, **request):
    return list(
        TunnelTLSOperation(setup.repo, setup.factory, executor, setup.codec).run(
            setup.node,
            {
                "source_revision": setup.repo.get("ingress").revision,
                "tunnel_tls": {**setup.request, **request},
            },
        )
    )


def test_reuse_only_contacts_ingress_and_updates_one_tunnel(setup):
    executor = Executor()
    original = setup.codec.loads(setup.repo.get("ingress").yaml)
    run(setup, executor, reuse_name="nd-1")
    assert len(executor.calls) == 1
    updated, action, options = executor.calls[0]
    assert action == "tunnel_tls_apply"
    assert options == {"tunnel_restart": {"names": ["nd-2"]}, "certificate": None}
    assert updated.tunnels[0] == setup.node.tunnels[0]
    assert updated.tunnels[1].tls == setup.node.tunnels[0].tls
    stored = setup.codec.loads(setup.repo.get("ingress").yaml)
    original["tunnels"][1]["tls"] = original["tunnels"][0]["tls"]
    assert stored == original  # Preserve credentials and all unrelated settings.


def test_failed_apply_does_not_save_yaml(setup):
    before = setup.repo.get("ingress")
    with pytest.raises(RuntimeError, match="authentication failed"):
        run(setup, Executor(fail=True), reuse_name="nd-1")
    assert setup.repo.get("ingress") == before


def test_new_listener_transfers_only_certificate_and_keeps_ssh_port(setup):
    executor = Executor()
    run(
        setup,
        executor,
        port=4444,
        server_name="new.example.test",
        source_ip="8.8.8.8",
    )
    exit_node, action, options = executor.calls[0]
    assert exit_node.id == "exit"
    assert action == "tunnel_tls_listener"
    assert options["tls_listener"]["ssh_port"] == 22
    ingress, action, options = executor.calls[1]
    assert action == "tunnel_tls_apply"
    assert options["certificate"] == "public"
    assert ingress.tunnels[1].tls.ca_file == "/etc/nodekit/tls/exit-4444.pem"
    assert ingress.tunnels[1].ssh_port == 22
    assert ingress.tunnels[1].local_port == 15002


def test_missing_certificate_prevents_source_mutation(setup):
    executor = Executor(certificate=None)
    original = setup.repo.get("ingress")
    with pytest.raises(InfrastructureError, match="certificate"):
        run(setup, executor, port=4444, server_name="new.example.test", source_ip="8.8.8.8")
    assert len(executor.calls) == 1
    assert setup.repo.get("ingress") == original


def test_reuse_rejects_different_ssh_port_and_stale_exit(setup):
    target = setup.node.tunnels[1].model_copy(update={"ssh_port": 2222})
    node = setup.node.model_copy(update={"tunnels": [setup.node.tunnels[0], target]})
    with pytest.raises(ValidationError):
        resolve_tls(
            setup.repo,
            setup.factory,
            node,
            TunnelTLSRequest(**setup.request, reuse_name="nd-1"),
        )
    with pytest.raises(ConflictError):
        resolve_tls(
            setup.repo,
            setup.factory,
            setup.node,
            TunnelTLSRequest(**{**setup.request, "exit_revision": "a" * 64}, reuse_name="nd-1"),
        )


def test_new_listener_cannot_replace_existing_tunnel_tls_endpoint(setup):
    with pytest.raises(ValidationError):
        resolve_tls(
            setup.repo,
            setup.factory,
            setup.node,
            TunnelTLSRequest(
                **setup.request, port=4443, server_name="new.example.test", source_ip="8.8.8.8"
            ),
        )


def test_request_cannot_mix_reuse_and_provision(setup):
    with pytest.raises(ValueError):
        TunnelTLSRequest(**setup.request, reuse_name="nd-1", port=4443)


def test_certificate_channel_rejects_private_keys():
    with pytest.raises(RuntimeError, match="certificate"):
        public_certificate("-----BEGIN PRIVATE KEY-----\nAA==\n-----END PRIVATE KEY-----\n")


@pytest.fixture
def ca_path(tmp_path, monkeypatch):
    folder = tmp_path / "nodekit" / "tls"
    monkeypatch.setattr(tunnel_tls_setup, "CA_DIRECTORY", folder)
    # The CI runner is not root; preserve real mkdir/chmod while isolating the
    # already-verified parent-directory ownership check.
    monkeypatch.setattr(
        tunnel_tls_setup,
        "safe_directory",
        lambda path: path.mkdir(mode=0o700, parents=True, exist_ok=True),
    )
    return folder / "exit-4444.pem"


@pytest.mark.skipif(sys.platform != "linux", reason="POSIX file modes")
@pytest.mark.parametrize("existing", [False, True])
def test_public_ca_readable_under_strict_umask(ca_path, tmp_path, monkeypatch, existing):
    data = b"public CA"
    monkeypatch.setattr(tunnel_tls_setup, "owned_file", Path.read_bytes)
    parent_mode = tmp_path.stat().st_mode
    nodekit, tls = ca_path.parent.parent, ca_path.parent
    private_file = nodekit / "private-key.pem"
    previous_umask = os.umask(0o077)
    try:
        if existing:
            nodekit.mkdir()
            tls.mkdir()
            ca_path.write_bytes(data)
            private_file.write_bytes(b"private")
        tunnel_tls_setup.install_public_ca(ca_path, data)
        if not existing:
            private_file.write_bytes(b"private")
        assert nodekit.stat().st_mode & 0o777 == 0o711
        assert tls.stat().st_mode & 0o777 == 0o711
        assert ca_path.stat().st_mode & 0o777 == 0o644
        assert ca_path.read_bytes() == data
        assert private_file.stat().st_mode & 0o777 == 0o600
        assert private_file.read_bytes() == b"private"
        assert tmp_path.stat().st_mode == parent_mode
        # The retry is idempotent and never replaces an existing matching CA.
        before = ca_path.stat()
        tunnel_tls_setup.install_public_ca(ca_path, data)
        assert ca_path.stat().st_ino == before.st_ino
        assert ca_path.stat().st_mtime_ns == before.st_mtime_ns
    finally:
        os.umask(previous_umask)


@pytest.mark.skipif(sys.platform != "linux", reason="POSIX file modes")
@pytest.mark.parametrize("symlink", [False, True])
def test_foreign_ca_is_not_exposed_or_overwritten(ca_path, tmp_path, monkeypatch, symlink):
    ca_path.parent.mkdir(mode=0o700, parents=True)
    ca_path.parent.parent.chmod(0o700)
    if symlink:
        target = tmp_path / "operator.pem"
        target.write_bytes(b"foreign")
        target.chmod(0o600)
        ca_path.symlink_to(target)
    else:
        ca_path.write_bytes(b"foreign")
        ca_path.chmod(0o600)
        # Match the ownership gate for a normal root-owned file, but not its data.
        monkeypatch.setattr(tunnel_tls_setup, "owned_file", Path.read_bytes)
        target = ca_path
    with pytest.raises(RuntimeError, match="unowned configuration"):
        tunnel_tls_setup.install_public_ca(ca_path, b"public CA")
    assert ca_path.parent.stat().st_mode & 0o777 == 0o700
    assert ca_path.parent.parent.stat().st_mode & 0o777 == 0o700
    assert target.stat().st_mode & 0o777 == 0o600
    assert target.read_bytes() == b"foreign"


@pytest.mark.skipif(sys.platform != "linux" or not shutil.which("openssl"), reason="Linux OpenSSL")
def test_listener_reuses_owned_resource_and_rejects_collision(tmp_path, monkeypatch):
    # The test runner is not root. Exercise file ownership checks separately;
    # all commands except generating/verifying the test cert are simulated.
    monkeypatch.setattr(
        tunnel_tls_setup, "safe_directory", lambda p: p.mkdir(parents=True, exist_ok=True)
    )
    monkeypatch.setattr(TLSListener, "require_ssh", lambda self: None)
    monkeypatch.setattr(tls_pki, "secure_directory", lambda _: None)
    monkeypatch.setattr(tls_pki, "secure_file", lambda path, **_: path.read_bytes())
    monkeypatch.setattr(tls_pki.ListenerPKI, "probe", lambda *_: None)
    monkeypatch.setattr(tunnel_tls_setup, "owned_file", Path.read_bytes)
    monkeypatch.setattr(tunnel_tls_setup, "install_missing", lambda *_: None)
    monkeypatch.setattr(
        "app.agent.firewall.inspect_firewall",
        lambda _: {"state": "unavailable", "rules": []},
    )
    calls = []
    units = tmp_path / "units"
    base = tmp_path / "node"
    unit = units / "nodekit-ssh-tls-listener-4443.service"
    active = False

    def command(args):
        nonlocal active
        calls.append(args)
        if args[0] == "openssl":
            subprocess.run(args, check=True, capture_output=True, timeout=20)
        elif args[1] == "show":
            return {
                "FragmentPath": str(unit) if unit.exists() else "",
                "DropInPaths": "",
                "NeedDaemonReload": "no",
            }[args[3]]
        elif args[1] == "enable":
            active = True
        return ""

    def status(args):
        if args[0] == "openssl":
            return subprocess.run(args, capture_output=True, timeout=20).returncode
        return 0 if active else 1

    context = SimpleNamespace(
        payload={
            "options": {
                "tls_listener": {
                    "port": 4443,
                    "ssh_port": 22,
                    "server_name": "exit.example.test",
                    "source_ip": "8.8.8.8",
                }
            }
        },
        node={"id": "exit"},
        directory=lambda: base,
        policy={
            "unit_directory": str(units),
            "lock_file": str(tmp_path / "lock"),
            "readiness_attempts": 2,
            "readiness_interval": 0.01,
        },
        command=command,
        status=status,
        emit=lambda *_: None,
    )
    host = SimpleNamespace(port_open=lambda port: port == 22 or active, require_free=lambda _: None)
    listener = TLSListener(context, host)
    certificate = listener.apply()
    assert public_certificate(certificate) == listener.pki.ca.read_bytes()
    assert listener.pki.ca.read_bytes() != listener.cert.read_bytes()
    assert (units / listener.pki.timer).is_file()
    assert "Persistent=true" in (units / listener.pki.timer).read_text()
    subprocess.run(
        [
            "openssl",
            "verify",
            "-CAfile",
            str(listener.pki.ca),
            "-verify_hostname",
            "exit.example.test",
            str(listener.cert),
        ],
        check=True,
        capture_output=True,
        timeout=20,
    )
    assert os.stat(listener.key).st_mode & 0o077 == 0
    assert "connect = 127.0.0.1:22" in listener.config.read_text()
    count = len(calls)
    assert listener.apply() == certificate
    assert not any("enable" in args for args in calls[count:])
    listener.config.write_text("foreign")
    with pytest.raises(RuntimeError, match="ownership"):
        listener.apply()
    assert listener.config.read_text() == "foreign"
