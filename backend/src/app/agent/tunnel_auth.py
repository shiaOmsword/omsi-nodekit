"""Verify the approved SSH endpoint without executing a remote shell command."""

import os
import signal
import subprocess
import tempfile
import time
from contextlib import suppress
from pathlib import Path

from framework.messages import MessageKey
from framework.messages import text as message_text

from .tunnel_errors import TunnelPreflightError
from .tunnel_unit import destination, ssh_arguments


def strict_authenticate(context, tunnel):
    # This agent only runs on Linux; the controller and tests may run on Windows.
    import pwd

    ssh = context.payload["runtime"]["tunnel_ssh"]
    error = TunnelPreflightError(
        message_text(MessageKey.TUNNEL_MIGRATION_AUTH_FAILED, unit=context.unit(tunnel["name"]))
    )
    launch = ["runuser", "-u", tunnel["user"], "--"]
    target = destination(tunnel)
    try:
        account = pwd.getpwnam(tunnel["user"])
        with tempfile.TemporaryDirectory(prefix="nodekit-ssh-") as directory:
            os.chown(directory, account.pw_uid, account.pw_gid)
            control = str(Path(directory) / "control")
            command = (
                launch
                + ssh_arguments(tunnel, context.policy, ssh, strict=True, control_master=True)
                + [
                    "-o",
                    "GlobalKnownHostsFile=none",
                    "-o",
                    "UpdateHostKeys=no",
                    "-o",
                    "ControlPersist=no",
                    "-S",
                    control,
                    target,
                ]
            )
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            try:
                # A private master control socket exists only after authentication;
                # no remote shell, forwarding, or trust-file mutation is needed.
                deadline = time.monotonic() + ssh["connect_timeout"] + 5
                while time.monotonic() < deadline and process.poll() is None:
                    if (
                        Path(control).is_socket()
                        and context.status(
                            launch
                            + [
                                context.policy["remote_ssh_binary"],
                                "-F",
                                "none",
                                "-S",
                                control,
                                "-O",
                                "check",
                                "-p",
                                str(tunnel["ssh_port"]),
                                target,
                            ]
                        )
                        == 0
                    ):
                        return
                    time.sleep(0.1)
                raise error
            finally:
                # Keep the probe in the foreground so failure cannot leak a
                # background master connection on the exit VPS.
                if process.poll() is None:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGTERM)
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        with suppress(ProcessLookupError):
                            os.killpg(process.pid, signal.SIGKILL)
                        process.wait()
    except (OSError, KeyError, RuntimeError) as exc:
        raise error from exc
