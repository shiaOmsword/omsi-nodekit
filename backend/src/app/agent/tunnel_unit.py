"""Canonical unit rendering, shared by controller and stdlib-only agent."""

import shlex

from app.defaults import NODE_DEFAULTS as D
from framework.messages import MessageKey
from framework.messages import text as message_text

from .tunnel_tls import tls_proxy_command


def ssh_arguments(tunnel, policy, ssh, *, strict=False, control_master=False):
    host_key_checking = (
        "accept-new"
        if not strict and tunnel.get("host_key_policy", D.tunnel_host_key_policy) == "accept-new"
        else "yes"
    )
    args = [
        policy["remote_ssh_binary"],
        "-F",
        "none",
        "-N",
        "-T",
        "-p",
        str(tunnel["ssh_port"]),
        "-i",
        tunnel["identity_file"],
        "-o",
        f"UserKnownHostsFile={tunnel['known_hosts_file']}",
        "-o",
        f"StrictHostKeyChecking={host_key_checking}",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "BatchMode=yes",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        f"ServerAliveInterval={ssh['alive_interval']}",
        "-o",
        f"ServerAliveCountMax={ssh['alive_count']}",
        "-o",
        f"ConnectTimeout={ssh['connect_timeout']}",
        "-o",
        f"ControlMaster={'yes' if control_master else 'no'}",
        "-o",
        "Compression=no",
    ]
    if tunnel.get("tls"):
        args += ["-o", f"ProxyCommand={tls_proxy_command(tunnel)}"]
    return args


def destination(tunnel):
    return f"{tunnel['user']}@{tunnel['host']}"


def render_tunnel_unit(node_id, tunnel, policy, ssh):
    reverse = tunnel.get("mode") == "reverse_sender"
    if tunnel.get("mode") == "reverse_receiver":
        raise ValueError(message_text(MessageKey.TUNNEL_CONFIG_INVALID))
    command = shlex.join(
        [
            *ssh_arguments(tunnel, policy, ssh),
            *(["-f", "-R"] if reverse else ["-L"]),
            f"127.0.0.1:{tunnel['local_port']}:127.0.0.1:{tunnel['target_port']}",
            destination(tunnel),
        ]
    )
    return f"""[Unit]
Description=OMSI {node_id} tunnel {tunnel["name"]}
Wants=network-online.target
After=network-online.target
StartLimitIntervalSec=0

[Service]
Type={"forking" if reverse else "simple"}
User={tunnel["user"]}
ExecStart={command}
Restart=always
RestartSec={policy["tunnel_restart_seconds"]}

[Install]
WantedBy=multi-user.target
"""
