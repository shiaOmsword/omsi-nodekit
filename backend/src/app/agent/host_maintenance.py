"""Bounded host inventory and explicitly selected, ownership-checked maintenance."""

import hashlib
import ipaddress
import json
import re
import shlex
import sqlite3
import stat
import tempfile
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from framework.messages import MessageKey
from framework.messages import text as message_text

from .egress import runtime_paths
from .tunnel_history import inspect_tunnel_history, iso_time
from .tunnel_manager import private_write
from .tunnel_port_migration import references_port
from .tunnel_unit import render_tunnel_unit

UNIT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,180}\.service")
NAME = re.compile(r"[a-z][a-z0-9-]{0,39}")
TEMP_DIR = re.compile(r"nodekit-(?:tunnel-probe|traffic)-[a-zA-Z0-9_]{8}")
TEMP_LOGS = {"private.log", "private-error.log"}
MAX_UNITS = 32
MAX_FILES = 512
MAX_TEMP = 32
MIN_TEMP_AGE = 7 * 86400
JOURNAL_RETENTION = "30d"
ACCEPTED = re.compile(
    r"^Accepted (publickey|password|keyboard-interactive(?:/pam)?|hostbased|gssapi-with-mic)"
    r" for ([A-Za-z0-9_.@-]{1,128}) from (\S+) port (\d{1,5})(?: |$)"
)
PROPERTIES = (
    "LoadState,ActiveState,SubState,UnitFileState,FragmentPath,DropInPaths,"
    "NeedDaemonReload,MainPID,NRestarts,Result,RequiredBy,BoundBy"
)


def digest(*values):
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def read_private(path, maximum):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > maximum:
        raise ValueError()
    return path.read_bytes()


def forwarding_ports(raw, ssh_binary):
    """Recognize explicit loopback forwards in a direct SSH/autossh service."""
    commands = [
        line.strip().removeprefix("ExecStart=").strip()
        for line in raw.decode().replace("\\\n", " ").splitlines()
        if line.strip().startswith("ExecStart=")
    ]
    if len(commands) != 1:
        return []
    args = shlex.split(commands[0])
    if (
        not args
        or args[0]
        not in {
            ssh_binary,
            "ssh",
            "/usr/bin/ssh",
            "/bin/ssh",
            "autossh",
            "/usr/bin/autossh",
            "/bin/autossh",
            "/usr/local/bin/autossh",
        }
        or not any(a in {"-N", "-NT", "-TN"} for a in args)
        or any(
            arg.startswith(("-R", "-D", "-W"))
            or re.match(
                r"(?:-o)?(?:localforward|remoteforward|dynamicforward)(?:[= ]|$)", arg, re.I
            )
            for arg in args[1:]
        )
    ):
        return []
    ports = []
    for i, arg in enumerate(args[1:], 1):
        if not arg.startswith("-L"):
            continue
        endpoint = arg[2:] or (args[i + 1] if i + 1 < len(args) else "")
        match = re.fullmatch(
            r"(?:(?:127\.0\.0\.1|localhost|\[::1\]):)?(\d{1,5}):"
            r"(?:[^:\s]+|\[[^\]]+\]):(\d{1,5})",
            endpoint,
        )
        if not match or not all(1 <= int(p) <= 65535 for p in match.groups()):
            return []
        ports.append(int(match[1]))
    return sorted(set(ports))


def forwarding_port(raw, ssh_binary):
    ports = forwarding_ports(raw, ssh_binary)
    return ports[0] if ports else None


