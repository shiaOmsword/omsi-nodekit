"""TLS stream for SSH forwarding; OpenSSH still authenticates its own peer."""

import shlex

from framework.messages import MessageKey
from framework.messages import text as message_text

from .tunnel_errors import TunnelPreflightError


def tls_proxy_command(tunnel):
    tls = tunnel["tls"]
    # OpenSSH prefixes ProxyCommand with exec before invoking the shell.
    return shlex.join(
        [
            "openssl",
            "s_client",
            "-quiet",
            "-no_ign_eof",
            # SSH is a binary stream, never interpret its bytes as s_client commands.
            "-nocommands",
            "-connect",
            f"{tunnel['host']}:{tls['port']}",
            "-servername",
            tls["server_name"],
            "-verify_hostname",
            tls["server_name"],
            "-verify_return_error",
            "-verifyCAfile",
            tls["ca_file"],
            "-min_protocol",
            "TLSv1.2",
        ]
    )


def require_tls_prerequisites(context, tunnel):
    tls = tunnel.get("tls")
    if not tls:
        return
    launch = ["runuser", "-u", tunnel["user"], "--"]
    try:
        context.command(launch + ["openssl", "version"])
    except RuntimeError as exc:
        raise TunnelPreflightError(
            message_text(MessageKey.TUNNEL_TLS_OPENSSL_REQUIRED, user=tunnel["user"])
        ) from exc
    try:
        for flag in ("-f", "-r"):
            context.command(launch + ["test", flag, tls["ca_file"]])
    except RuntimeError as exc:
        raise TunnelPreflightError(
            message_text(
                MessageKey.TUNNEL_TLS_CA_UNREADABLE, user=tunnel["user"], path=tls["ca_file"]
            )
        ) from exc
