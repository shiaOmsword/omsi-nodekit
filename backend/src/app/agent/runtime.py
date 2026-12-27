import base64
import json
import os
import tempfile
from pathlib import Path

from app.defaults import XUI_DATABASE_FILE
from framework.messages import MessageKey
from framework.messages import text as message_text

from .adaptive_deployment import AdaptiveDeployment
from .backup_client_import import BackupClientImporter
from .configure import ConfigureSubscriptions
from .context import AgentContext
from .database import PanelDatabase
from .deployment import DeploymentService
from .diagnostics import Diagnostics
from .egress import egress_diagnostics
from .existing_diagnostics import ExistingDiagnostics
from .host import HostEnvironment
from .host_maintenance import HostMaintenance
from .inbound_manager import InboundManager
from .inspection import InstallationInspector
from .network_benchmark import NetworkBenchmark
from .reverse_exit import prepare_reverse_exit
from .subscription_maintenance import SubscriptionMaintenanceAgent
from .subscriptions import SubscriptionDiagnostics
from .system_backup import SystemRestorer, create_bundle
from .tcp_tuning import TCPConfigurator
from .tls_renewal import renew_listener
from .traffic_probe import TrafficProbe
from .tunnel_control import TunnelController
from .tunnel_manager import TunnelManager
from .tunnel_restart import TunnelRestarter
from .tunnel_routing import TunnelRouter
from .tunnel_setup import TunnelSetup
from .tunnel_tls_setup import TLSListener, prepare_ingress
from .wireguard import WireGuardManager
from .xhttp_manager import XHTTPManager
from .xray_routing import XrayConfigurator


