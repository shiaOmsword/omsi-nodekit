"""Canonical unit rendering, shared by controller and stdlib-only agent."""

from app.defaults import NODE_DEFAULTS as D


def render_tunnel_unit(node_id, tunnel, policy, ssh):
    host_key_checking = (
        "accept-new"
        if tunnel.get("host_key_policy", D.tunnel_host_key_policy) == "accept-new"
        else "yes"
    )
    return f"""[Unit]
Description=OMSI {node_id} tunnel {tunnel["name"]}
Wants=network-online.target
After=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
User={tunnel["user"]}
ExecStart={policy["remote_ssh_binary"]} -F none -N -T -p {tunnel["ssh_port"]} -i {tunnel["identity_file"]} -o UserKnownHostsFile={tunnel["known_hosts_file"]} -o StrictHostKeyChecking={host_key_checking} -o IdentitiesOnly=yes -o BatchMode=yes -o ExitOnForwardFailure=yes -o ServerAliveInterval={ssh["alive_interval"]} -o ServerAliveCountMax={ssh["alive_count"]} -o ConnectTimeout={ssh["connect_timeout"]} -o ControlMaster=no -o Compression=no -L 127.0.0.1:{tunnel["local_port"]}:127.0.0.1:{tunnel["target_port"]} {tunnel["user"]}@{tunnel["host"]}
Restart=always
RestartSec={policy["tunnel_restart_seconds"]}

[Install]
WantedBy=multi-user.target
"""
