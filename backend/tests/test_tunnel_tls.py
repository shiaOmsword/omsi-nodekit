import shlex
import shutil
import socket
import ssl
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from app.agent.configure import same_tunnels
from app.agent.tunnel_errors import TunnelPreflightError
from app.agent.tunnel_tls import require_tls_prerequisites, tls_proxy_command
from app.agent.tunnel_unit import destination, render_tunnel_unit, ssh_arguments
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
        "openssl",
        "s_client",
        "-quiet",
        "-no_ign_eof",
        "-nocommands",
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


def create_test_tls_server(tmp_path):
    certificate = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=exit.example.test",
            "-addext",
            "subjectAltName=DNS:exit.example.test",
            "-keyout",
            str(key),
            "-out",
            str(certificate),
        ],
        check=True,
        capture_output=True,
        timeout=15,
    )
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(certificate, key)
    return certificate, server


@pytest.mark.skipif(
    sys.platform != "linux" or not shutil.which("openssl") or not shutil.which("ssh"),
    reason="Requires native Linux OpenSSH and OpenSSL",
)
def test_real_ssh_client_sends_banner_over_verified_tls(tmp_path, renderer):
    certificate, server = create_test_tls_server(tmp_path)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(5)
        tunnel = Tunnel(
            name="local",
            host="127.0.0.1",
            tls={
                "port": listener.getsockname()[1],
                "server_name": "exit.example.test",
                "ca_file": str(certificate),
            },
        ).model_dump(mode="json")

        def receive_banner():
            connection, _ = listener.accept()
            with connection:
                connection.settimeout(5)
                with server.wrap_socket(connection, server_side=True) as secure:
                    secure.sendall(b"SSH-2.0-NodekitTest\r\n")
                    return secure.recv(256)

        with ThreadPoolExecutor(max_workers=1) as pool:
            received = pool.submit(receive_banner)
            command = ssh_arguments(tunnel, renderer.policy.model_dump(), renderer.ssh.model_dump())
            # The fixture intentionally closes before SSH authentication. The test
            # verifies OpenSSH actually launches its ProxyCommand and sends a banner.
            result = subprocess.run(
                command + [destination(tunnel)], capture_output=True, timeout=15
            )
            assert received.result(timeout=6).startswith(b"SSH-2.0-"), result.stderr


@pytest.mark.skipif(
    sys.platform != "linux" or not shutil.which("openssl"),
    reason="Requires native Linux OpenSSL",
)
@pytest.mark.parametrize("initial", [b"Q", b"C", b"K"])
def test_tls_proxy_preserves_binary_command_prefixes(tmp_path, initial):
    certificate, server = create_test_tls_server(tmp_path)
    payload = initial + b"\x00\xffSSH packet"
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(5)
        tunnel = {
            "host": "127.0.0.1",
            "tls": {
                "port": listener.getsockname()[1],
                "server_name": "exit.example.test",
                "ca_file": str(certificate),
            },
        }

        def receive():
            connection, _ = listener.accept()
            with connection:
                connection.settimeout(5)
                with server.wrap_socket(connection, server_side=True) as secure:
                    data = bytearray()
                    while len(data) < len(payload):
                        chunk = secure.recv(len(payload) - len(data))
                        if not chunk:
                            break
                        data.extend(chunk)
                    return bytes(data)

        with ThreadPoolExecutor(max_workers=1) as pool:
            received = pool.submit(receive)
            with subprocess.Popen(
                shlex.split(tls_proxy_command(tunnel)),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            ) as process:
                try:
                    process.stdin.write(payload)
                    process.stdin.flush()
                    assert received.result(timeout=7) == payload
                finally:
                    if process.poll() is None:
                        process.terminate()
                    process.communicate(timeout=5)
