import json
import shutil
import sys

import pytest

from app.agent import tls_pki
from app.agent.tls_pki import ListenerPKI, RenewalError

pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or not shutil.which("openssl"), reason="Linux OpenSSL"
)


@pytest.fixture
def pki(tmp_path, monkeypatch):
    # Simulate root-owned files in pytest's private temporary directory.
    monkeypatch.setattr(tls_pki, "secure_directory", lambda _: None)
    monkeypatch.setattr(tls_pki, "secure_file", lambda path, **_: path.read_bytes())
    base = tmp_path / "4443"
    base.mkdir()
    units = tmp_path / "units"
    units.mkdir()
    manager = ListenerPKI(base, units, tmp_path / "lock")
    name = "exit.example.test"
    manager.initialize(name)
    manager.script.write_bytes(b"worker")
    (base / "stunnel.conf").write_bytes(tls_pki.listener_config(base, 4443, 22))
    (units / manager.unit).write_bytes(tls_pki.listener_unit(base))
    (units / manager.worker).write_bytes(manager.worker_unit())
    (units / manager.timer).write_bytes(manager.timer_unit())
    manager.marker.write_text(json.dumps(manager.identity(22, name, "8.8.8.8")))
    monkeypatch.setattr(manager, "check_service", lambda: None)
    monkeypatch.setattr(manager, "probe", lambda _: None)
    original_command = tls_pki.command
    restarts = []

    def command(args, error=tls_pki.CRYPTO):
        if args[:2] == ["systemctl", "restart"]:
            restarts.append(args[-1])
            return b""
        return original_command(args, error)

    monkeypatch.setattr(tls_pki, "command", command)
    return manager, name, restarts


def test_daily_check_does_not_replace_valid_certificate(pki):
    manager, _, restarts = pki
    old = manager.cert.read_bytes()
    assert manager.refresh() is False
    assert manager.cert.read_bytes() == old
    assert not restarts
    assert json.loads(manager.status_path.read_text())["state"] == "ok"


def test_force_renew_same_ca_and_key_before_expiry(pki):
    manager, name, restarts = pki
    ca, key, old = manager.ca.read_bytes(), manager.key.read_bytes(), manager.cert.read_bytes()
    digest = tls_pki.digest(ca)
    assert manager.refresh(force=True, expected_ca=digest)
    assert manager.cert.read_bytes() != old
    assert manager.ca.read_bytes() == ca
    assert manager.key.read_bytes() == key
    manager.verify(manager.cert, name)
    assert manager.validate(digest)["ca_sha256"] == digest
    assert restarts == [manager.unit]
    assert json.loads(manager.status_path.read_text())["state"] == "renewed"


def test_due_certificate_renews_automatically(pki, monkeypatch):
    manager, _, restarts = pki
    original = tls_pki.remaining
    old = manager.cert.read_bytes()
    monkeypatch.setattr(
        tls_pki,
        "remaining",
        lambda path, seconds: False if path == manager.cert else original(path, seconds),
    )
    assert manager.refresh()
    assert manager.cert.read_bytes() != old
    assert restarts == [manager.unit]


def test_failed_new_handshake_restores_previous_leaf(pki, monkeypatch):
    manager, _, restarts = pki
    old = manager.cert.read_bytes()

    def probe(_):
        if manager.cert.read_bytes() != old:
            raise RenewalError(tls_pki.UNHEALTHY)

    monkeypatch.setattr(manager, "probe", probe)
    with pytest.raises(RenewalError, match="verified handshake"):
        manager.refresh(force=True)
    assert manager.cert.read_bytes() == old
    assert restarts == [manager.unit, manager.unit]
    assert json.loads(manager.status_path.read_text())["state"] == "error"


def test_reject_stale_ca_or_foreign_unit_without_mutation(pki):
    manager, _, restarts = pki
    old = manager.cert.read_bytes()
    with pytest.raises(RenewalError, match="changed since discovery"):
        manager.refresh(force=True, expected_ca="a" * 64)
    (manager.units / manager.unit).write_bytes(b"foreign")
    with pytest.raises(RenewalError, match="ownership"):
        manager.refresh(force=True)
    assert manager.cert.read_bytes() == old
    assert not restarts
