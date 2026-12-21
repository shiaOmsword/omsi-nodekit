import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.agent.host_maintenance import HostMaintenance, forwarding_port
from app.agent.tunnel_unit import render_tunnel_unit
from app.entities.installation import HostMaintenanceFinding
from app.entities.job_request import JobRequest


class HostMaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.base = root / "node"
        self.base.mkdir()
        self.units = root / "units"
        self.units.mkdir()
        self.policy = {
            "unit_directory": str(self.units),
            "remote_ssh_binary": "/usr/bin/ssh",
            "tunnel_restart_seconds": 5,
            "command_timeout": 10,
        }
        self.ssh = {"alive_interval": 15, "alive_count": 3, "connect_timeout": 5}
        self.tunnel = {
            "name": "old",
            "user": "omsi",
            "host": "example.net",
            "ssh_port": 22,
            "local_port": 15443,
            "target_port": 443,
            "identity_file": "/home/omsi/.ssh/id",
            "known_hosts_file": "/home/omsi/.ssh/known_hosts",
        }
        self.node = {"id": "test", "tunnels": []}
        self.unit = "omsi-test-old.service"
        self.path = self.units / self.unit
        self.unit_raw = render_tunnel_unit("test", self.tunnel, self.policy, self.ssh).encode()
        self.path.write_bytes(self.unit_raw)
        self.manifest = self.base / "manifest.json"
        self.manifest.write_text(json.dumps({"node": {**self.node, "tunnels": [self.tunnel]}}))
        self.config = {"outbounds": [{"tag": "direct", "protocol": "freedom"}]}
        self.runtime = root / "config.json"
        self.runtime.write_text(json.dumps(self.config))
        self.db = root / "x-ui.db"
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE settings (key TEXT, value TEXT)")
            db.execute(
                "INSERT INTO settings VALUES ('xrayTemplateConfig', ?)", (json.dumps(self.config),)
            )
        self.props = {
            "LoadState": "loaded",
            "ActiveState": "inactive",
            "SubState": "dead",
            "UnitFileState": "enabled",
            "FragmentPath": str(self.path),
            "DropInPaths": "",
            "NeedDaemonReload": "no",
            "MainPID": "0",
            "Result": "exit-code",
        }
        self.calls = []
        self.journal = ""
        self.context = SimpleNamespace(
            directory=lambda: self.base,
            project=lambda: "omsi-test",
            unit=lambda name: f"omsi-test-{name}.service",
            policy=self.policy,
            discovery={"metadata_bytes": 1024 * 1024},
            node=self.node,
            payload={"runtime": {"tunnel_ssh": self.ssh}},
            runner=SimpleNamespace(completed=self.completed),
            emit=lambda *args: None,
        )
        self.inspector = SimpleNamespace(
            selected={"installation": "managed", "active": True},
            report={"panels": [{}]},
            database=lambda: self.db,
        )
        patcher = patch(
            "app.agent.host_maintenance.runtime_paths", return_value=(self.runtime, None)
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.manager = HostMaintenance(self.context, self.inspector, temporary=root)

    def completed(self, args, *, timeout):
        self.calls.append(args)
        result = SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[:2] == ["systemctl", "show"]:
            result.stdout = "\n".join(f"{k}={v}" for k, v in self.props.items())
        elif args[:2] == ["systemctl", "disable"]:
            self.props.update(
                ActiveState="inactive", SubState="dead", MainPID="0", UnitFileState="disabled"
            )
        elif args[0] == "journalctl":
            result.stdout = self.journal
        return result

    def finding(self):
        return self.manager.finding(self.unit, {"old": self.tunnel}, self.manager.configurations())

    def test_removal_stops_restart_loop_and_keeps_panel_untouched(self):
        self.props.update(ActiveState="activating", SubState="auto-restart")
        before = self.db.read_bytes()
        record = self.base / "tunnel-old.json"
        record.write_text(json.dumps({"outbound": {"tag": "ssh-test-old"}}))
        finding = self.finding()
        self.assertEqual(finding["reason"], "running_removable")
        self.manager.remove_tunnel(self.unit, finding["fingerprint"], stop_running=True)
        self.assertFalse(self.path.exists())
        self.assertFalse(record.exists())
        self.assertEqual(json.loads(self.manifest.read_text())["node"]["tunnels"], [])
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(json.loads(self.runtime.read_text()), self.config)
        self.assertIn(["systemctl", "disable", "--now", self.unit], self.calls)
        self.assertIn(["systemctl", "daemon-reload"], self.calls)

    def test_reference_in_runtime_or_saved_config_blocks_removal(self):
        finding = self.finding()
        config = {"outbounds": [{"settings": {"vnext": [{"address": "127.0.0.1", "port": 15443}]}}]}
        self.runtime.write_text(json.dumps(config))
        self.assertEqual(self.finding()["reason"], "xray_reference")
        with self.assertRaises(ValueError):
            self.manager.remove_tunnel(self.unit, finding["fingerprint"])
        self.runtime.write_text(json.dumps(self.config))
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE settings SET value=?", (json.dumps(config),))
        self.assertEqual(self.finding()["reason"], "xray_reference")
        self.assertTrue(self.path.exists())
        self.assertNotIn(["systemctl", "disable", "--now", self.unit], self.calls)

    def test_drift_active_yaml_and_unreadable_xray_are_not_removable(self):
        self.node["tunnels"] = [self.tunnel]
        self.assertEqual(self.finding()["reason"], "configured")
        self.node["tunnels"] = []
        self.props.update(ActiveState="active", SubState="running", MainPID="42")
        self.assertEqual(self.finding()["reason"], "running_removable")
        self.props.update(ActiveState="failed", MainPID="0", DropInPaths="/etc/foreign.conf")
        self.assertEqual(self.finding()["reason"], "unit_drift")
        self.props["DropInPaths"] = ""
        self.assertEqual(
            self.manager.finding(self.unit, {"old": self.tunnel}, None)["reason"],
            "xray_unavailable",
        )
        self.path.write_bytes(self.unit_raw + b"\n# custom")
        self.assertEqual(self.finding()["reason"], "manual_removable")

    def test_manual_unit_without_manifest_can_be_removed_only_explicitly(self):
        self.manifest.unlink()
        self.path.write_text(
            "[Service]\nExecStart=/usr/bin/autossh -M 0 -NT -L15443:localhost:443 user@host\n"
        )
        self.props.update(ActiveState="inactive", SubState="dead")
        finding = self.manager.finding(self.unit, {}, self.manager.configurations())
        self.assertEqual(finding["reason"], "manual_removable")
        self.assertFalse(finding["owned"])
        with self.assertRaises(ValueError):
            self.manager.remove_tunnel(self.unit, finding["fingerprint"])
        self.manager.remove_tunnel(self.unit, finding["fingerprint"], manual=True)
        self.assertFalse(self.path.exists())
        self.assertFalse(self.manifest.exists())
        self.assertIn(["systemctl", "disable", "--now", self.unit], self.calls)

    def test_missing_unit_cleans_only_stale_metadata(self):
        self.path.unlink()
        self.props.update(
            LoadState="not-found",
            FragmentPath="",
            ActiveState="inactive",
            SubState="dead",
            UnitFileState="",
            Result="success",
        )
        record = self.base / "tunnel-old.json"
        record.write_text(json.dumps({"outbound": {"tag": "ssh-test-old"}}))
        finding = self.finding()
        self.assertEqual(finding["reason"], "stale_manifest")
        self.assertEqual(finding["local_port"], 15443)
        self.manager.remove_tunnel(self.unit, finding["fingerprint"], manual=True)
        self.assertFalse(self.path.exists())
        self.assertFalse(record.exists())
        self.assertEqual(json.loads(self.manifest.read_text())["node"]["tunnels"], [])
        self.assertNotIn(["systemctl", "disable", "--now", self.unit], self.calls)

    def test_manual_unit_remains_protected_if_active_or_referenced(self):
        self.path.write_text(
            "[Service]\nExecStart=/usr/bin/ssh -NT -L 15443:localhost:443 "
            "-L15444:localhost:80 user@host\n"
        )
        self.props.update(ActiveState="inactive", SubState="dead")
        finding = self.finding()
        self.assertEqual(finding["reason"], "manual_removable")
        self.props.update(ActiveState="active", MainPID="99")
        with self.assertRaises(ValueError):
            self.manager.remove_tunnel(self.unit, finding["fingerprint"], manual=True)
        self.assertEqual(self.finding()["reason"], "running_removable")
        self.props.update(ActiveState="active", MainPID="99")
        self.runtime.write_text(
            json.dumps({"outbounds": [{"address": "localhost", "port": 15444}]})
        )
        self.assertEqual(self.finding()["reason"], "xray_reference")
        with self.assertRaises(ValueError):
            self.manager.remove_tunnel(self.unit, finding["fingerprint"], stop_running=True)
        self.assertTrue(self.path.exists())
        self.assertNotIn(["systemctl", "disable", "--now", self.unit], self.calls)

    def test_running_manual_tunnel_can_be_stopped_and_removed(self):
        self.manifest.unlink()
        self.path.write_text(
            "[Service]\nExecStart=/usr/bin/ssh -NT -L 15443:localhost:443 user@host\n"
        )
        self.props.update(ActiveState="active", SubState="running", MainPID="42", Result="success")
        finding = self.manager.finding(self.unit, {}, self.manager.configurations())
        self.assertEqual(finding["reason"], "running_removable")
        self.assertFalse(finding["owned"])
        self.context.payload["options"] = {
            "host_maintenance": {
                "operation": "stop_remove_tunnel",
                "target": self.unit,
                "expected_fingerprint": finding["fingerprint"],
            }
        }
        self.manager.apply()
        self.assertFalse(self.path.exists())
        self.assertFalse(self.manifest.exists())
        self.assertIn(["systemctl", "disable", "--now", self.unit], self.calls)

    def test_confirmed_stop_tolerates_restart_transitions(self):
        self.props.update(ActiveState="active", SubState="running", MainPID="42", Result="success")
        expected = self.finding()["fingerprint"]
        self.props.update(
            ActiveState="activating", SubState="auto-restart", MainPID="0", Result="exit-code"
        )
        self.assertEqual(self.finding()["fingerprint"], expected)
        self.props.update(ActiveState="active", SubState="running", MainPID="43", NRestarts="1667")
        # A newly exposed NRestarts property is also volatile.
        self.assertEqual(self.finding()["fingerprint"], expected)
        self.props.update(ActiveState="failed", SubState="failed", MainPID="0")
        self.assertEqual(self.finding()["reason"], "removable")
        self.assertEqual(self.finding()["fingerprint"], expected)
        self.manager.remove_tunnel(self.unit, expected, stop_running=True)
        self.assertFalse(self.path.exists())

    def test_failed_stop_keeps_unit_and_manifest(self):
        self.props.update(ActiveState="active", SubState="running", MainPID="42")
        finding = self.finding()
        manifest_before = self.manifest.read_bytes()

        def failed_stop(args, *, timeout):
            if args[:2] == ["systemctl", "disable"]:
                self.calls.append(args)
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return self.completed(args, timeout=timeout)

        self.context.runner.completed = failed_stop
        with self.assertRaises(ValueError):
            self.manager.remove_tunnel(self.unit, finding["fingerprint"], stop_running=True)
        self.assertEqual(self.path.read_bytes(), self.unit_raw)
        self.assertEqual(self.manifest.read_bytes(), manifest_before)

    def test_unrecognized_unit_is_not_a_manual_tunnel(self):
        self.path.write_text("[Service]\nExecStart=/usr/sbin/sshd -D\n")
        self.props.update(ActiveState="inactive", SubState="dead")
        finding = self.finding()
        self.assertEqual(finding["reason"], "unowned")
        self.assertIsNone(finding["fingerprint"])

    def test_shared_pool_is_protected_until_fully_retired(self):
        pool = self.base / "pool-exit.json"
        pool.write_text(
            json.dumps(
                {
                    "pool_name": "exit",
                    "members": ["old", "other"],
                    "outbounds": [
                        {"tag": "ssh-test-pool-exit-old"},
                        {"tag": "ssh-test-pool-exit-other"},
                    ],
                    "balancer": {"tag": "ssh-test-balancer-exit"},
                }
            )
        )
        self.node["tunnels"] = [{**self.tunnel, "name": "other", "local_port": 15444}]
        self.assertEqual(self.finding()["reason"], "metadata_conflict")
        self.node["tunnels"] = []
        finding = self.finding()
        self.assertEqual(finding["reason"], "removable")
        self.manager.remove_tunnel(self.unit, finding["fingerprint"])
        self.assertFalse(pool.exists())

    def test_stale_fingerprint_rejects_without_mutation(self):
        stale = self.finding()["fingerprint"]
        self.props["UnitFileState"] = "disabled"
        with self.assertRaises(ValueError):
            self.manager.remove_tunnel(self.unit, stale, stop_running=True)
        self.assertTrue(self.path.exists())
        self.assertNotIn(["systemctl", "disable", "--now", self.unit], self.calls)

    def test_login_history_filters_messages_and_never_returns_key_data(self):
        def row(message, comm="sshd"):
            return json.dumps(
                {"__REALTIME_TIMESTAMP": "1790000000000000", "MESSAGE": message, "_COMM": comm}
            )

        self.journal = "\n".join(
            [
                row(
                    "Accepted publickey for omsi from 192.0.2.1 port 43123 ssh2: ED25519 SHA256:secret"
                ),
                row("Failed password for root from 192.0.2.2 port 443 ssh2"),
                row("Accepted password for fake from 192.0.2.3 port 1234", "other"),
                row("Accepted password for user from invalid port 1234"),
            ]
        )
        history = self.manager.login_history()
        self.assertEqual(history["status"], "partial")
        self.assertEqual(len(history["entries"]), 1)
        self.assertEqual(history["entries"][0]["address"], "192.0.2.1")
        self.assertNotIn("secret", json.dumps(history))

    def test_forward_recognition_and_request_validation(self):
        self.assertEqual(forwarding_port(self.unit_raw, "/usr/bin/ssh"), 15443)
        self.assertIsNone(forwarding_port(b"ExecStart=/usr/sbin/sshd -D", "/usr/bin/ssh"))
        self.assertIsNone(forwarding_port(b"ExecStart=/usr/bin/ssh -N -L", "/usr/bin/ssh"))
        JobRequest.model_validate(
            {
                "action": "host_maintenance",
                "revision": "a" * 64,
                "host_maintenance": {"operation": "vacuum_journal"},
            }
        )
        JobRequest.model_validate(
            {
                "action": "host_maintenance",
                "revision": "a" * 64,
                "host_maintenance": {
                    "operation": "stop_remove_tunnel",
                    "target": self.unit,
                    "expected_fingerprint": "b" * 64,
                },
            }
        )
        with self.assertRaises(ValueError):
            JobRequest.model_validate(
                {
                    "action": "host_maintenance",
                    "revision": "a" * 64,
                    "host_maintenance": {"operation": "remove_tunnel", "target": "ssh.service"},
                }
            )

    def test_report_and_history_backward_compatible(self):
        report = HostMaintenanceFinding.model_validate(
            {
                "services": [],
                "partial": False,
                "logins": {"status": "unavailable", "entries": []},
            }
        )
        self.assertIsNone(report.journal_usage)
