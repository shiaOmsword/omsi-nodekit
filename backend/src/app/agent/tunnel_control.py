import json
import time

from framework.messages import MessageKey
from framework.messages import text as message_text

from .tunnel_errors import TunnelPreflightError
from .tunnel_forward import TunnelForward
from .tunnel_manager import private_write


class TunnelController:
    def __init__(self, context, host):
        self.context, self.host = context, host

    def apply(self):
        context = self.context
        request = context.payload["options"]["tunnel_control"]
        names, operation = request["names"], request["operation"]
        configured = {t["name"]: t for t in context.node["tunnels"]}
        if (
            context.node["panel"]["installation"] != "managed"
            or not names
            or len(names) != len(set(names))
            or not set(names) <= configured.keys()
            or operation not in {"install", "enable", "disable"}
        ):
            raise RuntimeError(message_text(MessageKey.TUNNEL_RESTART_REQUEST_INVALID))
        forwards = [
            TunnelForward(context, self.host, configured[name], service_only=True) for name in names
        ]
        if operation == "install":
            return self.install_reverse(forwards)
        for forward in forwards:
            forward.preflight(require_installed=True, require_target=operation != "disable")
        touched = []
        try:
            for forward in forwards:
                forward.preflight(require_installed=True, require_target=operation != "disable")
                touched.append(forward)
                context.command(["systemctl", operation, "--now", forward.unit])
                enabled = operation == "enable"
                for _ in range(context.policy["readiness_attempts"]):
                    active = (
                        context.status(["systemctl", "is-active", "--quiet", forward.unit]) == 0
                    )
                    autostart = (
                        context.status(["systemctl", "is-enabled", "--quiet", forward.unit]) == 0
                    )
                    if (
                        active == enabled
                        and autostart == enabled
                        and (not enabled or forward.ready())
                    ):
                        break
                    time.sleep(context.policy["readiness_interval"])
                else:
                    raise RuntimeError(
                        message_text(MessageKey.TUNNEL_CONTROL_FAILED, unit=forward.unit)
                    )
                context.emit(
                    message_text(
                        MessageKey.TUNNEL_CONTROL_APPLIED,
                        name=forward.tunnel["name"],
                        operation=operation,
                    )
                )
        except Exception as exc:
            failed_unit = forward.unit
            if isinstance(exc, TunnelPreflightError):
                context.emit(str(exc), "error")
            for forward in reversed(touched):
                try:
                    if (
                        forward.path.is_symlink()
                        or forward.path.read_text(encoding="utf-8") != forward.content
                    ):
                        raise ValueError()
                    context.command(
                        ["systemctl", "enable" if forward.enabled else "disable", forward.unit]
                    )
                    context.command(
                        ["systemctl", "start" if forward.active else "stop", forward.unit]
                    )
                except Exception:
                    context.emit(message_text(MessageKey.DEPLOYMENT_ROLLBACK_FAILED), "error")
            raise RuntimeError(
                message_text(MessageKey.TUNNEL_CONTROL_FAILED, unit=failed_unit)
            ) from exc

    def install_reverse(self, forwards):
        """Install existing-node reverse initiators without editing or restarting Xray."""
        context = self.context
        if any(f.mode != "reverse_sender" for f in forwards):
            raise TunnelPreflightError(message_text(MessageKey.TUNNEL_CONFIG_INVALID))
        path = context.directory() / "manifest.json"
        if (
            path.parent.is_symlink()
            or path.is_symlink()
            or not path.is_file()
            or path.stat().st_size > context.discovery["metadata_bytes"]
        ):
            raise TunnelPreflightError(message_text(MessageKey.TUNNEL_ROUTE_OWNERSHIP))
        raw = path.read_bytes()
        manifest = json.loads(raw)
        saved = manifest["node"]
        if saved["id"] != context.node["id"]:
            raise TunnelPreflightError(message_text(MessageKey.TUNNEL_ROUTE_OWNERSHIP))
        applied = {t["name"]: t for t in saved["tunnels"]}
        for forward in forwards:
            old = applied.get(forward.tunnel["name"])
            if old and old != forward.tunnel:
                raise TunnelPreflightError(message_text(MessageKey.TUNNEL_CONFIG_INVALID))
            forward.preflight(require_installed=forward.path.exists())
        try:
            for forward in forwards:
                forward.start()
                for _ in range(context.policy["readiness_attempts"]):
                    if (
                        forward.ready()
                        and context.status(["systemctl", "is-enabled", "--quiet", forward.unit])
                        == 0
                    ):
                        break
                    time.sleep(context.policy["readiness_interval"])
                else:
                    raise TunnelPreflightError(
                        message_text(MessageKey.TUNNEL_CONTROL_FAILED, unit=forward.unit)
                    )
                applied[forward.tunnel["name"]] = forward.tunnel
            if path.is_symlink() or path.read_bytes() != raw:
                raise TunnelPreflightError(message_text(MessageKey.TUNNEL_ROUTE_OWNERSHIP))
            saved["tunnels"] = list(applied.values())
            private_write(path, json.dumps(manifest).encode("utf-8"))
        except Exception:
            for forward in reversed(forwards):
                try:
                    forward.rollback()
                except Exception:
                    context.emit(message_text(MessageKey.DEPLOYMENT_ROLLBACK_FAILED), "error")
            raise
        for forward in forwards:
            context.emit(
                message_text(
                    MessageKey.TUNNEL_CONTROL_APPLIED,
                    name=forward.tunnel["name"],
                    operation="install",
                )
            )
