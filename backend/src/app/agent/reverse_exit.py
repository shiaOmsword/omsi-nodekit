"""Prepare one managed, loopback-only reverse SSH exit and return its client parameters."""

import json
import time
import uuid

from framework.messages import MessageKey
from framework.messages import text as message_text

from .inbound_manager import managed_api
from .inbound_meta import object_value
from .panel_api import InboundProvisioner
from .tunnel_control import TunnelController
from .tunnel_errors import TunnelPreflightError
from .tunnel_manager import private_write


def client_outbound(item, inbound):
    stream = object_value(item["streamSettings"])
    reality = stream["realitySettings"]
    clients = object_value(item["settings"])["clients"]
    if (
        item["listen"] != "127.0.0.1"
        or item["port"] != inbound["port"]
        or item["protocol"] != "vless"
        or item["enable"] is not True
        or stream["network"] not in {"tcp", "raw"}
        or stream["security"] != "reality"
        or reality["serverNames"] != [inbound["server_name"]]
        or reality["dest"] != f"{inbound['server_name']}:{inbound['target_port']}"
        or len(clients) != 1
        or clients[0]["enable"] is not True
        or clients[0]["flow"] != "xtls-rprx-vision"
        or clients[0]["email"] != (inbound.get("client_email") or f"nodekit-{inbound['name']}")
        or len(reality["shortIds"]) != 1
        or not reality["settings"]["publicKey"]
    ):
        raise ValueError()
    client_id = str(uuid.UUID(clients[0]["id"]))
    return {
        "protocol": "vless",
        "tag": "reverse-exit",
        "settings": {
            "vnext": [
                {
                    "address": "127.0.0.1",
                    "port": inbound["port"],
                    "users": [{"id": client_id, "encryption": "none", "flow": "xtls-rprx-vision"}],
                }
            ]
        },
        "streamSettings": {
            "network": "tcp",
            "security": "reality",
            "realitySettings": {
                "serverName": inbound["server_name"],
                "fingerprint": "chrome",
                "publicKey": reality["settings"]["publicKey"],
                "shortId": reality["shortIds"][0],
                "spiderX": "/",
            },
        },
    }


def prepare_reverse_exit(context, host, database, inspector, base):
    options = context.payload["options"]
    target = context.node.get("deployment") or {}
    tunnel = next((t for t in context.node["tunnels"] if t["name"] == options["sender"]), None)
    inbound = next((i for i in target.get("inbounds", []) if i["name"] == options["inbound"]), None)
    if (
        not tunnel
        or tunnel.get("mode") != "reverse_sender"
        or not inbound
        or inbound["listen"] != "127.0.0.1"
        or inbound["port"] != tunnel["target_port"]
    ):
        raise TunnelPreflightError(message_text(MessageKey.TUNNEL_CONFIG_INVALID))
    api = managed_api(context, inspector, base)
    paths = [
        base / name
        for name in (
            "inbound-identities.json",
            "tunnel-connections.json",
            "subscriptions.json",
        )
    ]
    try:
        if any(
            path.is_symlink()
            or (path.exists() and path.stat().st_size > context.discovery["metadata_bytes"])
            for path in paths
        ):
            raise ValueError()
        previous = {path: path.read_bytes() if path.exists() else None for path in paths}
        mapping = json.loads(previous[paths[0]]) if previous[paths[0]] else {}
        entry = mapping.get(inbound["name"])
        remark = f"nodekit:{context.node['id']}:{inbound['name']}"
        existing = api.request("inbounds/list") or []
        matching = [
            i for i in existing if i.get("remark") == remark or i.get("port") == inbound["port"]
        ]
        if entry:
            if (
                entry.get("deleted")
                or len(matching) != 1
                or matching[0]["id"] != entry["id"]
                or matching[0]["remark"] != remark
            ):
                raise ValueError()
            outbound = client_outbound(api.request(f"inbounds/get/{entry['id']}"), inbound)
        else:
            if matching:
                raise ValueError()
            database.snapshot(
                inspector.database(), base / f"before-reverse-inbound-{time.time_ns()}.db"
            )
            provisioner = InboundProvisioner(context, api, host)
            all_inbounds = target["inbounds"]
            target["inbounds"] = [inbound]
            try:
                provisioner.apply(base)
                entry = json.loads(paths[0].read_bytes())[inbound["name"]]
                outbound = client_outbound(api.request(f"inbounds/get/{entry['id']}"), inbound)
            except Exception:
                try:
                    provisioner.rollback()
                    for path, content in previous.items():
                        if content is None:
                            path.unlink(missing_ok=True)
                        else:
                            private_write(path, content)
                    api.request("server/restartXrayService", {})
                except Exception:
                    context.emit(message_text(MessageKey.DEPLOYMENT_ROLLBACK_FAILED), "error")
                raise
            finally:
                target["inbounds"] = all_inbounds
    except Exception as exc:
        # Never surface raw API response or client identity in the journal.
        raise RuntimeError(message_text(MessageKey.DEPLOYMENT_INBOUND_COLLISION)) from exc

    # A verified inbound remains available for an idempotent retry if SSH or the
    # receiving node fails. The controller handles service/manifest rollback.
    context.payload["options"] = {
        "tunnel_control": {"names": [tunnel["name"]], "operation": "install"},
    }
    TunnelController(context, host).apply()
    context.emit(
        message_text(
            MessageKey.TUNNEL_STAGE,
            stage="Reverse SSH: loopback inbound and sender service prepared",
        )
    )
    return outbound
