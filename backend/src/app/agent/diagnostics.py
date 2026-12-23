import shutil
import urllib.error
import urllib.request

from framework.messages import MessageKey
from framework.messages import text as message_text

from .context import AgentContext
from .host import HostEnvironment
from .panel_access import panel_bind
from .tunnel_forward import reverse_listener_ready


class Diagnostics:
    def __init__(self, context: AgentContext, host: HostEnvironment):
        self.context = context
        self.host = host

    def check(self, node, base):
        failures = []
        panel = node["panel"]
        url = f"http://{panel_bind(node)}:{panel['port']}{panel['base_path']}"
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(url, timeout=self.context.policy["http_timeout"]) as response:
                if response.status != 200:
                    raise RuntimeError(message_text(MessageKey.HTTP_STATUS, status=response.status))
            self.context.emit(message_text(MessageKey.PANEL_HTTP_OK))
        except (OSError, urllib.error.URLError, RuntimeError) as exc:
            failures.append(message_text(MessageKey.PANEL_HTTP_FAILED, reason=exc))
        target = node.get("deployment")
        subscription_open = (
            self.host.port_open(panel["subscription_port"], target["subscription_bind"])
            if target
            else self.host.port_open(panel["subscription_port"])
        )
        if subscription_open:
            self.context.emit(message_text(MessageKey.SUBSCRIPTION_TCP_OK))
        else:
            failures.append(message_text(MessageKey.SUBSCRIPTION_TCP_FAILED))
        for failure in failures:
            self.context.emit(failure, "error")
        if failures:
            raise RuntimeError(message_text(MessageKey.DIAGNOSTICS_FAILED, count=len(failures)))
        self.check_transport(node)

    def check_transport(self, node, *, raise_on_failure=True):
        failures = []
        for tunnel in node["tunnels"]:
            unit = self.context.unit(tunnel["name"])
            mode = tunnel.get("mode", "local")
            if mode == "reverse_receiver":
                ready = reverse_listener_ready(self.context, self.host, tunnel["local_port"])
            else:
                port = tunnel["target_port" if mode == "reverse_sender" else "local_port"]
                ready = self.context.status(
                    ["systemctl", "is-active", "--quiet", unit]
                ) == 0 and self.host.port_open(port)
            if not ready:
                failures.append(message_text(MessageKey.TUNNEL_FAILED, name=tunnel["name"]))
            else:
                self.context.emit(message_text(MessageKey.TUNNEL_AVAILABLE, name=tunnel["name"]))
        if node.get("probe"):
            if not shutil.which("curl"):
                failures.append(message_text(MessageKey.PROBE_CURL_REQUIRED))
            else:
                probe = node["probe"]
                try:
                    self.context.command(
                        [
                            "curl",
                            "--noproxy",
                            "",
                            "--fail",
                            "--silent",
                            "--show-error",
                            "--max-time",
                            str(self.context.policy["probe_timeout"]),
                            "--proxy",
                            f"socks5h://127.0.0.1:{probe['socks_port']}",
                            probe["url"],
                        ],
                        timeout=self.context.policy["probe_timeout"] + 5,
                    )
                    self.context.emit(message_text(MessageKey.PROXY_HTTPS_OK))
                except RuntimeError as exc:
                    failures.append(message_text(MessageKey.PROXY_PROBE_FAILED, reason=exc))
        else:
            self.context.emit(message_text(MessageKey.PROBE_NOT_CONFIGURED), "warning")
        if node["caddy"]["enabled"]:
            self.context.emit(
                message_text(MessageKey.EXTERNAL_CHECK_REQUIRED),
                "warning",
            )
        for failure in failures:
            self.context.emit(failure, "error")
        if failures and raise_on_failure:
            raise RuntimeError(message_text(MessageKey.DIAGNOSTICS_FAILED, count=len(failures)))
        return failures
