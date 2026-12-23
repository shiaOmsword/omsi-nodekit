"""Orchestrate the exit listener and ingress migration as one controller job."""

from app.entities import ExecutionEvent, NodeFactory, NodeState, StoredNode
from app.entities.network import TunnelTLSRequest
from app.entities.tunnel import TunnelTLS
from app.ports import NodeExecutor, NodeRepository
from framework.entities import ConflictError, InfrastructureError, ValidationError, YamlCodec
from framework.messages import MessageKey
from framework.messages import text as message_text


def resolve_tls(nodes, factory, node, request):
    stored = nodes.get(request.exit_node_id)
    if stored.revision != request.exit_revision:
        raise ConflictError(message_text(MessageKey.CONFIGURATION_CHANGED))
    exit_node = factory.from_yaml(stored.yaml)
    tunnels = {t.name: t for t in node.tunnels}
    target = tunnels.get(request.name)
    if (
        node.panel.installation != "managed"
        or stored.state == NodeState.ARCHIVED
        or exit_node.id == node.id
        or not target
        or target.mode != "local"
        or target.host.lower() != exit_node.ssh.host.lower()
    ):
        raise ValidationError(message_text(MessageKey.TLS_SETUP_INVALID))
    if request.reuse_name:
        sibling = tunnels.get(request.reuse_name)
        if (
            not sibling
            or sibling.mode != "local"
            or not sibling.tls
            or sibling.host.lower() != target.host.lower()
            or sibling.ssh_port != target.ssh_port
        ):
            raise ValidationError(message_text(MessageKey.TLS_SETUP_INVALID))
        tls = sibling.tls
    else:
        tls = TunnelTLS(
            port=request.port,
            server_name=request.server_name,
            ca_file=f"/etc/nodekit/tls/{exit_node.id}-{request.port}.pem",
        )
        if tls.port in {target.ssh_port, exit_node.ssh.port}:
            raise ValidationError(message_text(MessageKey.TLS_SETUP_INVALID))
        if any(
            t.host.lower() == target.host.lower()
            and t.tls
            and t.tls.port == tls.port
            and (t.tls != tls or t.ssh_port != target.ssh_port)
            for t in node.tunnels
        ):
            raise ValidationError(message_text(MessageKey.TLS_SETUP_OWNERSHIP))
    return exit_node, target, tls


class TunnelTLSOperation:
    def __init__(
        self,
        nodes: NodeRepository,
        factory: NodeFactory,
        executor: NodeExecutor,
        yaml_codec: YamlCodec,
    ):
        self.nodes, self.factory, self.executor, self.yaml = nodes, factory, executor, yaml_codec

    def run(self, node, options):
        request = TunnelTLSRequest.model_validate(options["tunnel_tls"])
        original = self.nodes.get(node.id)
        if original.revision != options["source_revision"]:
            raise ConflictError(message_text(MessageKey.CONFIGURATION_CHANGED))
        exit_node, target, tls = resolve_tls(self.nodes, self.factory, node, request)
        document = self.yaml.loads(original.yaml)
        for tunnel in document["tunnels"]:
            if tunnel["name"] == target.name:
                tunnel["tls"] = tls.model_dump(mode="json")
        updated_yaml = self.yaml.dumps(document)
        updated = self.factory.from_yaml(updated_yaml)
        certificate = None
        if not request.reuse_name:
            for event in self.executor.execute(
                exit_node,
                "tunnel_tls_listener",
                None,
                {
                    "tls_listener": {
                        "port": tls.port,
                        "server_name": tls.server_name,
                        "ssh_port": target.ssh_port,
                        "source_ip": str(request.source_ip),
                    },
                },
            ):
                if event.certificate is not None:
                    if certificate is not None:
                        raise InfrastructureError(message_text(MessageKey.TLS_SETUP_CERTIFICATE))
                    certificate = event.certificate
                elif event.message is not None:
                    yield event
                else:
                    raise InfrastructureError(message_text(MessageKey.REMOTE_EVENT_INVALID))
            if not certificate:
                raise InfrastructureError(message_text(MessageKey.TLS_SETUP_CERTIFICATE))
            yield ExecutionEvent(message=message_text(MessageKey.TLS_SETUP_RETAINED))
        # The source record cannot be edited while this job is active. Verify both
        # revisions again before touching the installed source service.
        if self.nodes.get(node.id).revision != original.revision:
            raise ConflictError(message_text(MessageKey.CONFIGURATION_CHANGED))
        resolve_tls(self.nodes, self.factory, node, request)
        yield ExecutionEvent(message=message_text(MessageKey.TLS_SETUP_APPLY, name=target.name))
        for event in self.executor.execute(
            updated,
            "tunnel_tls_apply",
            None,
            {"tunnel_restart": {"names": [target.name]}, "certificate": certificate},
        ):
            yield event
        try:
            self.nodes.save_if_revision(StoredNode.create(updated, updated_yaml), original.revision)
        except ConflictError as exc:
            raise ConflictError(message_text(MessageKey.TLS_SETUP_CONFLICT)) from exc
        yield ExecutionEvent(message=message_text(MessageKey.TLS_SETUP_SAVED))