class HostMaintenance:
    def __init__(self, context, inspector, *, temporary=None):
        self.context, self.inspector = context, inspector
        self.base = context.directory()
        self.units = Path(context.policy["unit_directory"])
        self.maximum = context.discovery["metadata_bytes"]
        self.prefix = context.project() + "-"
        self.temporary = Path(temporary or tempfile.gettempdir())

    def command(self, args):
        result = self.context.runner.completed(
            args, timeout=min(10, self.context.policy["command_timeout"])
        )
        if result.returncode or len(result.stdout.encode()) > self.maximum:
            raise RuntimeError()
        return result.stdout.strip()

    def manifest(self):
        path = self.base / "manifest.json"
        if self.base.is_symlink():
            raise ValueError()
        raw = read_private(path, self.maximum)
        document = json.loads(raw)
        saved = document["node"]
        if saved["id"] != self.context.node["id"]:
            raise ValueError()
        tunnels = {t["name"]: t for t in saved["tunnels"]}
        if len(tunnels) != len(saved["tunnels"]):
            raise ValueError()
        return raw, document, tunnels

    def optional_manifest(self):
        path = self.base / "manifest.json"
        if self.base.is_symlink():
            raise ValueError()
        if not path.exists() and not path.is_symlink():
            return None, None, {}
        return self.manifest()

    def configurations(self):
        """Never mutate Xray, and never infer no references from an unreadable panel."""
        if (
            not self.inspector.selected
            or self.inspector.selected["installation"] != "managed"
            or len(self.inspector.report["panels"]) != 1
            or not self.inspector.selected["active"]
        ):
            raise ValueError()
        with closing(
            sqlite3.connect(self.inspector.database().resolve().as_uri() + "?mode=ro", uri=True)
        ) as db:
            db.execute("PRAGMA query_only=ON")
            row = db.execute(
                "SELECT value FROM settings WHERE key=?", ("xrayTemplateConfig",)
            ).fetchone()
        if not row or len(row[0].encode()) > self.maximum:
            raise ValueError()
        path, _ = runtime_paths(self.context, self.inspector)
        if path is None:
            raise ValueError()
        configs = [json.loads(row[0]), json.loads(read_private(path, self.maximum))]
        if any(not isinstance(c.get("outbounds"), list) for c in configs):
            raise ValueError()
        return configs

    def properties(self, unit):
        if not UNIT.fullmatch(unit):
            raise ValueError()
        result = self.context.runner.completed(
            ["systemctl", "show", "--no-pager", "--property=" + PROPERTIES, unit],
            timeout=min(10, self.context.policy["command_timeout"]),
        )
        if len(result.stdout.encode()) > self.maximum:
            raise RuntimeError()
        props = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        # systemctl show can return a nonzero status for a missing unit.
        if result.returncode and not (
            result.returncode in {1, 4} and props.get("LoadState") == "not-found"
        ):
            raise RuntimeError()
        return props

    def metadata(self, name, configs):
        """Return only provably stale ownership files, including wholly retired pools."""
        pools = sorted(self.base.glob("pool-*.json"))
        if len(pools) > 100:
            raise ValueError()
        configured = {t["name"] for t in self.context.node["tunnels"]}
        serialized = [json.dumps(c, ensure_ascii=False) for c in configs]
        prefix = f"ssh-{self.context.node['id']}-"
        records = {}
        stale_pools = {}
        for path in pools:
            raw = read_private(path, self.maximum)
            record = json.loads(raw)
            members = record.get("members")
            if not isinstance(members, list):
                raise ValueError()
            if name not in members:
                continue
            pool = path.stem[5:]
            tags = [prefix + "pool-" + pool + "-" + member for member in members]
            balancer = prefix + "balancer-" + pool
            if (
                not NAME.fullmatch(pool)
                or record.get("pool_name") != pool
                or len(members) != len(set(members))
                or not all(NAME.fullmatch(member) for member in members)
                or configured.intersection(members)
                or [o["tag"] for o in record["outbounds"]] != tags
                or record["balancer"]["tag"] != balancer
                or any(
                    tag in config
                    for tag in [prefix + "pool-" + pool + "-", balancer]
                    for config in serialized
                )
            ):
                raise ValueError()
            records[path] = raw
            stale_pools[pool] = members
        candidates = {name}
        for members in stale_pools.values():
            candidates.update(members)
        for member in candidates:
            single = self.base / f"tunnel-{member}.json"
            if not single.exists() and not single.is_symlink():
                continue
            raw = read_private(single, self.maximum)
            record = json.loads(raw)
            tag = prefix + member
            pooled = record.get("pooled_into")
            if member != name and pooled not in stale_pools:
                continue
            if (
                (pooled and member not in stale_pools.get(pooled, []))
                or record.get("outbound", {}).get("tag") != tag
                or any(tag in config for config in serialized)
            ):
                raise ValueError()
            records[single] = raw
        return records

    def finding(self, unit, saved, configs, *, history=False, observed_at=None):
        configured = {self.context.unit(t["name"]) for t in self.context.node["tunnels"]}
        name = unit.removeprefix(self.prefix).removesuffix(".service")
        old = saved.get(name) if unit == self.context.unit(name) else None
        path = self.units / unit
        props = self.properties(unit)
        result = {
            "unit": unit,
            "name": name if old or unit in configured else unit,
            "configured": unit in configured,
            "owned": False,
            "active_state": props.get("ActiveState", "unknown"),
            "sub_state": props.get("SubState", "unknown"),
            "enabled_state": props.get("UnitFileState", "unknown"),
            "result": props.get("Result", "unknown"),
            "local_port": None,
            "reason": "unowned",
            "fingerprint": None,
        }
        try:
            missing = not path.exists() and not path.is_symlink()
            raw = None if missing else read_private(path, self.maximum)
            ports = forwarding_ports(raw, self.context.policy["remote_ssh_binary"]) if raw else []
            if old and old.get("mode") != "reverse_receiver" and NAME.fullmatch(name):
                expected = render_tunnel_unit(
                    self.context.node["id"],
                    old,
                    self.context.policy,
                    self.context.payload["runtime"]["tunnel_ssh"],
                )
                result["owned"] = raw == expected.encode()
                old_port = old["local_port"] if old.get("mode") != "reverse_sender" else None
                if old_port is not None and (
                    not isinstance(old_port, int) or not 1 <= old_port <= 65535
                ):
                    raise ValueError()
            else:
                old_port = None
            if ports or old_port:
                result["local_port"] = ports[0] if ports else old_port
            checked_ports = set(ports) | ({old_port} if old_port else set())
            ghost = missing and old_port is not None
            state = props.get("ActiveState")
            stopped = state in {"inactive", "failed"} and props.get("MainPID") == "0"
            stoppable = (
                not ghost
                and state in {"active", "activating", "deactivating", "reloading"}
                and props.get("MainPID", "").isdigit()
            )
            if result["configured"] or any(
                t["local_port"] in checked_ports for t in self.context.node["tunnels"]
            ):
                result["reason"] = "configured"
            elif not (ports or ghost):
                result["reason"] = "unowned"
            elif (
                self.units.is_symlink()
                or props.get("DropInPaths")
                or props.get("RequiredBy")
                or props.get("BoundBy")
                or (
                    not ghost
                    and (
                        props.get("FragmentPath") != str(path)
                        or props.get("LoadState") != "loaded"
                        or props.get("NeedDaemonReload") != "no"
                        or props.get("UnitFileState") not in {"enabled", "disabled", "static"}
                    )
                )
                or (
                    ghost
                    and not (
                        (props.get("LoadState") == "not-found" and not props.get("FragmentPath"))
                        or (
                            props.get("LoadState") == "loaded"
                            and props.get("FragmentPath") == str(path)
                            and props.get("NeedDaemonReload") == "yes"
                        )
                    )
                )
            ):
                result["reason"] = "unit_drift"
            elif configs is None:
                result["reason"] = "xray_unavailable"
            elif any(references_port(c, port) for c in configs for port in checked_ports):
                result["reason"] = "xray_reference"
            elif not (stopped or stoppable):
                result["reason"] = "active"
            else:
                result["reason"] = "metadata_conflict"
                record = self.metadata(name, configs) if old else {}
                manifest_raw, _, _ = self.optional_manifest()
                result["reason"] = (
                    "stale_manifest"
                    if ghost
                    else "running_removable"
                    if stoppable
                    else "removable"
                    if result["owned"]
                    else "manual_removable"
                )
                # Restart loops change state, PID and Result between inspection and apply.
                # Bind the selected unit and stable configuration, not the current attempt.
                result["fingerprint"] = digest(
                    unit,
                    raw.hex() if raw is not None else None,
                    manifest_raw.hex() if manifest_raw is not None else None,
                    {p.name: data.hex() for p, data in record.items()},
                    configs,
                    {
                        k: v
                        for k, v in props.items()
                        if k not in {"ActiveState", "SubState", "MainPID", "NRestarts", "Result"}
                    },
                )
        except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, RuntimeError):
            pass
        if history:
            result["history"] = inspect_tunnel_history(self.context, unit, observed_at)
        return result

    def service_inventory(self, observed_at):
        try:
            _, _, saved = self.manifest()
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            saved = {}
        configured = {self.context.unit(t["name"]) for t in self.context.node["tunnels"]}
        names = configured | {self.context.unit(n) for n in saved if NAME.fullmatch(n)}
        partial = False
        # Always include known names first; inspect custom services from the real unit directory.
        try:
            candidates = sorted(self.units.glob("*.service"))
            partial = len(candidates) > MAX_FILES
            for path in candidates[:MAX_FILES]:
                if not UNIT.fullmatch(path.name) or path.name in names:
                    continue
                try:
                    if forwarding_port(
                        read_private(path, self.maximum), self.context.policy["remote_ssh_binary"]
                    ):
                        names.add(path.name)
                except (OSError, ValueError, IndexError):
                    continue
        except OSError:
            partial = True
        try:
            configs = self.configurations()
        except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error):
            configs = None
        results = []
        ordered = sorted(names, key=lambda n: (n in configured, n))
        extra_history = 0
        for unit in ordered[:MAX_UNITS]:
            try:
                # Configured units already have their history in report.tunnels.
                history = unit not in configured and extra_history < 8
                results.append(
                    self.finding(unit, saved, configs, history=history, observed_at=observed_at)
                )
                extra_history += int(history)
            except (RuntimeError, ValueError):
                partial = True
        return results, partial or len(ordered) > MAX_UNITS

    def login_history(self):
        try:
            result = self.context.runner.completed(
                [
                    "journalctl",
                    "--unit=ssh.service",
                    "--unit=sshd.service",
                    "--since=7 days ago",
                    "--lines=1001",
                    "--no-pager",
                    "--output=json",
                    "--output-fields=MESSAGE,_COMM",
                ],
                timeout=min(10, self.context.policy["command_timeout"]),
            )
            raw = result.stdout
            if (
                result.returncode
                or len(raw.encode()) > self.maximum
                or (result.stderr.strip() and not raw.strip())
            ):
                raise RuntimeError()
        except RuntimeError:
            return {"status": "unavailable", "entries": []}
        entries, invalid = [], bool(result.stderr.strip())
        lines = raw.splitlines()
        for line in lines[-1000:]:
            if line == "-- No entries --":
                continue
            try:
                item = json.loads(line)
                if item.get("_COMM") not in {"sshd", "sshd-session", "sshd-auth"}:
                    continue
                match = ACCEPTED.match(item["MESSAGE"])
                if match:
                    method, user, address, port = match.groups()
                    address = str(ipaddress.ip_address(address))
                    if not 1 <= int(port) <= 65535:
                        raise ValueError()
                    entries.append(
                        {
                            "at": iso_time(int(item["__REALTIME_TIMESTAMP"]) // 1000000),
                            "user": user,
                            "address": address,
                            "port": int(port),
                            "method": method,
                        }
                    )
            except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
                invalid = True
        return {
            "status": "partial" if invalid or len(lines) > 1000 else "available",
            "entries": entries[-50:][::-1],
        }

    def temp_logs(self):
        """Only old private Nodekit diagnostic logs; never auth logs, keys or arbitrary files."""
        result = []
        now = time.time()
        for directory in sorted(self.temporary.glob("nodekit-*"))[:MAX_FILES]:
            try:
                if not TEMP_DIR.fullmatch(directory.name) or directory.is_symlink():
                    continue
                info = directory.stat()
                if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
                    continue
                for filename in sorted(TEMP_LOGS):
                    path = directory / filename
                    if path.is_symlink() or not path.is_file():
                        continue
                    data = path.stat()
                    if data.st_uid != 0 or data.st_nlink != 1 or now - data.st_mtime < MIN_TEMP_AGE:
                        continue
                    result.append(
                        {
                            "name": f"{directory.name}/{filename}",
                            "bytes": data.st_size,
                            "modified_at": iso_time(data.st_mtime),
                            "fingerprint": digest(
                                data.st_dev, data.st_ino, data.st_size, data.st_mtime_ns
                            ),
                        }
                    )
            except OSError:
                continue
            if len(result) >= MAX_TEMP:
                break
        return result[:MAX_TEMP]

    def inspect(self, observed_at=None):
        observed_at = observed_at or datetime.now(timezone.utc)
        services, partial = self.service_inventory(observed_at)
        try:
            usage = self.command(["journalctl", "--disk-usage"])
            # Fixed systemd output, not arbitrary journal messages.
            usage = (
                usage[:200]
                if re.fullmatch(
                    r"Archived and active journals take up [0-9.]+[ KMGTPB]+ in the file system\.",
                    usage,
                )
                else None
            )
        except RuntimeError:
            usage = None
        return {
            "services": services,
            "partial": partial,
            "logins": self.login_history(),
            "temp_logs": self.temp_logs(),
            "journal_usage": usage,
        }

    def remove_tunnel(self, unit, expected, *, manual=False, stop_running=False):
        if not UNIT.fullmatch(unit) or (
            not (manual or stop_running) and not unit.startswith(self.prefix)
        ):
            raise ValueError()
        raw, manifest, saved = self.optional_manifest()
        configs = self.configurations()
        finding = self.finding(unit, saved, configs)
        allowed = (
            {"removable", "manual_removable", "running_removable"}
            if stop_running
            else {"manual_removable", "stale_manifest"}
            if manual
            else {"removable"}
        )
        if finding["reason"] not in allowed or finding["fingerprint"] != expected:
            raise ValueError()
        name = finding["name"]
        path = self.units / unit
        ghost = finding["reason"] == "stale_manifest"
        unit_raw = None if ghost else read_private(path, self.maximum)
        unit_mode = None if ghost else stat.S_IMODE(path.stat().st_mode)
        old = unit == self.context.unit(name) and name in saved
        record = self.metadata(name, configs) if old else {}
        manifest_path = self.base / "manifest.json"
        enabled = finding["enabled_state"] == "enabled"
        removed = False
        written = None
        # Stop the restart loop before removing the file. Never touch 3x-ui.
        try:
            if not ghost:
                self.command(["systemctl", "disable", "--now", unit])
            props = self.properties(unit)
            if props.get("ActiveState") == "failed" and props.get("MainPID") == "0":
                self.command(["systemctl", "reset-failed", unit])
                props = self.properties(unit)
            if props.get("MainPID") != "0" or props.get("ActiveState") != "inactive":
                raise ValueError()
            if ghost:
                if path.exists() or path.is_symlink():
                    raise ValueError()
            elif (
                read_private(path, self.maximum) != unit_raw
                or props.get("FragmentPath") != str(path)
                or props.get("LoadState") != "loaded"
                or props.get("UnitFileState") not in {"disabled", "static"}
                or props.get("DropInPaths")
                or props.get("RequiredBy")
                or props.get("BoundBy")
            ):
                raise ValueError()
            if self.optional_manifest()[0] != raw or self.configurations() != configs:
                raise ValueError()
            if old and self.metadata(name, configs) != record:
                raise ValueError()
            if not ghost:
                path.unlink()
                removed = True
            self.command(["systemctl", "daemon-reload"])
            if ghost:
                props = self.properties(unit)
                if props.get("LoadState") != "not-found" or props.get("FragmentPath"):
                    raise ValueError()
            if old:
                manifest["node"]["tunnels"] = [
                    t for t in manifest["node"]["tunnels"] if t["name"] != name
                ]
                written = json.dumps(manifest, indent=2).encode()
                private_write(manifest_path, written)
            for record_path in record:
                record_path.unlink()
        except Exception:
            # Restore only files we removed or still own; do not overwrite concurrent edits.
            try:
                if removed and not path.exists() and not path.is_symlink():
                    private_write(path, unit_raw)
                    path.chmod(unit_mode)
                for record_path, record_raw in record.items():
                    if not record_path.exists() and not record_path.is_symlink():
                        private_write(record_path, record_raw)
                if written is not None and self.optional_manifest()[0] == written:
                    private_write(manifest_path, raw)
                self.command(["systemctl", "daemon-reload"])
                if not ghost and enabled and read_private(path, self.maximum) == unit_raw:
                    self.command(["systemctl", "enable", unit])
                # The operator requested a stop. Do not start the service on rollback.
            except Exception:
                self.context.emit(message_text(MessageKey.DEPLOYMENT_ROLLBACK_FAILED), "error")
            raise

    def apply(self):
        request = self.context.payload["options"]["host_maintenance"]
        try:
            operation = request["operation"]
            if operation in {"remove_tunnel", "remove_unowned_tunnel", "stop_remove_tunnel"}:
                self.remove_tunnel(
                    request["target"],
                    request["expected_fingerprint"],
                    manual=operation == "remove_unowned_tunnel",
                    stop_running=operation == "stop_remove_tunnel",
                )
            elif operation == "remove_temp_log":
                item = next((i for i in self.temp_logs() if i["name"] == request["target"]), None)
                if not item or item["fingerprint"] != request["expected_fingerprint"]:
                    raise ValueError()
                (self.temporary / item["name"]).unlink()
            elif operation == "vacuum_journal":
                # Archived journals only; do not rotate active logs or truncate auth files.
                self.command(["journalctl", "--vacuum-time=" + JOURNAL_RETENTION])
            else:
                raise ValueError()
        except (
            OSError,
            ValueError,
            RuntimeError,
            TypeError,
            KeyError,
            AttributeError,
            sqlite3.Error,
        ) as exc:
            raise RuntimeError(message_text(MessageKey.HOST_MAINTENANCE_CONFLICT)) from exc
        self.context.emit(message_text(MessageKey.HOST_MAINTENANCE_APPLIED))
