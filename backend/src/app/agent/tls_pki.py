"""Private per-listener CA and standalone systemd renewal worker.

This file is copied verbatim to the exit VPS. It must use only stdlib + OpenSSL.
"""

import argparse
import hashlib
import json
import os
import re
import secrets
import socket
import ssl
import stat
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

CA_DAYS = 3650
LEAF_DAYS = 90
RENEW_SECONDS = 30 * 86400
VERSION = 2
OWNERSHIP = "TLS listener ownership or files do not match; unchanged"
LEGACY = "Legacy pinned certificate: create a managed CA listener on a different free port"
CRYPTO = "TLS certificate generation or signature verification failed"
CA_EXPIRY = "TLS CA expires too soon; migrate trust before replacing the CA"
UNHEALTHY = "TLS listener failed its local verified handshake"
MISMATCH = "Loaded TLS certificate differs from the owned certificate on disk"
ROLLBACK = "TLS renewal failed and rollback could not be verified"
STALE = "TLS CA changed since discovery; refresh the report"
UNKNOWN = "TLS renewal failed; see the renewal service journal"
BUSY = "TLS listener must be active and have no foreign systemd overrides"


class RenewalError(RuntimeError):
    pass


def digest(data):
    return hashlib.sha256(data).hexdigest()


def secure_directory(path):
    for parent in (path, *path.parents):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise RenewalError(OWNERSHIP)


def secure_file(path, *, private=False):
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != 0
        or info.st_nlink != 1
        or info.st_size > 65536
        or info.st_mode & (0o077 if private else 0o022)
    ):
        raise RenewalError(OWNERSHIP)
    return path.read_bytes()


