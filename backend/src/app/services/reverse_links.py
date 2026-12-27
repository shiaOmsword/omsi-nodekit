"""Controller-side orchestration of explicitly paired reverse SSH endpoints."""

from app.entities import ExecutionEvent, NodeFactory, NodeState
from app.ports import NodeExecutor, NodeRepository
from framework.entities import ConflictError, InfrastructureError, ValidationError
from framework.messages import MessageKey
from framework.messages import text as message_text

AUTO_REVERSE = "nodekit-auto-reverse"


def resolve_reverse(nodes, factory, node, request):
    if request["outbound_tag"] != AUTO_REVERSE:
        return None
    if len(request["names"]) != 1 or request.get("balancer_tag"):
        raise ValidationError(message_text(MessageKey.TUNNEL_CONFIG_INVALID))
    name = request["names"][0]
    link = next((item for item in node.reverse_links if item.receiver == name), None)
    if link is None:
        raise ValidationError(message_text(MessageKey.TUNNEL_CONFIG_INVALID))
    stored = nodes.get(link.sender_node)
    if request.get("peer_revision") and request["peer_revision"] != stored.revision:
        raise ConflictError(message_text(MessageKey.CONFIGURATION_CHANGED))
    sender = factory.from_yaml(stored.yaml)
    receiver = next(t for t in node.tunnels if t.name == name)
    tunnel = next((t for t in sender.tunnels if t.name == link.sender_tunnel), None)
    inbound = (
        next((i for i in sender.deployment.inbounds if i.name == link.inbound), None)
        if sender.deployment
        else None
    )
    if (
        stored.state != NodeState.ACTIVE
        or sender.panel.installation != "managed"
        or not tunnel
        or tunnel.mode != "reverse_sender"
        or not inbound
        or inbound.listen != "127.0.0.1"
        or receiver.host.lower() != sender.ssh.host.lower()
        or tunnel.host.lower() != node.ssh.host.lower()
        or tunnel.ssh_port != node.ssh.port
        or receiver.local_port != tunnel.local_port
        or receiver.target_port != tunnel.target_port
        or inbound.port != tunnel.target_port
    ):
        raise ValidationError(message_text(MessageKey.TUNNEL_CONFIG_INVALID))
    return sender, tunnel, inbound, stored.revision


class ReverseLinkOperation:
    def __init__(self, nodes: NodeRepository, factory: NodeFactory, executor: NodeExecutor):
        self.nodes, self.factory, self.executor = nodes, factory, executor

    def run(self, node, options):
        request = options["tunnel_setup"]
        sender, tunnel, inbound, _ = resolve_reverse(self.nodes, self.factory, node, request)
        outbound = None
        for event in self.executor.execute(
            sender,
            "reverse_exit_prepare",
            None,
            {"sender": tunnel.name, "inbound": inbound.name},
        ):
            if event.reverse_outbound is not None:
                if outbound is not None:
                    raise InfrastructureError(message_text(MessageKey.REMOTE_EVENT_INVALID))
                outbound = event.reverse_outbound
            elif event.message is not None:
                yield event
            elif event.report is not None:
                continue  # sender inventory must not replace the receiver report
            else:
                raise InfrastructureError(message_text(MessageKey.REMOTE_EVENT_INVALID))
        if outbound is None:
            raise InfrastructureError(message_text(MessageKey.REMOTE_EVENT_INVALID))
        # Do not log, return in a report or persist the peer credentials in the local job.
        resolve_reverse(self.nodes, self.factory, node, request)
        yield ExecutionEvent(
            message=message_text(
                MessageKey.TUNNEL_STAGE,
                stage="Reverse SSH: exit prepared; applying receiving outbound",
            )
        )
        yield from self.executor.execute(
            node,
            "tunnel_setup",
            None,
            {**options, "reverse_outbounds": {request["names"][0]: outbound}},
        )
