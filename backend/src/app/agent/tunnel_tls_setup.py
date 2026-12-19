"""Own a dedicated TLS listener; never modify sshd or existing TLS services."""

import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import ssl
import stat
import time
from pathlib import Path

from framework.messages import MessageKey
from framework.messages import text as message_text

from .firewall import FirewallTransaction, permitted, rule_spec
from .tls_pki import VERSION, ListenerPKI, listener_config, listener_unit
from .tunnel_auth import strict_authenticate
from .tunnel_tls import require_tls_prerequisites


CA_DIRECTORY = Path("/etc/nodekit/tls")


def reject():
    return RuntimeError(message_text(MessageKey.TLS_SETUP_OWNERSHIP))


def safe_directory(path):
    # Reject symlinks and writable-by-other-users ancestors before writing as root.
    if path == path.parent:
        return
    safe_directory(path.parent)
    if not path.exists() and not path.is_symlink():
        path.mkdir(mode=0o700)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise reject()


def owned_file(path):
    if path.is_symlink() or not path.is_file():
        raise reject()
    info = path.stat()
    if info.st_uid != 0 or info.st_mode & 0o022 or info.st_nlink != 1:
        raise reject()
    if info.st_size > 65536:
        raise reject()
    return path.read_bytes()


def write_new(path, data, mode=0o600):
    with path.open("xb") as file:
        os.fchmod(file.fileno(), mode)
        file.write(data)


def public_certificate(pem):
    if (
        not isinstance(pem, str)
        or len(pem) > 16384
        or not re.fullmatch(
            r"-----BEGIN CERTIFICATE-----\r?\n[A-Za-z0-9+/=\r\n]+-----END CERTIFICATE-----\r?\n?",
            pem,
        )
    ):
        raise RuntimeError(message_text(MessageKey.TLS_SETUP_CERTIFICATE))
    try:
        ssl.PEM_cert_to_DER_cert(pem)
    except ValueError as exc:
        raise RuntimeError(message_text(MessageKey.TLS_SETUP_CERTIFICATE)) from exc
    return pem.encode("ascii")


def install_public_ca(path, data):
    if path.parent != CA_DIRECTORY or not re.fullmatch(
        r"[a-z][a-z0-9-]{0,39}-[0-9]{1,5}\.pem", path.name
    ):
        raise reject()
    safe_directory(CA_DIRECTORY)
    if path.exists() or path.is_symlink():
        if owned_file(path) != data:
            raise reject()
    else:
        write_new(path, data, 0o644)

    # The agent's umask is 077. Explicitly grant traversal only on the two
    # CA directories, and read access only to the verified public certificate.
    # Never change unrelated ancestors, private files or write permissions.
    for target, bits in (
        (path, 0o444),
        (CA_DIRECTORY.parent, 0o111),
        (CA_DIRECTORY, 0o111),
    ):
        mode = stat.S_IMODE(target.lstat().st_mode)
        if mode & bits != bits:
            target.chmod(mode | bits)


def install_missing(context, packages):
    missing = [package for package, binary in packages if not shutil.which(binary)]
    if not missing:
        return
    if not shutil.which("apt-get"):
        raise RuntimeError(message_text(MessageKey.PREREQUISITE_MISSING, name=", ".join(missing)))
    context.emit(message_text(MessageKey.TLS_SETUP_PACKAGE))
    apt = [
        "env",
        "DEBIAN_FRONTEND=noninteractive",
        "apt-get",
        "-o",
        f"DPkg::Lock::Timeout={context.policy['apt_lock_timeout']}",
    ]
    context.command(apt + ["update"], timeout=context.policy["pull_timeout"])
    context.command(apt + ["install", "-y", *missing], timeout=context.policy["pull_timeout"])


