import json
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from app.agent.tunnel_history import (
    MAX_EPISODES,
    inspect_tunnel_history,
    parse_journal,
    summarize,
)
from app.entities.installation import TunnelFinding

UNIT = "omsi-ultra-es-2.service"
NOW = 1_800_000_000


def row(stamp, message, **fields):
    return json.dumps(
        {"__REALTIME_TIMESTAMP": str(stamp * 1_000_000), "MESSAGE": message, **fields}
    )


def ssh(stamp, message, unit=UNIT):
    return row(stamp, message, _COMM="ssh", _SYSTEMD_UNIT=unit)


def restart(stamp):
    return row(stamp, f"{UNIT}: Scheduled restart job, restart counter is at 799.", _PID="1")


class Runner:
    def __init__(self, journal="", counter="799\n", error="", returncode=0):
        self.journal = journal
        self.counter = counter
        self.error = error
        self.returncode = returncode
        self.calls = []

    def completed(self, args, *, timeout):
        self.calls.append(args)
        if args[0] == "systemctl":
            return SimpleNamespace(returncode=0, stdout=self.counter, stderr="")
        return SimpleNamespace(returncode=self.returncode, stdout=self.journal, stderr=self.error)


def inspect(runner):
    context = SimpleNamespace(runner=runner, policy={"command_timeout": 5})
    return inspect_tunnel_history(context, UNIT, datetime.fromtimestamp(NOW, timezone.utc))


