"""Bounded, read-only SSH failure history from the VPS journal.

A systemd start is not an SSH recovery event (Type=simple). Report observed
failure episodes, not inferred downtime or end-to-end availability.
"""

import json
from collections import Counter
from datetime import datetime, timezone

WINDOW_HOURS = (24, 168, 720)
MAX_JOURNAL_ENTRIES = 10_000
HISTORY_QUERY_TIMEOUT = 10
EPISODE_GAP_SECONDS = 90
MAX_EPISODES = 20

# Stable public categories; raw journal messages (which may contain private
# addresses, paths or credentials) never leave the remote agent.
SSH_ERRORS = (
    ("forward_failed", ("open failed:",)),
    ("host_key", ("host key verification failed", "remote host identification has changed")),
    ("auth", ("permission denied", "authentication failed")),
    ("timeout", ("connection timed out", "operation timed out", "not responding", "timeout,")),
    ("refused", ("connection refused",)),
    ("disconnected", ("broken pipe", "connection reset by peer", "closed by remote host")),
    ("network", ("no route to host", "network is unreachable", "could not resolve hostname")),
    (
        "listener",
        (
            "address already in use",
            "could not request local forwarding",
            "remote port forwarding failed",
        ),
    ),
)


def iso_time(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


def error_category(message):
    message = message.lower()
    return next(
        (category for category, patterns in SSH_ERRORS if any(p in message for p in patterns)),
        None,
    )


def parse_journal(raw, unit, start, end):
    lines = [line for line in raw.splitlines() if line.strip() and line != "-- No entries --"]
    limited = len(lines) > MAX_JOURNAL_ENTRIES
    invalid = False
    entries, events = [], []
    for line in lines[-MAX_JOURNAL_ENTRIES:]:
        try:
            record = json.loads(line)
            if not isinstance(record, dict):
                raise ValueError()
            stamp = int(record["__REALTIME_TIMESTAMP"]) // 1_000_000
            if not start <= stamp <= end:
                continue
            message = record.get("MESSAGE")
            if not isinstance(message, str):
                raise ValueError()
        except (ValueError, KeyError, TypeError, OverflowError):
            invalid = True
            continue
        entries.append(stamp)
        if record.get("_PID") == "1" and message.startswith(f"{unit}: Scheduled restart job,"):
            events.append((stamp, "restart"))
        elif record.get("_SYSTEMD_UNIT") == unit and (
            record.get("_COMM") == "ssh" or record.get("SYSLOG_IDENTIFIER") == "ssh"
        ):
            category = error_category(message)
            if category:
                events.append((stamp, category))
    return sorted(entries), sorted(events), limited, invalid


def summarize(events, end, hours, *, partial):
    start = end - hours * 3600
    step = 3600 if hours == 24 else 86400
    buckets = [
        {"start_at": iso_time(stamp), "restarts": 0, "errors": 0}
        for stamp in range(start, end, step)
    ]
    errors = Counter()
    restarts = 0
    episodes = []
    for stamp, kind in events:
        if not start <= stamp <= end:
            continue
        bucket = buckets[min((stamp - start) // step, len(buckets) - 1)]
        if kind == "restart":
            restarts += 1
            bucket["restarts"] += 1
            continue
        errors[kind] += 1
        bucket["errors"] += 1
        if kind == "forward_failed":
            # A failing forwarded channel does not prove that the SSH session is down.
            continue
        if not episodes or stamp - episodes[-1]["last"] > EPISODE_GAP_SECONDS:
            episodes.append({"first": stamp, "last": stamp, "errors": 0})
        episodes[-1]["last"] = stamp
        episodes[-1]["errors"] += 1
    return {
        "hours": hours,
        "partial": partial,
        "restarts": restarts,
        "errors": sum(errors.values()),
        "error_counts": dict(errors),
        "episode_count": len(episodes),
        "longest_episode_seconds": max((e["last"] - e["first"] for e in episodes), default=0),
        "episodes": [
            {
                "first_at": iso_time(e["first"]),
                "last_at": iso_time(e["last"]),
                "errors": e["errors"],
            }
            for e in reversed(episodes[-MAX_EPISODES:])
        ],
        "buckets": buckets,
    }


def inspect_tunnel_history(context, unit, observed_at):
    end = int(observed_at.timestamp())
    start = end - max(WINDOW_HOURS) * 3600
    timeout = min(context.policy["command_timeout"], HISTORY_QUERY_TIMEOUT)
    report = {
        "status": "unavailable",
        "n_restarts": None,
        "first_entry_at": None,
        "last_entry_at": None,
        "windows": [],
    }
    try:
        result = context.runner.completed(
            ["systemctl", "show", "--property=NRestarts", "--value", unit], timeout=timeout
        )
        if not result.returncode and result.stdout.strip().isdigit():
            report["n_restarts"] = int(result.stdout.strip())
    except (RuntimeError, ValueError):
        pass
    try:
        result = context.runner.completed(
            [
                "journalctl",
                "--unit=" + unit,
                "--since=@" + str(start),
                "--until=@" + str(end),
                "--no-pager",
                "--output=json",
                "--output-fields=MESSAGE,_PID,_COMM,_SYSTEMD_UNIT,SYSLOG_IDENTIFIER",
                "--lines=" + str(MAX_JOURNAL_ENTRIES + 1),
            ],
            timeout=timeout,
        )
    except RuntimeError:
        return report
    if result.returncode or (result.stderr.strip() and not result.stdout.strip()):
        return report
    entries, events, limited, invalid = parse_journal(result.stdout, unit, start, end)
    incomplete = invalid or bool(result.stderr.strip())
    report.update(
        status="partial" if limited or incomplete else "available",
        first_entry_at=iso_time(entries[0]) if entries else None,
        last_entry_at=iso_time(entries[-1]) if entries else None,
        recent_events=[
            {"at": iso_time(stamp), "kind": kind} for stamp, kind in reversed(events[-50:])
        ],
        windows=[
            summarize(
                events,
                end,
                hours,
                partial=incomplete
                or (limited and (not entries or entries[0] >= end - hours * 3600)),
            )
            for hours in WINDOW_HOURS
        ],
    )
    return report
