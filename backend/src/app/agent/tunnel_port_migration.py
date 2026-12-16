"""Rebind only proven Nodekit-owned Xray endpoints when an SSH local port changes."""

import copy
import json

from framework.messages import MessageKey
from framework.messages import text as message_text

from .ssh_routes import read_exit, refresh_route, verify_exit
from .tunnel_errors import TunnelPreflightError
from .tunnel_manager import loopback_outbound
from .xray_change import XrayChange


def rejected():
    return TunnelPreflightError(message_text(MessageKey.TUNNEL_ROUTE_OWNERSHIP))


def read_metadata(context, path):
    if (
        path.is_symlink()
        or not path.is_file()
        or path.stat().st_size > context.discovery["metadata_bytes"]
    ):
        raise rejected()
    raw = path.read_bytes()
    record = json.loads(raw)
    if not isinstance(record, dict):
        raise rejected()
    return raw, record


def records_for(context, name):
    """Include standalone/setup-only exits and all pools containing this service."""
    base = context.directory()
    records = []
    pooled_into = None
    single = base / f"tunnel-{name}.json"
    if single.exists() or single.is_symlink():
        _, record = read_metadata(context, single)
        pooled_into = record.get("pooled_into")
        if not pooled_into:
            records.append(read_exit(context, "tunnel", name))
    pools = sorted(base.glob("pool-*.json"))
    if len(pools) > context.discovery.get("max_routes", 100):
        raise rejected()
    pool_names = set()
    for path in pools:
        _, record = read_metadata(context, path)
        members = record.get("members")
        if not isinstance(members, list):
            raise rejected()
        if name in members:
            pool_name = path.stem[5:]
            records.append(read_exit(context, "pool", pool_name))
            pool_names.add(pool_name)
    if pooled_into and pooled_into not in pool_names:
        raise rejected()
    return records


def references_port(value, port):
    """Reject unowned structured dial endpoints rather than silently breaking them."""
    if isinstance(value, dict):
        return (
            value.get("address") in ("127.0.0.1", "localhost", "::1")
            and value.get("port") in (port, str(port))
        ) or any(references_port(v, port) for v in value.values())
    if isinstance(value, list):
        return any(references_port(v, port) for v in value)
    return isinstance(value, str) and value in {
        f"127.0.0.1:{port}",
        f"localhost:{port}",
        f"[::1]:{port}",
    }


class TunnelPortMigration:
    def __init__(self, manager, previous, current):
        self.manager = manager
        context = manager.context
        self.change = XrayChange(manager, context.directory(), expected=XrayChange.CURRENT)
        self.proposed = copy.deepcopy(self.change.original)
        self.records = []
        self.outbounds = []
        old_port, new_port = previous["local_port"], current["local_port"]
        name = current["name"]
        try:
            records = records_for(context, name)
            inbounds = (
                self.change.api.request("inbounds/list") or []
                if any(record.get("rule") for _, _, record, _ in records)
                else []
            )
            for path, raw, original, members in records:
                record = refresh_route(original, inbounds)
                verify_exit(self.change.original, record)
                if "balancer" in record:
                    index = members.index(name)
                    outbound = record["outbounds"][index]
                else:
                    outbound = record["outbound"]
                tag = outbound["tag"]
                if loopback_outbound(outbound, tag, old_port) != outbound or any(
                    o["tag"] == tag for o in self.outbounds
                ):
                    raise rejected()
                updated = loopback_outbound(outbound, tag, new_port)
                self.proposed["outbounds"] = [
                    updated if o.get("tag") == tag else o for o in self.proposed["outbounds"]
                ]
                if "balancer" in record:
                    record["outbounds"][index] = updated
                else:
                    record["outbound"] = updated
                self.outbounds.append(updated)
                self.records.append((path, raw, record))
            if any(references_port(o, old_port) for o in self.proposed["outbounds"]):
                raise rejected()
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            raise rejected() from exc

    def apply(self):
        manager = self.manager
        for outbound in self.outbounds:
            manager.probe(outbound)

        def verify():
            for _, _, record in self.records:
                manager.verify(
                    self.proposed,
                    outbounds=record.get("outbounds", [record.get("outbound")]),
                    rule=record.get("rule"),
                    balancer=record.get("balancer"),
                )

        self.change.apply(self.proposed, verify)
        for outbound in self.outbounds:
            manager.verify_return_traffic(outbound)
        for path, raw, record in self.records:
            self.change.write(path, raw, record)