class TunnelHistoryTests(unittest.TestCase):
    def test_restart_counts_are_events_not_cumulative_and_raw_data_never_returned(self):
        runner = Runner(
            "\n".join(
                [
                    ssh(
                        NOW - 100,
                        "ssh: connect to host private.example port 22: Connection timed out",
                    ),
                    restart(NOW - 97),
                    ssh(
                        NOW - 87,
                        "ssh: connect to host private.example port 22: Connection timed out",
                    ),
                    restart(NOW - 84),
                    ssh(NOW - 80, "channel 5: open failed: connect failed: Connection refused"),
                    row(NOW - 79, "Started tunnel", _PID="1"),
                    ssh(NOW - 77, "Permission denied", unit="other.service"),
                    row(
                        NOW - 70,
                        f"{UNIT}: Scheduled restart job, restart counter is at 900.",
                        _PID="3",
                    ),
                ]
            )
        )
        report = inspect(runner)
        self.assertEqual(report["status"], "available")
        self.assertEqual(report["n_restarts"], 799)
        window = report["windows"][0]
        self.assertEqual(window["restarts"], 2)
        self.assertEqual(window["errors"], 3)
        self.assertEqual(window["error_counts"], {"timeout": 2, "forward_failed": 1})
        self.assertEqual(window["episode_count"], 1)
        self.assertEqual(window["longest_episode_seconds"], 13)
        self.assertEqual(sum(b["restarts"] for b in window["buckets"]), 2)
        self.assertNotIn("private.example", json.dumps(report))
        self.assertEqual(runner.calls[0][:2], ["systemctl", "show"])
        self.assertIn("--unit=" + UNIT, runner.calls[1])
        self.assertIn("--output=json", runner.calls[1])

    def test_windows_and_episode_gap(self):
        entries = [
            (NOW - 8 * 86400, "timeout"),
            (NOW - 2 * 86400, "timeout"),
            (NOW - 200, "timeout"),
            (NOW - 110, "disconnected"),
            (NOW - 19, "auth"),
            (NOW, "restart"),
        ]
        day = summarize(entries, NOW, 24, partial=False)
        week = summarize(entries, NOW, 168, partial=False)
        month = summarize(entries, NOW, 720, partial=False)
        self.assertEqual((day["errors"], week["errors"], month["errors"]), (3, 4, 5))
        self.assertEqual(day["episode_count"], 2)
        self.assertEqual(day["longest_episode_seconds"], 90)
        self.assertEqual(day["buckets"][-1]["restarts"], 1)
        self.assertEqual([len(x["buckets"]) for x in (day, week, month)], [24, 7, 30])
        many = summarize(
            [(NOW - 100 * i, "timeout") for i in range(50, 0, -1)], NOW, 24, partial=False
        )
        self.assertEqual(many["episode_count"], 50)
        self.assertEqual(len(many["episodes"]), MAX_EPISODES)

    def test_limit_marks_only_windows_cut_by_retained_entries(self):
        data = "\n".join(
            ssh(NOW - offset, "Connection timed out")
            for offset in (3 * 86400, 2 * 86400, 60)
        )
        with patch("app.agent.tunnel_history.MAX_JOURNAL_ENTRIES", 2):
            report = inspect(Runner(data))
        self.assertEqual(report["status"], "partial")
        self.assertEqual([w["partial"] for w in report["windows"]], [False, True, True])
        self.assertEqual([w["errors"] for w in report["windows"]], [1, 2, 2])

    def test_unavailable_empty_and_malformed_are_distinct(self):
        unavailable = inspect(Runner(returncode=1))
        self.assertEqual(unavailable["status"], "unavailable")
        self.assertEqual(unavailable["windows"], [])
        self.assertEqual(
            inspect(Runner(error="No journal files were found."))["status"], "unavailable"
        )
        empty = inspect(Runner())
        self.assertEqual(empty["status"], "available")
        self.assertIsNone(empty["first_entry_at"])
        self.assertEqual(empty["windows"][0]["errors"], 0)
        partial = inspect(Runner("not json\n" + ssh(NOW - 1, "Broken pipe")))
        self.assertEqual(partial["status"], "partial")
        self.assertTrue(all(w["partial"] for w in partial["windows"]))
        self.assertEqual(partial["windows"][0]["errors"], 1)

    def test_structured_journal_filters_and_time_bounds(self):
        raw = "\n".join(
            [
                ssh(NOW - 1, "ssh: Connection refused"),
                ssh(NOW + 1, "ssh: Connection timed out"),
                ssh(NOW - 2, "REMOTE HOST IDENTIFICATION HAS CHANGED"),
                ssh(NOW - 3, "Permission denied (publickey)."),
                ssh(NOW - 4, "Could not resolve hostname"),
                ssh(NOW - 5, "bind: Address already in use"),
            ]
        )
        _, events, limited, invalid = parse_journal(raw, UNIT, NOW - 10, NOW)
        self.assertEqual(
            [x[1] for x in events], ["listener", "network", "auth", "host_key", "refused"]
        )
        self.assertFalse(limited or invalid)

    def test_history_roundtrips_and_old_reports_remain_readable(self):
        finding = {
            "name": "es-2",
            "host": "example.net",
            "ssh_port": 22,
            "local_port": 15544,
            "target_port": 8443,
            "active": True,
            "enabled": True,
        }
        self.assertIsNone(TunnelFinding.model_validate(finding).history)
        history = inspect(Runner(ssh(NOW - 5, "Connection timed out")))
        finding["history"] = history
        self.assertEqual(TunnelFinding.model_validate(finding).model_dump()["history"], history)

    def test_journal_timeout_does_not_fail_discovery(self):
        class TimeoutRunner(Runner):
            def completed(self, args, *, timeout):
                self.calls.append(timeout)
                if args[0] == "journalctl":
                    raise RuntimeError("timed out")
                return SimpleNamespace(returncode=0, stdout="799", stderr="")

        runner = TimeoutRunner()
        context = SimpleNamespace(runner=runner, policy={"command_timeout": 120})
        report = inspect_tunnel_history(context, UNIT, datetime.fromtimestamp(NOW, timezone.utc))
        self.assertEqual(report["status"], "unavailable")
        self.assertEqual(report["n_restarts"], 799)
        self.assertEqual(runner.calls, [10, 10])
