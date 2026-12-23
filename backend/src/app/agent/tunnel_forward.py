"""An owned loopback-only systemd SSH forward, with reversible activation."""

import re
from pathlib import Path, PurePosixPath

from app.defaults import NODE_DEFAULTS as D
from framework.messages import MessageKey
from framework.messages import text as message_text

from .tunnel_errors import TunnelPreflightError
from .tunnel_tls import require_tls_prerequisites


def reverse_listener_ready(context, host, port):
    """A reverse listener is usable only on IPv4 loopback, not a public interface."""
    try:
        output = context.command(["ss", "-H", "-ltnp", "sport", "=", f":{port}"])
        lines = [line for line in output.splitlines() if line.strip()]
        return (
            len(lines) == 1
            and lines[0].split()[3] == f"127.0.0.1:{port}"
            and re.search(r'users:\(\("sshd(?:-session)?",', lines[0]) is not None
            and host.port_open(port)
        )
    except (RuntimeError, IndexError):
        return False


class TunnelForward:
    def __init__(self, context, host, tunnel, *, service_only=False):
        self.context, self.host, self.tunnel = context, host, tunnel
        self.unit = context.unit(tunnel["name"])
        self.path = Path(context.policy["unit_directory"]) / self.unit
        self.mode = tunnel.get("mode", "local")
        if (service_only and self.mode == "reverse_receiver") or (
            not service_only and self.mode == "reverse_sender"
        ):
            raise TunnelPreflightError(message_text(MessageKey.TUNNEL_CONFIG_INVALID))
        self.content = (
            None if self.mode == "reverse_receiver" else context.payload["files"][self.unit]
        )
        self.created = self.touched = False
        self.active = self.enabled = False

    def preflight(
        self,
        *,
        require_installed=False,
        expected_content=None,
        require_free_port=False,
        require_target=True,
    ):
        context, tunnel = self.context, self.tunnel
        if self.mode == "reverse_receiver":
            # Never adopt or overwrite an old direct unit under the same name.
            if (
                self.path.is_symlink()
                or self.path.exists()
                or context.command(
                    ["systemctl", "show", "-p", "FragmentPath", "--value", self.unit]
                )
            ):
                raise TunnelPreflightError(
                    message_text(MessageKey.TUNNEL_UNIT_CHANGED, unit=self.unit)
                )
            if not self.ready():
                raise TunnelPreflightError(message_text(MessageKey.TUNNEL_ROUTE_NOT_READY))
            return
        expected = self.content if expected_content is None else expected_content
        if self.path.is_symlink() or (
            self.path.exists() and self.path.read_text(encoding="utf-8") != expected
        ):
            raise TunnelPreflightError(message_text(MessageKey.TUNNEL_UNIT_CHANGED, unit=self.unit))
        try:
            fragment = context.command(
                ["systemctl", "show", "-p", "FragmentPath", "--value", self.unit]
            )
        except RuntimeError as exc:
            raise TunnelPreflightError(
                message_text(MessageKey.TUNNEL_SYSTEMD_FAILED, unit=self.unit)
            ) from exc
        if require_installed and (not self.path.is_file() or not fragment):
            raise TunnelPreflightError(
                message_text(MessageKey.TUNNEL_RESTART_MISSING, unit=self.unit)
            )
        if fragment and Path(fragment) != self.path:
            raise TunnelPreflightError(message_text(MessageKey.TUNNEL_UNIT_CHANGED, unit=self.unit))
        if require_installed:
            drop_ins = context.command(
                ["systemctl", "show", "-p", "DropInPaths", "--value", self.unit]
            )
            pending_reload = context.command(
                ["systemctl", "show", "-p", "NeedDaemonReload", "--value", self.unit]
            )
            if drop_ins or pending_reload != "no":
                raise TunnelPreflightError(
                    message_text(MessageKey.TUNNEL_RESTART_DRIFT, unit=self.unit)
                )

        if self.mode == "reverse_sender" and not require_target:
            # Stopping an owned service must work even when its key or local target is gone.
            self.enabled = context.status(["systemctl", "is-enabled", "--quiet", self.unit]) == 0
            self.active = context.status(["systemctl", "is-active", "--quiet", self.unit]) == 0
            return

        def require_permission(flag, path, key=MessageKey.TUNNEL_KEY_UNREADABLE):
            try:
                context.command(["runuser", "-u", tunnel["user"], "--", "test", flag, path])
            except RuntimeError as exc:
                raise TunnelPreflightError(
                    message_text(key, user=tunnel["user"], path=path)
                ) from exc

        require_tls_prerequisites(context, tunnel)
        require_permission("-r", tunnel["identity_file"])
        known_hosts = tunnel["known_hosts_file"]
        if tunnel.get("host_key_policy", D.tunnel_host_key_policy) == "accept-new":
            # A new SSH port is a separate trust entry. Accept only an unseen
            # key and ensure the service user can persist that trust decision.
            if context.status(["test", "-L", known_hosts]) == 0:
                raise TunnelPreflightError(
                    message_text(
                        MessageKey.TUNNEL_KNOWN_HOSTS_UNWRITABLE,
                        user=tunnel["user"],
                        path=known_hosts,
                    )
                )
            if context.status(["test", "-e", known_hosts]) == 0:
                require_permission("-r", known_hosts)
                require_permission("-w", known_hosts, MessageKey.TUNNEL_KNOWN_HOSTS_UNWRITABLE)
            else:
                parent = str(PurePosixPath(known_hosts).parent)
                for flag in ("-d", "-w", "-x"):
                    require_permission(flag, parent, MessageKey.TUNNEL_KNOWN_HOSTS_UNWRITABLE)
        else:
            # Strict mode requires a preapproved, readable host key.
            require_permission("-r", known_hosts)
        self.enabled = context.status(["systemctl", "is-enabled", "--quiet", self.unit]) == 0
        self.active = context.status(["systemctl", "is-active", "--quiet", self.unit]) == 0
        if self.mode == "reverse_sender":
            if require_target and not self.host.port_open(tunnel["target_port"]):
                raise TunnelPreflightError(message_text(MessageKey.TUNNEL_ROUTE_NOT_READY))
            return
        if not self.active or require_free_port:
            try:
                self.host.require_endpoint(tunnel["local_port"], "127.0.0.1")
            except RuntimeError as exc:
                raise TunnelPreflightError(
                    message_text(MessageKey.TUNNEL_LOCAL_PORT_BUSY, port=tunnel["local_port"])
                ) from exc

    def start(self):
        if self.mode == "reverse_receiver":
            self.preflight()
            return
        if self.path.is_symlink() or (
            self.path.exists() and self.path.read_text(encoding="utf-8") != self.content
        ):
            raise TunnelPreflightError(message_text(MessageKey.TUNNEL_UNIT_CHANGED, unit=self.unit))
        if not self.path.exists():
            with self.path.open("x", encoding="utf-8") as file:
                file.write(self.content)
            self.created = True
            self.path.chmod(0o644)
            self.context.command(["systemctl", "daemon-reload"])
        self.touched = True
        self.context.command(["systemctl", "enable", "--now", self.unit])

    def ready(self):
        if self.mode == "reverse_receiver":
            return reverse_listener_ready(self.context, self.host, self.tunnel["local_port"])
        port = self.tunnel["target_port" if self.mode == "reverse_sender" else "local_port"]
        return self.context.status(
            ["systemctl", "is-active", "--quiet", self.unit]
        ) == 0 and self.host.port_open(port)

    def restart(self):
        if self.mode == "reverse_receiver":
            raise TunnelPreflightError(message_text(MessageKey.TUNNEL_CONFIG_INVALID))
        self.preflight(require_installed=True)
        self.context.command(["systemctl", "restart", self.unit])

    def rollback(self):
        # A rejected preflight must never stop or disable somebody else's unit.
        if not (self.touched or self.created):
            return
        if self.path.is_symlink() or self.path.read_text(encoding="utf-8") != self.content:
            raise TunnelPreflightError(message_text(MessageKey.TUNNEL_UNIT_CHANGED, unit=self.unit))
        if not self.active:
            self.context.command(["systemctl", "stop", self.unit])
        if not self.enabled:
            self.context.command(["systemctl", "disable", self.unit])
        if self.created:
            self.path.unlink()
            self.context.command(["systemctl", "daemon-reload"])
