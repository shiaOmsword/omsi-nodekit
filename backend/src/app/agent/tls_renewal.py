"""Discover managed TLS listeners and perform explicit early certificate renewal."""

import json

from framework.messages import MessageKey
from framework.messages import text as message_text

from .tls_pki import (
    VERSION,
    ListenerPKI,
    RenewalError,
    certificate_expiry,
    secure_directory,
    secure_file,
)


def listener_root(context):
    return context.directory().parent / ".ssh-tls-listeners" / context.node["id"]


def manager(context, port):
    return ListenerPKI(
        listener_root(context) / str(port),
        context.policy["unit_directory"],
        context.policy["lock_file"],
    )


def inspect_tls_listeners(context):
    root = listener_root(context)
    if not root.is_dir():
        return []
    try:
        secure_directory(root)
        paths = sorted(root.iterdir(), key=lambda p: p.name)[:64]
    except (OSError, RenewalError):
        return []
    result = []
    for path in paths:
        if not path.name.isascii() or not path.name.isdecimal() or len(path.name) > 5:
            continue
        port = int(path.name)
        if not 1 <= port <= 65535 or str(port) != path.name:
            continue
        pki = manager(context, port)
        item = {"port": port, "mode": "invalid", "timer_active": False, "last_state": "unknown"}
        try:
            secure_directory(path)
            marker = json.loads(secure_file(pki.marker))
            if not isinstance(marker, dict) or not isinstance(marker.get("server_name"), str):
                raise ValueError()
            item["server_name"] = marker["server_name"][:253]
            secure_file(pki.cert)
            item["not_after"] = certificate_expiry(pki.cert)
            if marker.get("version") != VERSION:
                item["mode"] = "legacy"
            else:
                marker = pki.validate()
                item.update(
                    mode="managed",
                    ca_sha256=marker["ca_sha256"],
                    ca_not_after=certificate_expiry(pki.ca),
                    timer_active=(
                        context.status(["systemctl", "is-active", "--quiet", pki.timer]) == 0
                        and context.status(["systemctl", "is-enabled", "--quiet", pki.timer]) == 0
                    ),
                )
                if pki.status_path.exists():
                    status = json.loads(secure_file(pki.status_path))
                    if status["state"] not in {"ok", "renewed", "error"}:
                        raise ValueError()
                    item.update(
                        last_state=status["state"],
                        last_attempt=str(status["observed_at"])[:64],
                        error=str(status["detail"])[:300] if status.get("detail") else None,
                    )
                if context.status(["systemctl", "is-failed", "--quiet", pki.worker]) == 0:
                    item["last_state"] = "error"
                    item["error"] = item.get("error") or message_text(MessageKey.TLS_RENEW_FAILED)
        except (OSError, ValueError, KeyError, TypeError, RenewalError):
            item.update(mode="invalid", error=message_text(MessageKey.TLS_RENEW_INVALID))
        result.append(item)
    return result


def renew_listener(context):
    request = context.payload["options"]["tls_renew"]
    port = request["port"]
    if type(port) is not int or not 1 <= port <= 65535:
        raise RuntimeError(message_text(MessageKey.TLS_RENEW_INVALID))
    pki = manager(context, port)
    pki.refresh(force=True, expected_ca=request["expected_ca_sha256"])
    # A successful manual run can repair a previous failed timer invocation.
    if context.status(["systemctl", "is-failed", "--quiet", pki.worker]) == 0:
        context.status(["systemctl", "reset-failed", pki.worker])
    context.emit(
        message_text(MessageKey.TLS_RENEW_DONE, port=port, expires=certificate_expiry(pki.cert))
    )
