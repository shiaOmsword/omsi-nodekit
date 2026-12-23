import json
from datetime import datetime, timezone

from framework.messages import MessageKey
from framework.messages import text as message_text

from .attach_caddy import attachment_status
from .caddy import CaddyInspector
from .discovery import SystemInventory
from .egress import routing_inventory
from .firewall import inspect_firewall, network_checks, public_firewall
from .host import HostEnvironment
from .host_maintenance import HostMaintenance
from .panel_access import access_status
from .panels import PanelInspector
from .preflight import PrerequisiteInspector
from .ssh_routes import exit_inventory
from .tcp_tuning import TCPConfigurator
from .tls_renewal import inspect_tls_listeners
from .tunnel_forward import reverse_listener_ready
from .tunnel_history import inspect_tunnel_history
from .xray_template import saved_routing_inventory


class InstallationInspector:
    def __init__(self, context):
        self.context = context
        self.inventory = SystemInventory(context)
        self.panels = PanelInspector(self.inventory)
        self.selected = None
        self.report = None

    def inspect(self):
        inventory = self.inventory
        containers = inventory.containers()
        findings = self.panels.discover(containers)
        self.selected = self.panels.select(findings)
        prerequisites = PrerequisiteInspector(self.context)
        capabilities = prerequisites.capabilities()
        observed_at = datetime.now(timezone.utc)
        self.report = {
            "observed_at": observed_at.isoformat(),
            "ssh_host": self.context.node["ssh"]["host"],
            "ssh_port": self.context.node["ssh"]["port"],
            "panels": findings,
            "selected_panel": self.selected["id"] if self.selected else None,
            "caddy": CaddyInspector(inventory).discover(containers),
            "capabilities": capabilities,
            "profiles": prerequisites.profiles(capabilities),
            "warnings": list(dict.fromkeys(inventory.warnings)),
        }
        if self.selected and self.selected["installation"] == "managed":
            self.report["caddy_attachment"] = attachment_status(self.context)
        if not self.selected and len(findings) > 1:
            self.report["warnings"].append(message_text(MessageKey.INSPECTION_MULTIPLE))
        self.report["firewall"] = public_firewall(inspect_firewall(self.context))
        self.report["network_checks"] = network_checks(self.context, self.report)
        self.report["panel_access"] = access_status(self.context, self)
        self.report["egress"] = routing_inventory(self.context, self)
        self.report["routing"] = saved_routing_inventory(self.context, self)
        self.report["ssh_exits"] = exit_inventory(self.context, self)
        self.report["tcp_tuning"] = TCPConfigurator(self.context).inspect()
        # Read-only systemd health; never claim that an active SSH process proves
        # VLESS authentication or actual egress return traffic.
        if capabilities.get("systemctl"):
            self.report["tls_listeners"] = inspect_tls_listeners(self.context)
            self.report["tunnels"] = [
                self.tunnel_finding(t, observed_at) for t in self.context.node["tunnels"][:24]
            ]
            if self.context.payload.get("action") in {"check", "host_maintenance"}:
                self.report["host_maintenance"] = HostMaintenance(self.context, self).inspect(
                    observed_at
                )
        self.publish()
        self.context.emit(message_text(MessageKey.INSPECTION_COMPLETED))
        return self.report

    def tunnel_finding(self, tunnel, observed_at):
        context = self.context
        mode = tunnel.get("mode", "local")
        unit = context.unit(tunnel["name"])
        finding = {
            "mode": mode,
            "name": tunnel["name"],
            "host": tunnel["host"],
            "ssh_port": tunnel["ssh_port"],
            "local_port": tunnel["local_port"],
            "target_port": tunnel["target_port"],
        }
        if mode == "reverse_receiver":
            return {
                **finding,
                "installed": False,
                "active": reverse_listener_ready(
                    context, HostEnvironment(context), tunnel["local_port"]
                ),
                "enabled": False,
                "history": None,
            }
        installed = (
            context.status(["test", "-f", context.policy["unit_directory"] + "/" + unit]) == 0
        )
        return {
            **finding,
            "installed": installed,
            "active": context.status(["systemctl", "is-active", "--quiet", unit]) == 0,
            "history": inspect_tunnel_history(context, unit, observed_at),
            "enabled": context.status(["systemctl", "is-enabled", "--quiet", unit]) == 0,
        }

    def publish(self):
        print(json.dumps({"report": self.report}), flush=True)

    def database(self):
        return self.panels.database(self.selected)
