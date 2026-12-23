import json
import stat
import time
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path

from app.defaults import NODE_DEFAULTS as D
from framework.messages import MessageKey
from framework.messages import text as message_text

from .tunnel_auth import strict_authenticate
from .tunnel_errors import TunnelPreflightError
from .tunnel_forward import TunnelForward
from .tunnel_manager import private_write
from .tunnel_port_migration import TunnelPortMigration
from .tunnel_unit import render_tunnel_unit
from .xray_routing import XrayConfigurator


@dataclass
class Migration:
    path: Path
    raw: bytes
    manifest: dict
    old_content: str
    old_bytes: bytes
    previous: dict
    port_change: TunnelPortMigration | None = None


class TunnelRestarter:
    def __init__(self, context, host, database=None, inspector=None):
        self.context, self.host = context, host
        self.manager = XrayConfigurator(context, host, database, inspector)

    def migration(self, forward):
        """Recognize a YAML edit only against the exact manifest-owned unit."""
        if forward.path.is_symlink() or not forward.path.is_file():
            return None
        old_bytes = forward.path.read_bytes()
        old_content = old_bytes.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        if old_content == forward.content:
            return None
        # Reverse service configuration is never migrated on the wrong host.
        if forward.mode != "local":
            raise TunnelPreflightError(
                message_text(MessageKey.TUNNEL_UNIT_CHANGED, unit=forward.unit)
            )

        def rejected():
            return TunnelPreflightError(
                message_text(MessageKey.TUNNEL_UNIT_CHANGED, unit=forward.unit)
            )

        path = self.context.directory() / "manifest.json"
        try:
            if (
                path.parent.is_symlink()
                or path.is_symlink()
                or not path.is_file()
                or path.stat().st_size > self.context.discovery["metadata_bytes"]
            ):
                raise rejected()
            raw = path.read_bytes()
            manifest = json.loads(raw)
            saved = manifest["node"]
            if saved["id"] != self.context.node["id"]:
                raise rejected()
            matches = [t for t in saved["tunnels"] if t["name"] == forward.tunnel["name"]]
            if len(matches) != 1:
                raise rejected()
            previous = matches[0]
            current = forward.tunnel
            if previous.get("mode", "local") != "local":
                raise rejected()
            old = {
                "host_key_policy": D.tunnel_host_key_policy,
                "tls": None,
                "mode": "local",
                **previous,
            }
            new = {
                "host_key_policy": D.tunnel_host_key_policy,
                "tls": None,
                "mode": "local",
                **current,
            }
            ssh = self.context.payload["runtime"]["tunnel_ssh"]
            policy = self.context.policy
            owned_content = render_tunnel_unit(saved["id"], old, policy, ssh)
            # Accept exactly the previous Nodekit TLS unit, even without a YAML edit.
            # All other differences (including operator changes) remain forbidden.
            legacy_tls = bool(old["tls"]) and old_content == owned_content.replace(
                "ProxyCommand=openssl s_client -quiet -no_ign_eof -nocommands ",
                "ProxyCommand=openssl s_client -quiet -no_ign_eof ",
                1,
            )
            if (
                (old == new and not legacy_tls)
                or (owned_content != old_content and not legacy_tls)
                or render_tunnel_unit(saved["id"], new, policy, ssh) != forward.content
            ):
                raise rejected()
            saved["tunnels"] = [
                current if t["name"] == current["name"] else t for t in saved["tunnels"]
            ]
        except TunnelPreflightError:
            raise
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            raise rejected() from exc
        return Migration(path, raw, manifest, old_content, old_bytes, old)

    def preflight(self, forward):
        migration = self.migration(forward)
        port_changed = (
            migration is not None
            and migration.previous["local_port"] != forward.tunnel["local_port"]
        )
        forward.preflight(
            require_installed=True,
            expected_content=migration.old_content if migration else None,
            require_free_port=port_changed,
        )
        if migration:
            tunnel = forward.tunnel
            endpoint = (
                tunnel["host"]
                if tunnel["ssh_port"] == 22
                else f"[{tunnel['host']}]:{tunnel['ssh_port']}"
            )
            # Do not silently trust a new endpoint even when the unit uses accept-new.
            if (
                self.context.status(
                    [
                        "runuser",
                        "-u",
                        tunnel["user"],
                        "--",
                        "ssh-keygen",
                        "-F",
                        endpoint,
                        "-f",
                        tunnel["known_hosts_file"],
                    ]
                )
                != 0
            ):
                raise TunnelPreflightError(
                    message_text(
                        MessageKey.TUNNEL_MIGRATION_TRUST_REQUIRED,
                        endpoint=endpoint,
                        path=tunnel["known_hosts_file"],
                        user=tunnel["user"],
                    )
                )
            if port_changed:
                migration.port_change = TunnelPortMigration(
                    self.manager, migration.previous, forward.tunnel
                )
        return migration

    def wait(self, forward):
        for _ in range(self.context.policy["readiness_attempts"]):
            if forward.ready():
                return
            time.sleep(self.context.policy["readiness_interval"])
        raise RuntimeError(message_text(MessageKey.TUNNEL_RESTART_FAILED, unit=forward.unit))

    def migrate(self, forward, migration):
        context = self.context
        path, raw, manifest, old_content = (
            migration.path,
            migration.raw,
            migration.manifest,
            migration.old_content,
        )
        old_bytes = migration.old_bytes
        new_bytes = forward.content.encode("utf-8")
        port_change = migration.port_change
        change = port_change.change if port_change else None

        def check_owned():
            if (
                path.is_symlink()
                or path.read_bytes() != raw
                or forward.path.is_symlink()
                or forward.path.read_bytes() != old_bytes
            ):
                raise TunnelPreflightError(
                    message_text(MessageKey.TUNNEL_UNIT_CHANGED, unit=forward.unit)
                )

        check_owned()
        strict_authenticate(context, forward.tunnel)
        forward.preflight(
            require_installed=True,
            expected_content=old_content,
            require_free_port=port_change is not None,
        )
        was_active = forward.active
        was_enabled = forward.enabled
        if change:
            change.unchanged()
        mode = stat.S_IMODE(forward.path.stat().st_mode)
        written = False
        try:
            with change if change else nullcontext():
                check_owned()
                private_write(forward.path, new_bytes)
                written = True
                forward.path.chmod(mode)
                context.command(["systemctl", "daemon-reload"])
                forward.restart()
                self.wait(forward)
                if (
                    forward.path.is_symlink()
                    or forward.path.read_bytes() != new_bytes
                    or path.is_symlink()
                    or path.read_bytes() != raw
                ):
                    raise TunnelPreflightError(
                        message_text(MessageKey.TUNNEL_UNIT_CHANGED, unit=forward.unit)
                    )
                if port_change:
                    port_change.apply()
                    change.write(path, raw, manifest)
                else:
                    private_write(path, json.dumps(manifest).encode("utf-8"))
        except Exception:
            if written and (not change or not change.attempted or change.safe_to_stop):
                try:
                    if forward.path.is_symlink() or forward.path.read_bytes() != new_bytes:
                        raise ValueError()
                    private_write(forward.path, old_bytes)
                    forward.path.chmod(mode)
                    context.command(["systemctl", "daemon-reload"])
                    context.command(
                        ["systemctl", "restart" if was_active else "stop", forward.unit]
                    )
                    if was_active:
                        for _ in range(context.policy["readiness_attempts"]):
                            if context.status(
                                ["systemctl", "is-active", "--quiet", forward.unit]
                            ) == 0 and self.host.port_open(migration.previous["local_port"]):
                                break
                            time.sleep(context.policy["readiness_interval"])
                        else:
                            raise ValueError()
                    if (
                        context.status(["systemctl", "is-active", "--quiet", forward.unit]) == 0
                    ) != was_active or (
                        context.status(["systemctl", "is-enabled", "--quiet", forward.unit]) == 0
                    ) != was_enabled:
                        raise ValueError()
                except Exception:
                    context.emit(message_text(MessageKey.DEPLOYMENT_ROLLBACK_FAILED), "error")
            raise
        context.emit(message_text(MessageKey.TUNNEL_ENDPOINT_MIGRATED, unit=forward.unit))

    def apply(self):
        context = self.context
        request = (context.payload.get("options") or {}).get("tunnel_restart") or {}
        names = request.get("names")
        configured = {t["name"]: t for t in context.node["tunnels"]}
        if (
            context.node["panel"]["installation"] != "managed"
            or not isinstance(names, list)
            or not names
            or any(not isinstance(name, str) or name not in configured for name in names)
            or len(names) != len(set(names))
        ):
            raise RuntimeError(message_text(MessageKey.TUNNEL_RESTART_REQUEST_INVALID))
        forwards = [
            TunnelForward(context, self.host, configured[name], service_only=True) for name in names
        ]
        for forward in forwards:
            self.preflight(forward)
        for forward in forwards:
            context.emit(message_text(MessageKey.TUNNEL_RESTART_BEGIN, unit=forward.unit))
            # Recheck ownership immediately before each mutation, including later batch members.
            migration = self.preflight(forward)
            if migration:
                self.migrate(forward, migration)
            else:
                forward.restart()
                self.wait(forward)
            context.emit(message_text(MessageKey.TUNNEL_RESTARTED, unit=forward.unit))
