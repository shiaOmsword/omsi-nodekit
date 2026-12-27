import copy
from types import SimpleNamespace

import pytest
import yaml

from app.agent.reverse_exit import client_outbound
from app.entities import ExecutionEvent, Node, StoredNode
from app.services.reverse_links import (
    AUTO_REVERSE,
    ReverseLinkOperation,
    resolve_reverse,
)
from framework.entities import ValidationError


def pair():
    receiver = Node.model_validate(
        {
            "id": "ru",
            "name": "RU",
            "ssh": {"host": "203.0.113.1"},
            "tunnels": [
                {
                    "name": "pl",
                    "host": "203.0.113.2",
                    "mode": "reverse_receiver",
                    "local_port": 15443,
                    "target_port": 19620,
                }
            ],
            "reverse_links": [
                {"receiver": "pl", "sender_node": "pl", "sender_tunnel": "ru", "inbound": "ru-exit"}
            ],
        }
    )
    sender = Node.model_validate(
        {
            "id": "pl",
            "name": "PL",
            "ssh": {"host": "203.0.113.2"},
            "tunnels": [
                {
                    "name": "ru",
                    "host": "203.0.113.1",
                    "mode": "reverse_sender",
                    "local_port": 15443,
                    "target_port": 19620,
                }
            ],
            "caddy": {"enabled": False},
            "deployment": {
                "role": "exit",
                "inbounds": [{"name": "ru-exit", "port": 19620, "server_name": "example.com"}],
            },
        }
    )
    stored = StoredNode.create(sender, yaml.safe_dump(sender.model_dump(mode="json")))
    nodes = SimpleNamespace(get=lambda id: stored)
    request = {"names": ["pl"], "outbound_tag": AUTO_REVERSE, "peer_revision": stored.revision}
    return receiver, sender, nodes, request


def test_reverse_pair_must_match_ports_and_hosts(factory):
    receiver, sender, nodes, request = pair()
    assert resolve_reverse(nodes, factory, receiver, request)[0] == sender
    data = receiver.model_dump()
    data["tunnels"][0]["target_port"] = 19621
    with pytest.raises(ValidationError):
        resolve_reverse(nodes, factory, Node.model_validate(data), request)


def test_reverse_credentials_are_only_forwarded_to_receiver(factory):
    receiver, sender, nodes, request = pair()
    credentials = {"tag": "reverse-exit", "private-test": "fixture"}
    calls = []

    def execute(node, action, backup, options):
        calls.append((node.id, action, options))
        if action == "reverse_exit_prepare":
            yield ExecutionEvent(reverse_outbound=credentials)
        else:
            yield ExecutionEvent(message="Receiver ready")

    service = ReverseLinkOperation(nodes, factory, SimpleNamespace(execute=execute))
    events = list(service.run(receiver, {"tunnel_setup": request}))
    assert calls[0][:2] == (sender.id, "reverse_exit_prepare")
    assert calls[1][0:2] == (receiver.id, "tunnel_setup")
    assert calls[1][2]["reverse_outbounds"] == {"pl": credentials}
    assert all(event.reverse_outbound is None for event in events)
    assert all("private-test" not in event.message for event in events)


def test_live_inbound_exports_only_client_material():
    inbound = {"name": "ru", "port": 19620, "server_name": "example.com", "target_port": 443}
    item = {
        "listen": "127.0.0.1",
        "port": 19620,
        "protocol": "vless",
        "enable": True,
        "settings": {
            "clients": [
                {
                    "id": "78c1e57f-f790-4d2e-8971-d895df3c4f1b",
                    "enable": True,
                    "flow": "xtls-rprx-vision",
                    "email": "nodekit-ru",
                }
            ]
        },
        "streamSettings": {
            "network": "tcp",
            "security": "reality",
            "realitySettings": {
                "serverNames": ["example.com"],
                "dest": "example.com:443",
                "shortIds": ["1234"],
                "privateKey": "must-not-export",
                "settings": {"publicKey": "example-public"},
            },
        },
    }
    result = client_outbound(item, inbound)
    assert result["settings"]["vnext"][0]["port"] == 19620
    assert "must-not-export" not in str(result)
    public = copy.deepcopy(item)
    public["listen"] = "0.0.0.0"
    with pytest.raises(ValueError):
        client_outbound(public, inbound)
