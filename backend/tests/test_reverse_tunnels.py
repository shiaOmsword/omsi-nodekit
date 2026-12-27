import copy
import json

import pytest
from pydantic import ValidationError

from app.agent.tunnel_control import TunnelController
from app.agent.tunnel_errors import TunnelPreflightError
from app.agent.tunnel_forward import TunnelForward, reverse_listener_ready
from app.entities import Node
from app.entities.tunnel import Tunnel
from tests.test_subscriptions import owned as owned
from tests.test_tunnels import operation as operation


def test_reverse_roles_and_unit_rendering(node, renderer):
    data = node.model_dump()
    tunnel = {
        "name": "pl-reverse",
        "host": "203.0.113.10",
        "mode": "reverse_sender",
        "local_port": data["panel"]["port"],  # remote, not a local collision
        "target_port": 19620,
    }
    data["tunnels"] = [tunnel]
    configured = Node.model_validate(data)
    unit = renderer.tunnel_unit(configured, 0)
    assert "Type=forking" in unit
    assert f"-f -R 127.0.0.1:{tunnel['local_port']}:127.0.0.1:19620" in unit
    assert "BatchMode=yes" in unit and "ExitOnForwardFailure=yes" in unit
    assert "Restart=always" in unit
    tunnel.update(mode="reverse_receiver", local_port=18443)
    receiver = Node.model_validate(data)
    assert not any(name.endswith("-pl-reverse.service") for name in renderer.artifacts(receiver))
    tunnel["tls"] = {"port": 4443, "server_name": "example.com"}
    with pytest.raises(ValidationError):
        Tunnel.model_validate(tunnel)


def configure_receiver(operation, monkeypatch, address="127.0.0.1"):
    context = operation.owned.context
    tunnel = context.node["tunnels"][0]
    tunnel["mode"] = "reverse_receiver"
    context.payload["files"].pop(context.unit(tunnel["name"]))
    command = context.command

    def receive(args, **kwargs):
        if args[0] == "ss":
            return f'LISTEN 0 128 {address}:{tunnel["local_port"]} 0.0.0.0:* users:(("sshd",pid=10,fd=8))'
        return command(args, **kwargs)

    monkeypatch.setattr(context, "command", receive)
    return context, tunnel


def test_receiver_routes_without_creating_or_touching_local_ssh_unit(operation, monkeypatch):
    context, tunnel = configure_receiver(operation, monkeypatch)
    operation.manager.apply(operation.owned.base)
    assert not operation.unit.exists()
    assert not any(c[:2] == ["systemctl", "enable"] for c in operation.owned.calls)
    outbound = operation.state.config["outbounds"][-1]
    assert outbound["settings"]["vnext"][0]["address"] == "127.0.0.1"
    assert outbound["settings"]["vnext"][0]["port"] == tunnel["local_port"]
    with pytest.raises(TunnelPreflightError):
        TunnelForward(context, operation.manager.host, tunnel, service_only=True)


@pytest.mark.parametrize("address", ["0.0.0.0", "203.0.113.10", "*"])
def test_receiver_refuses_public_listener_before_xray_changes(operation, monkeypatch, address):
    context, tunnel = configure_receiver(operation, monkeypatch, address)
    original = copy.deepcopy(operation.state.config)
    assert not reverse_listener_ready(context, operation.manager.host, tunnel["local_port"])
    with pytest.raises(RuntimeError):
        operation.manager.apply(operation.owned.base)
    assert operation.state.config == original
    assert "xray/update" not in operation.state.calls


def test_reverse_sender_installs_service_without_xray_mutation(operation):
    context = operation.owned.context
    context.policy["remote_root"] = str(operation.owned.base.parent)
    tunnel = context.node["tunnels"][0]
    tunnel["mode"] = "reverse_sender"
    context.payload["options"] = {
        "tunnel_control": {"names": [tunnel["name"]], "operation": "install"}
    }
    original = copy.deepcopy(operation.state.config)
    TunnelController(context, operation.manager.host).apply()
    assert operation.unit.is_file()
    assert operation.state.active and operation.state.enabled
    assert operation.state.config == original and "xray/update" not in operation.state.calls
    manifest = json.loads((operation.owned.base / "manifest.json").read_bytes())
    assert manifest["node"]["tunnels"] == [tunnel]
    with pytest.raises(TunnelPreflightError):
        TunnelForward(context, operation.manager.host, tunnel)


def test_failed_reverse_start_rolls_back_service_and_manifest(operation, monkeypatch):
    context = operation.owned.context
    context.policy["remote_root"] = str(operation.owned.base.parent)
    tunnel = context.node["tunnels"][0]
    tunnel["mode"] = "reverse_sender"
    context.payload["options"] = {
        "tunnel_control": {"names": [tunnel["name"]], "operation": "install"}
    }
    path = operation.owned.base / "manifest.json"
    original = path.read_bytes()
    monkeypatch.setattr(TunnelForward, "ready", lambda self: False)
    with pytest.raises(TunnelPreflightError):
        TunnelController(context, operation.manager.host).apply()
    assert not operation.unit.exists()
    assert path.read_bytes() == original
    assert not operation.state.active and not operation.state.enabled


def test_receiver_prepares_auto_outbound_without_manual_template(operation, monkeypatch):
    from app.agent import tunnel_manager
    from app.agent.tunnel_setup import TunnelSetup
    from app.agent.xray_template import fingerprint

    context, tunnel = configure_receiver(operation, monkeypatch)
    manager = TunnelSetup(
        context, operation.manager.host, operation.manager.database, operation.manager.inspector
    )
    monkeypatch.setattr("app.agent.xray_change.managed_api", tunnel_manager.managed_api)
    monkeypatch.setattr(manager, "probe", lambda *a: None)
    monkeypatch.setattr(manager, "verify", lambda *a, **k: None)
    monkeypatch.setattr(manager, "verify_return_traffic", lambda *a: None)
    original = copy.deepcopy(operation.state.config)
    source = next(o for o in original["outbounds"] if o["tag"] == "exit")
    context.payload["options"] = {
        "tunnel_setup": {
            "names": [tunnel["name"]],
            "outbound_tag": "nodekit-auto-reverse",
            "expected_fingerprint": fingerprint(original),
        },
        "reverse_outbounds": {tunnel["name"]: source},
    }
    manager.apply(operation.owned.base)
    assert len(operation.state.config["outbounds"]) == len(original["outbounds"]) + 1
    assert operation.state.config["routing"] == original["routing"]
    assert (
        operation.state.config["outbounds"][-1]["settings"]["vnext"][0]["port"]
        == tunnel["local_port"]
    )
    assert not operation.unit.exists()