class RemoteAgent:
    def __init__(self, payload):
        self.context = AgentContext(payload)
        self.host = HostEnvironment(self.context)
        self.database = PanelDatabase(self.context)
        self.diagnostics = Diagnostics(self.context, self.host)
        self.deployment = DeploymentService(
            self.context, self.host, self.database, self.diagnostics
        )

    def run(self):
        os.umask(0o077)
        self.host.environment()
        import fcntl

        context = self.context
        action = context.payload["action"]
        base = context.directory()
        with open(context.policy["lock_file"], "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError(message_text(MessageKey.REMOTE_OPERATION_RUNNING)) from exc
            inspector = InstallationInspector(context)
            if action in {"fresh", "restore"}:
                if any(t.get("mode", "local") != "local" for t in context.node["tunnels"]):
                    raise RuntimeError(message_text(MessageKey.TUNNEL_CONFIG_INVALID))
                if context.node["panel"]["installation"] != "managed":
                    raise RuntimeError(message_text(MessageKey.EXISTING_READ_ONLY))
                report = inspector.inspect()
                if context.node.get("deployment"):
                    AdaptiveDeployment(
                        context, self.host, self.database, self.diagnostics, inspector
                    ).deploy(base)
                    inspector = InstallationInspector(context)
                    inspector.inspect()
                    return
                if context.node["caddy"]["enabled"] and report["caddy"]:
                    raise RuntimeError(message_text(MessageKey.CADDY_EXISTING_GUARD))
                self.deployment.deploy(context.payload, base)
            elif action == "doctor":
                inspector.inspect()
                # Always use actual discovered settings, including managed Docker panels.
                # Record every subsystem result before failing the aggregate doctor job.
                failures = ExistingDiagnostics(context, inspector).check(raise_on_failure=False)
                failures += SubscriptionDiagnostics(context, inspector).check()
                failures += egress_diagnostics(context, inspector)
                inspector.publish()
                failures += self.diagnostics.check_transport(context.node, raise_on_failure=False)
                if failures:
                    raise RuntimeError(
                        message_text(MessageKey.DIAGNOSTICS_FAILED, count=len(failures))
                    )
            elif action == "check":
                inspector.inspect()
                context.emit(message_text(MessageKey.ENVIRONMENT_CHECK_COMPLETED))
            elif action == "host_maintenance":
                inspector.inspect()
                try:
                    HostMaintenance(context, inspector).apply()
                finally:
                    InstallationInspector(context).inspect()
            elif action == "inbound":
                inspector.inspect()
                try:
                    InboundManager(context, self.host, self.database, inspector).apply(base)
                finally:
                    inspector = InstallationInspector(context)
                    inspector.inspect()
            elif action == "subscription_maintenance":
                inspector.inspect()
                SubscriptionMaintenanceAgent(context, self.host, self.database, inspector).apply(
                    base
                )
                inspector = InstallationInspector(context)
                inspector.inspect()
            elif action == "client_import":
                inspector.inspect()
                try:
                    BackupClientImporter(context, self.database, inspector).apply(base)
                finally:
                    inspector = InstallationInspector(context)
                    inspector.inspect()
            elif action == "wireguard":
                inspector.inspect()
                try:
                    WireGuardManager(context, self.host, self.database, inspector).apply(base)
                finally:
                    inspector = InstallationInspector(context)
                    inspector.inspect()
            elif action == "xhttp":
                inspector.inspect()
                try:
                    XHTTPManager(context, self.host, self.database, inspector).apply(base)
                finally:
                    inspector = InstallationInspector(context)
                    inspector.inspect()
            elif action in {"tunnel_setup", "tunnel_control", "xray"}:
                inspector.inspect()
                try:
                    if action == "tunnel_control":
                        TunnelController(context, self.host).apply()
                    else:
                        manager = TunnelSetup if action == "tunnel_setup" else XrayConfigurator
                        manager(context, self.host, self.database, inspector).apply(base)
                finally:
                    inspector = InstallationInspector(context)
                    inspector.inspect()
            elif action == "tunnel_route":
                inspector.inspect()
                try:
                    TunnelRouter(context, self.host, self.database, inspector).apply(base)
                finally:
                    inspector = InstallationInspector(context)
                    inspector.inspect()
            elif action == "tls_renew":
                try:
                    renew_listener(context)
                finally:
                    try:
                        inspector.inspect()
                    except Exception:
                        context.emit(message_text(MessageKey.TLS_SETUP_INVENTORY), "warning")
            elif action == "reverse_exit_prepare":
                inspector.inspect()
                outbound = prepare_reverse_exit(context, self.host, self.database, inspector, base)
                print(json.dumps({"reverse_outbound": outbound}), flush=True)
            elif action == "tunnel_tls_listener":
                listener = TLSListener(context, self.host)
                certificate = listener.apply()
                context.emit(message_text(MessageKey.TLS_SETUP_LISTENER_READY, port=listener.port))
                print(json.dumps({"certificate": certificate}), flush=True)
            elif action == "tunnel_tls_apply":
                inspector.inspect()
                prepare_ingress(context)
                TunnelRestarter(context, self.host, self.database, inspector).apply()
                try:
                    InstallationInspector(context).inspect()
                except Exception:
                    # Migration was committed. Do not lose the saved TLS settings
                    # just because the independent follow-up inventory failed.
                    context.emit(message_text(MessageKey.TLS_SETUP_INVENTORY), "warning")
            elif action == "tunnel_restart":
                inspector.inspect()
                try:
                    TunnelRestarter(context, self.host, self.database, inspector).apply()
                finally:
                    inspector = InstallationInspector(context)
                    inspector.inspect()
            elif action == "tunnel":
                inspector.inspect()
                try:
                    TunnelManager(context, self.host, self.database, inspector).apply(base)
                finally:
                    inspector = InstallationInspector(context)
                    inspector.inspect()
            elif action == "system_backup":
                inspector.inspect()
                data = create_bundle(context, self.database, inspector)
                print(json.dumps({"backup": base64.b64encode(data).decode()}), flush=True)
                context.emit(message_text(MessageKey.BACKUP_DOWNLOADED))
            elif action == "system_restore":
                inspector.inspect()
                SystemRestorer(context, inspector).apply()
                inspector.inspect()
            elif action == "network_benchmark":
                inspector.inspect()
                NetworkBenchmark(context, inspector).run()
            elif action == "tcp_tuning":
                TCPConfigurator(context).apply()
            elif action == "traffic":
                inspector.inspect()
                try:
                    failures = TrafficProbe(context, self.host, inspector).run()
                    if failures:
                        raise RuntimeError(
                            message_text(MessageKey.DIAGNOSTICS_FAILED, count=len(failures))
                        )
                finally:
                    inspector.publish()
            elif action in {"configure", "attach_caddy"}:
                inspector.inspect()
                ConfigureSubscriptions(
                    context, self.host, self.database, self.diagnostics, inspector
                ).apply(base)
                inspector = InstallationInspector(context)
                inspector.inspect()
                SubscriptionDiagnostics(context, inspector).check()
                inspector.publish()
            elif action == "backup":
                inspector.inspect()
                source = inspector.database()
                if not source.is_file():
                    raise RuntimeError(message_text(MessageKey.MANAGED_DATABASE_MISSING))
                with tempfile.TemporaryDirectory() as temporary:
                    destination = Path(temporary) / XUI_DATABASE_FILE
                    self.database.snapshot(source, destination)
                    if destination.stat().st_size > context.limits["backup_bytes"]:
                        raise RuntimeError(message_text(MessageKey.DATABASE_TOO_LARGE))
                    print(
                        json.dumps({"backup": base64.b64encode(destination.read_bytes()).decode()}),
                        flush=True,
                    )
                context.emit(message_text(MessageKey.BACKUP_DOWNLOADED))
            else:
                raise RuntimeError(message_text(MessageKey.ACTION_UNKNOWN))