def atomic_write(path, data):
    if path.exists() or path.is_symlink():
        secure_file(path)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
            file.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def run(args):
    # Do not log openssl output or include command arguments in error messages.
    try:
        return subprocess.run(
            [str(arg) for arg in args], capture_output=True, timeout=30, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RenewalError(UNKNOWN) from exc


def command(args, error=CRYPTO):
    result = run(args)
    if result.returncode:
        raise RenewalError(error)
    return result.stdout


def valid_name(value):
    return (
        isinstance(value, str)
        and "." in value
        and len(value) <= 253
        and all(
            re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
            for label in value.split(".")
        )
    )


def certificate_expiry(path):
    output = command(["openssl", "x509", "-in", path, "-enddate", "-noout"]).decode().strip()
    return (
        datetime.strptime(output.split("=", 1)[1], "%b %d %H:%M:%S %Y %Z")
        .replace(tzinfo=timezone.utc)
        .isoformat()
    )


def remaining(path, seconds):
    return (
        run(["openssl", "x509", "-in", path, "-checkend", str(seconds), "-noout"]).returncode == 0
    )


def listener_config(base, port, ssh_port):
    return (
        f"foreground = yes\npid =\nsslVersionMin = TLSv1.2\n"
        f"[ssh-tls]\naccept = 0.0.0.0:{port}\n"
        f"connect = 127.0.0.1:{ssh_port}\ncert = {base / 'cert.pem'}\nkey = {base / 'key.pem'}\n"
    ).encode()


def listener_unit(base):
    return (
        "[Unit]\nDescription=Nodekit SSH TLS listener\nAfter=network.target\n"
        f"[Service]\nType=simple\nExecStart=/usr/bin/stunnel4 {base / 'stunnel.conf'}\n"
        "Restart=on-failure\nRestartSec=3\nNoNewPrivileges=yes\nPrivateTmp=yes\n"
        "[Install]\nWantedBy=multi-user.target\n"
    ).encode()


class ListenerPKI:
    def __init__(self, base, unit_directory, lock_file):
        self.base = Path(base)
        self.units = Path(unit_directory)
        self.lock_file = Path(lock_file)
        self.port = int(self.base.name)
        self.unit = f"nodekit-ssh-tls-listener-{self.port}.service"
        self.worker = f"nodekit-ssh-tls-renew-{self.port}.service"
        self.timer = f"nodekit-ssh-tls-renew-{self.port}.timer"
        self.ca, self.ca_key = self.base / "ca.pem", self.base / "ca-key.pem"
        self.cert, self.key = self.base / "cert.pem", self.base / "key.pem"
        self.script = self.base / "renew.py"
        self.marker = self.base / "listener.json"
        self.status_path = self.base / "renewal.json"

    def worker_unit(self):
        return (
            "[Unit]\nDescription=Nodekit SSH TLS certificate renewal\n"
            "[Service]\nType=oneshot\nUMask=0077\n"
            f"ExecStart=/usr/bin/python3 {self.script} --units {self.units} --lock {self.lock_file}\n"
            "TimeoutStartSec=600\nNoNewPrivileges=yes\nPrivateTmp=yes\n"
        ).encode()

    def timer_unit(self):
        return (
            "[Unit]\nDescription=Daily Nodekit SSH TLS certificate check\n"
            "[Timer]\nOnCalendar=daily\nPersistent=true\nRandomizedDelaySec=15min\n"
            f"Unit={self.worker}\n[Install]\nWantedBy=timers.target\n"
        ).encode()

    def issue(self, destination, name):
        if not valid_name(name):
            raise RenewalError(OWNERSHIP)
        if not remaining(self.ca, (LEAF_DAYS + 1) * 86400):
            raise RenewalError(CA_EXPIRY)
        with tempfile.TemporaryDirectory(dir=self.base) as folder:
            csr, extensions = Path(folder) / "request.pem", Path(folder) / "extensions.cnf"
            extensions.write_text(
                "basicConstraints=critical,CA:FALSE\n"
                "keyUsage=critical,digitalSignature,keyEncipherment\n"
                "extendedKeyUsage=serverAuth\n"
                f"subjectAltName=DNS:{name}\n",
                encoding="ascii",
            )
            command(
                [
                    "openssl",
                    "req",
                    "-new",
                    "-key",
                    self.key,
                    "-subj",
                    "/CN=Nodekit SSH TLS",
                    "-out",
                    csr,
                ]
            )
            command(
                [
                    "openssl",
                    "x509",
                    "-req",
                    "-in",
                    csr,
                    "-CA",
                    self.ca,
                    "-CAkey",
                    self.ca_key,
                    "-set_serial",
                    "0x" + secrets.token_hex(16),
                    "-days",
                    str(LEAF_DAYS),
                    "-sha256",
                    "-extfile",
                    extensions,
                    "-out",
                    destination,
                ]
            )
        self.verify(destination, name)

    def verify(self, path, name, *, allow_expired=False):
        args = [
            "openssl",
            "verify",
            "-purpose",
            "sslserver",
            "-verify_hostname",
            name,
            "-CAfile",
            self.ca,
        ]
        if allow_expired:
            args.append("-no_check_time")
        command([*args, path])
        public = command(["openssl", "x509", "-in", path, "-pubkey", "-noout"])
        if public != command(["openssl", "pkey", "-in", self.key, "-pubout"]):
            raise RenewalError(CRYPTO)

    def initialize(self, name):
        command(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:3072",
                "-nodes",
                "-days",
                str(CA_DAYS),
                "-subj",
                f"/CN=Nodekit SSH TLS CA {self.port}",
                "-addext",
                "basicConstraints=critical,CA:TRUE,pathlen:0",
                "-addext",
                "keyUsage=critical,keyCertSign,cRLSign",
                "-addext",
                "subjectKeyIdentifier=hash",
                "-keyout",
                self.ca_key,
                "-out",
                self.ca,
            ]
        )
        command(
            [
                "openssl",
                "genpkey",
                "-algorithm",
                "RSA",
                "-pkeyopt",
                "rsa_keygen_bits:3072",
                "-out",
                self.key,
            ]
        )
        self.ca_key.chmod(0o600)
        self.key.chmod(0o600)
        self.issue(self.cert, name)

    def identity(self, ssh_port, name, source):
        return {
            "version": VERSION,
            "port": self.port,
            "ssh_port": ssh_port,
            "server_name": name,
            "source_ip": source,
            "ca_sha256": digest(secure_file(self.ca)),
            "ca_key_sha256": digest(secure_file(self.ca_key, private=True)),
            "key_sha256": digest(secure_file(self.key, private=True)),
            "script_sha256": digest(secure_file(self.script)),
        }

    def validate(self, expected_ca=None):
        try:
            return self._validate(expected_ca)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise RenewalError(OWNERSHIP) from exc

    def _validate(self, expected_ca):
        secure_directory(self.base)
        secure_directory(self.units)
        marker = json.loads(secure_file(self.marker))
        if not isinstance(marker, dict):
            raise RenewalError(OWNERSHIP)
        if marker.get("version") != VERSION:
            raise RenewalError(LEGACY)
        name, ssh_port = marker["server_name"], marker["ssh_port"]
        if (
            not 1 <= self.port <= 65535
            or type(ssh_port) is not int
            or not 1 <= ssh_port <= 65535
            or self.port == ssh_port
            or not valid_name(name)
            or marker != self.identity(ssh_port, name, marker["source_ip"])
            or secure_file(self.base / "stunnel.conf")
            != listener_config(self.base, self.port, ssh_port)
            or secure_file(self.units / self.unit) != listener_unit(self.base)
            or secure_file(self.units / self.worker) != self.worker_unit()
            or secure_file(self.units / self.timer) != self.timer_unit()
        ):
            raise RenewalError(OWNERSHIP)
        if expected_ca is not None and expected_ca != marker["ca_sha256"]:
            raise RenewalError(STALE)
        secure_file(self.cert)
        # Unlike a fixed leaf hash, a valid certificate bound to the exact owned
        # CA and leaf key permits an atomic single-file replacement.
        self.verify(self.cert, name, allow_expired=True)
        return marker

    def check_service(self):
        for unit in (self.unit, self.worker, self.timer):
            output = command(
                [
                    "systemctl",
                    "show",
                    "-p",
                    "FragmentPath",
                    "-p",
                    "DropInPaths",
                    "-p",
                    "NeedDaemonReload",
                    unit,
                ],
                BUSY,
            ).decode()
            props = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
            if (
                props.get("FragmentPath") != str(self.units / unit)
                or props.get("DropInPaths") != ""
                or props.get("NeedDaemonReload") != "no"
            ):
                raise RenewalError(BUSY)
        if run(["systemctl", "is-active", "--quiet", self.unit]).returncode:
            raise RenewalError(BUSY)

    def probe(self, name):
        expected = ssl.PEM_cert_to_DER_cert(secure_file(self.cert).decode())
        tls = ssl.create_default_context(cafile=str(self.ca))
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        mismatch = False
        for _ in range(10):
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=2) as raw:
                    with tls.wrap_socket(raw, server_hostname=name) as connection:
                        if connection.getpeercert(binary_form=True) == expected:
                            return
                        mismatch = True
            except OSError:
                pass
            time.sleep(0.5)
        raise RenewalError(MISMATCH if mismatch else UNHEALTHY)

    def record(self, state, detail=None):
        atomic_write(
            self.status_path,
            json.dumps(
                {
                    "state": state,
                    "detail": detail,
                    "observed_at": datetime.now(timezone.utc).isoformat(),
                }
            ).encode(),
        )

    def refresh(self, *, force=False, expected_ca=None):
        # The caller (remote agent or systemd worker) holds Nodekit's global lock.
        marker = self.validate(expected_ca)
        try:
            self.check_service()
            name = marker["server_name"]
            if not remaining(self.ca, (LEAF_DAYS + 1) * 86400):
                raise RenewalError(CA_EXPIRY)
            if not force and remaining(self.cert, RENEW_SECONDS):
                try:
                    self.probe(name)
                except RenewalError as exc:
                    if str(exc) != MISMATCH:
                        raise
                    # A valid CA-signed certificate is on disk, but the live
                    # process still serves another certificate after interruption.
                    command(["systemctl", "restart", self.unit], UNHEALTHY)
                    self.probe(name)
                self.record("ok")
                return False
            old = secure_file(self.cert)
            with tempfile.TemporaryDirectory(dir=self.base) as folder:
                staged = Path(folder) / "new.pem"
                self.issue(staged, name)
                new = staged.read_bytes()
            # Recheck ownership immediately before modifying the live certificate.
            self.validate(expected_ca)
            self.check_service()
            if secure_file(self.cert) != old:
                raise RenewalError(OWNERSHIP)
            atomic_write(self.cert, new)
            try:
                command(["systemctl", "restart", self.unit], UNHEALTHY)
                self.probe(name)
            except Exception:
                try:
                    if secure_file(self.cert) != new:
                        raise RenewalError(OWNERSHIP)
                    atomic_write(self.cert, old)
                    command(["systemctl", "restart", self.unit], UNHEALTHY)
                    self.probe(name)
                except Exception as exc:
                    raise RenewalError(ROLLBACK) from exc
                raise RenewalError(UNHEALTHY)
            self.record("renewed")
            return True
        except Exception as exc:
            detail = str(exc) if isinstance(exc, RenewalError) else UNKNOWN
            self.record("error", detail)
            raise RenewalError(detail) from exc


def main():
    import fcntl

    parser = argparse.ArgumentParser()
    parser.add_argument("--units", required=True)
    parser.add_argument("--lock", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    manager = ListenerPKI(Path(__file__).parent, args.units, args.lock)
    with open(args.lock, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            manager.refresh()
        except RenewalError as exc:
            print(str(exc), flush=True)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