class TLSListener:
    def __init__(self, context, host):
        self.context, self.host = context, host
        request = context.payload["options"]["tls_listener"]
        self.port, self.ssh_port = request["port"], request["ssh_port"]
        self.server_name = request["server_name"]
        self.source = str(ipaddress.IPv4Address(request["source_ip"]))
        if (
            not all(type(p) is int and 1 <= p <= 65535 for p in (self.port, self.ssh_port))
            or self.port == self.ssh_port
            or not ipaddress.IPv4Address(self.source).is_global
            or ipaddress.IPv4Address(self.source).is_multicast
            or "." not in self.server_name
            or not all(
                re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
                for label in self.server_name.split(".")
            )
        ):
            raise RuntimeError(message_text(MessageKey.TLS_SETUP_INVALID))
        # Listener state is independent of panel deployment and its manifest.
        self.base = (
            context.directory().parent / ".ssh-tls-listeners" / context.node["id"] / str(self.port)
        )
        self.unit = f"nodekit-ssh-tls-listener-{self.port}.service"
        self.path = Path(context.policy["unit_directory"]) / self.unit
        self.config = self.base / "stunnel.conf"
        self.cert, self.key = self.base / "cert.pem", self.base / "key.pem"
        self.marker = self.base / "listener.json"
        self.pki = ListenerPKI(self.base, self.path.parent, context.policy["lock_file"])

    def config_bytes(self):
        return listener_config(self.base, self.port, self.ssh_port)

    def unit_bytes(self):
        return listener_unit(self.base)

    def identity(self):
        return {
            "port": self.port,
            "ssh_port": self.ssh_port,
            "server_name": self.server_name,
            "source_ip": self.source,
            "cert_sha256": hashlib.sha256(owned_file(self.cert)).hexdigest(),
            "key_sha256": hashlib.sha256(owned_file(self.key)).hexdigest(),
        }

    def show(self, prop):
        return self.context.command(["systemctl", "show", "-p", prop, "--value", self.unit])

    def ready(self):
        return (
            self.show("FragmentPath") == str(self.path)
            and not self.show("DropInPaths")
            and self.show("NeedDaemonReload") == "no"
            and self.context.status(["systemctl", "is-active", "--quiet", self.unit]) == 0
            and self.context.status(["systemctl", "is-enabled", "--quiet", self.unit]) == 0
            and self.host.port_open(self.port)
        )

    def require_ssh(self):
        try:
            with socket.create_connection(
                ("127.0.0.1", self.ssh_port), timeout=self.context.policy["socket_timeout"]
            ) as connection:
                banner = b""
                while len(banner) < 256 and b"\n" not in banner:
                    part = connection.recv(256 - len(banner))
                    if not part:
                        break
                    banner += part
                if not banner.startswith((b"SSH-2.0-", b"SSH-1.99-")):
                    raise ValueError()
        except (OSError, ValueError) as exc:
            raise RuntimeError(message_text(MessageKey.TLS_SETUP_SSH_TARGET)) from exc

    def firewall(self):
        for name in ("firewall-rules.json", "firewall-rules.json.tmp"):
            path = self.base / name
            if path.exists() or path.is_symlink():
                owned_file(path)
        transaction = FirewallTransaction(self.context, self.base)
        if transaction.finding["state"] in {"inactive", "unavailable"} or permitted(
            transaction.finding, rule_spec(self.port)
        ):
            self.context.emit(message_text(MessageKey.TLS_SETUP_FIREWALL), "warning")
        return transaction

    def apply(self):
        context = self.context
        self.require_ssh()
        safe_directory(self.base.parent)
        safe_directory(self.path.parent)
        if self.base.exists() or self.base.is_symlink():
            safe_directory(self.base)
            saved = json.loads(owned_file(self.marker))
            managed = saved.get("version") == VERSION
            if managed:
                self.pki.validate()
                expected = self.pki.identity(self.ssh_port, self.server_name, self.source)
            else:
                expected = self.identity()
            if (
                saved != expected
                or owned_file(self.config) != self.config_bytes()
                or owned_file(self.path) != self.unit_bytes()
            ):
                raise reject()
            if (
                not self.ready()
                or context.status(
                    ["openssl", "x509", "-in", str(self.cert), "-checkend", "604800", "-noout"]
                )
                != 0
            ):
                raise RuntimeError(message_text(MessageKey.TLS_SETUP_RETRY))
            # Retry reuses exactly the same cert, listener and source rule.
            firewall = self.firewall()
            try:
                firewall.ensure([rule_spec(self.port, source=self.source, scope="ssh-tls")])
                firewall.commit()
            except Exception:
                firewall.rollback()
                raise
            return public_certificate(
                owned_file(self.pki.ca if managed else self.cert).decode()
            ).decode()

        if (
            self.path.exists()
            or self.path.is_symlink()
            or self.show("FragmentPath")
            or self.show("DropInPaths")
        ):
            raise reject()
        self.host.require_free(self.port)
        for unit in (self.pki.worker, self.pki.timer):
            path = self.path.parent / unit
            if (
                path.exists()
                or path.is_symlink()
                or context.command(["systemctl", "show", "-p", "FragmentPath", "--value", unit])
                or context.command(["systemctl", "show", "-p", "DropInPaths", "--value", unit])
            ):
                raise reject()
        install_missing(context, [("openssl", "openssl"), ("stunnel4", "stunnel4")])
        # apt may start a packaged service, so prove the port is still free.
        self.host.require_free(self.port)
        self.base.mkdir(mode=0o700)
        created_unit = False
        renewal_units = []
        timer_started = False
        firewall = None
        try:
            self.pki.initialize(self.server_name)
            certificate = public_certificate(owned_file(self.pki.ca).decode()).decode()
            write_new(self.pki.script, Path(__file__).with_name("tls_pki.py").read_bytes())
            for unit, content in (
                (self.pki.worker, self.pki.worker_unit()),
                (self.pki.timer, self.pki.timer_unit()),
            ):
                path = self.path.parent / unit
                write_new(path, content, 0o644)
                renewal_units.append((path, content))
            write_new(self.config, self.config_bytes())
            firewall = self.firewall()
            firewall.ensure([rule_spec(self.port, source=self.source, scope="ssh-tls")])
            write_new(self.path, self.unit_bytes(), 0o644)
            created_unit = True
            context.command(["systemctl", "daemon-reload"])
            context.command(["systemctl", "enable", "--now", self.unit])
            for _ in range(context.policy["readiness_attempts"]):
                if self.ready():
                    break
                time.sleep(context.policy["readiness_interval"])
            else:
                raise RuntimeError(message_text(MessageKey.TLS_SETUP_RETRY))
            self.pki.probe(self.server_name)
            write_new(
                self.marker,
                json.dumps(
                    self.pki.identity(self.ssh_port, self.server_name, self.source)
                ).encode(),
            )
            timer_started = True
            context.command(["systemctl", "enable", "--now", self.pki.timer])
            self.pki.record("renewed")
            firewall.commit()
            return certificate
        except Exception:
            try:
                for path, content in reversed(renewal_units):
                    if owned_file(path) != content:
                        raise reject()
                    if path.name == self.pki.timer and timer_started:
                        context.command(["systemctl", "disable", "--now", self.pki.timer])
                    path.unlink()
                if created_unit:
                    if owned_file(self.path) != self.unit_bytes():
                        raise reject()
                    context.command(["systemctl", "disable", "--now", self.unit])
                    self.path.unlink()
                if created_unit or renewal_units:
                    context.command(["systemctl", "daemon-reload"])
                if firewall:
                    firewall.rollback()
                shutil.rmtree(self.base)
            except Exception:
                context.emit(message_text(MessageKey.DEPLOYMENT_ROLLBACK_FAILED), "error")
            raise


def prepare_ingress(context):
    options = context.payload["options"]
    names = options["tunnel_restart"]["names"]
    if len(names) != 1:
        raise RuntimeError(message_text(MessageKey.TLS_SETUP_INVALID))
    target = next(t for t in context.node["tunnels"] if t["name"] == names[0])
    tls = target["tls"]
    if not tls:
        raise RuntimeError(message_text(MessageKey.TLS_SETUP_INVALID))
    certificate = options.get("certificate")
    if certificate is not None:
        data = public_certificate(certificate)
        path = Path(tls["ca_file"])
        install_public_ca(path, data)
        install_missing(context, [("openssl", "openssl")])
    require_tls_prerequisites(context, target)
    strict_authenticate(context, target)
