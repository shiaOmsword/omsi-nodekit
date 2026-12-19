import shlex
from types import SimpleNamespace

import pytest

from app.agent.configure import same_tunnels
from app.agent.tunnel_errors import TunnelPreflightError
from app.agent.tunnel_tls import require_tls_prerequisites
from app.agent.tunnel_unit import render_tunnel_unit, ssh_arguments
from app.entities import Tunnel


def configuration(**kwargs):
    return Tunnel(
        name="tls",
        host="203.0.113.20",
        ssh_port=2222,
        local_port=15443,
        target_port=8443,
        **kwargs,
    ).model_dump(mode="json")


def test_optional_tls_and_legacy_manifest(renderer):
    direct = configuration()
    old = {k: v for k, v in direct.items() if k != "tls"}
    policy, ssh = renderer.policy.model_dump(), renderer.ssh.model_dump()
    assert same_tunnels([direct], [old])
    assert render_tunnel_unit("node", direct, policy, ssh) == render_tunnel_unit(
        "node", old, policy, ssh
    )
    args = ssh_arguments(direct, policy, ssh)
    assert not any("ProxyCommand" in arg for arg in args)


def test_tls_wraps_ssh_without_changing_forward_or_host_key(renderer):
    tunnel = configuration(
        tls={"port": 4443, "server_name": "exit.example.com", "ca_file": "/etc/nodekit/ca.pem"}
    )
    policy, ssh = renderer.policy.model_dump(), renderer.ssh.model_dump()
    unit = render_tunnel_unit("node", tunnel, policy, ssh)
    args = shlex.split(unit.split("ExecStart=", 1)[1].splitlines()[0])
    proxy = next(a for a in args if a.startswith("ProxyCommand="))
    assert shlex.split(proxy.split("=", 1)[1]) == [
        "exec",
        "openssl",
        "s_client",
        "-quiet",
        "-no_ign_eof",
        "-connect",
        "203.0.113.20:4443",
        "-servername",
        "exit.example.com",
        "-verify_hostname",
        "exit.example.com",
        "-verify_return_error",
        "-verifyCAfile",
        "/etc/nodekit/ca.pem",
        "-min_protocol",
        "TLSv1.2",
    ]
    assert args[args.index("-p") + 1] == "2222"
    assert args[-2:] == ["127.0.0.1:15443:127.0.0.1:8443", "omsi@203.0.113.20"]
    assert "StrictHostKeyChecking=yes" in args
    assert "UserKnownHostsFile=" + tunnel["known_hosts_file"] in args
    assert proxy in ssh_arguments(tunnel, policy, ssh, strict=True, control_master=True)
    assert not same_tunnels([tunnel], [configuration()])


@pytest.mark.parametrize(
    "change",
    [
        {"port": 0},
        {"port": 65536},
        {"server_name": "exit.example.com;id"},
        {"ca_file": "/etc/ca.pem %h"},
        {"ca_file": "relative.pem"},
        {"ca_file": "/etc/../private.pem"},
        {"verify": False},
    ],
)
def test_tls_rejects_unsafe_options(change):
    with pytest.raises(ValueError):
        configuration(tls={"port": 4443, "server_name": "exit.example.com", **change})


@pytest.mark.parametrize("failure", ["openssl", "-f", "-r"])
def test_tls_preflight_requires_client_and_ca_before_service_mutation(failure):
    calls = []

    def command(args):
        calls.append(args)
        if failure in args:
            raise RuntimeError()

    context = SimpleNamespace(command=command)
    require_tls_prerequisites(context, configuration())
    assert calls == []
    with pytest.raises(TunnelPreflightError, match="SSH-TLS"):
        require_tls_prerequisites(
            context, configuration(tls={"port": 4443, "server_name": "exit.example.com"})
        )
    assert all(call[:4] == ["runuser", "-u", "omsi", "--"] for call in calls)
