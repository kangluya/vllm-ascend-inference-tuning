import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from dashboard.collector_store import SQLiteCollectorStore
from dashboard.dashboard_server import CollectorDashboardRepository
from dashboard.ssh_pull_collector import SSHPullCollector, load_configuration


class SSHPullCollectorTests(unittest.TestCase):
    def _configuration(self, root: Path):
        identity = root / "cluster-a.key"
        known_hosts = root / "known_hosts"
        identity.write_text("test-key", encoding="utf-8")
        known_hosts.write_text("cluster-a test-host-key", encoding="utf-8")
        config = root / "ssh-pull-config.json"
        config.write_text(
            json.dumps(
                {
                    "poll_interval_seconds": 30,
                    "ssh_timeout_seconds": 15,
                    "max_parallel_targets": 2,
                    "targets": [
                        {
                            "target_id": "cluster-a-control",
                            "host": "10.10.1.20",
                            "port": 2222,
                            "username": "boom-reader",
                            "identity_file": str(identity),
                            "known_hosts_file": str(known_hosts),
                            "deployments": [
                                {
                                    "deployment_key": "deployment-1",
                                    "manifest_path": "/data/boom/deployment/deployment-1/monitor-manifest.json",
                                }
                            ],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        return load_configuration(config)

    @staticmethod
    def _snapshot():
        now = datetime.now(timezone.utc).isoformat()
        return {
            "schema_version": 1,
            "deployment_key": "deployment-1",
            "monitor_id": "cluster-a-control",
            "sequence": 7,
            "observed_at": now,
            "monitor": {
                "status": "running",
                "heartbeat_count": 7,
                "updated_at": now,
            },
            "manifest": {"probe_interval_seconds": 30},
            "services": [
                {
                    "service_id": "decode-0",
                    "config": {"service_id": "decode-0", "host": "node-a"},
                    "signals": [],
                    "inconclusive_probes": [],
                    "observation": {"process_present": True},
                    "probe_results": {},
                }
            ],
            "incidents": [],
        }

    def test_poll_uses_program_managed_ssh_options_and_ingests_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            configuration = self._configuration(root)
            commands = []

            def runner(command, timeout):
                commands.append((list(command), timeout))
                return subprocess.CompletedProcess(
                    command, 0, json.dumps(self._snapshot()), ""
                )

            store = SQLiteCollectorStore(root / "collector.db")
            try:
                collector = SSHPullCollector(configuration, store, runner=runner)
                self.assertEqual(collector.poll_once(), (1, 1))

                command, timeout = commands[0]
                self.assertEqual(command[0:3], ["ssh", "-F", os.devnull])
                self.assertIn("BatchMode=yes", command)
                self.assertIn("StrictHostKeyChecking=yes", command)
                self.assertIn("10.10.1.20", command[-2])
                self.assertIn("--export-dashboard", command[-1])
                self.assertEqual(timeout, 20)

                snapshots = store.snapshots()
                self.assertEqual(snapshots[0]["deployment_key"], "deployment-1")
                self.assertEqual(snapshots[0]["collection_transport"], "ssh_pull")
                collection = store.collection_target("deployment-1")
                self.assertEqual(collection["status"], "ok")
                self.assertEqual(collection["consecutive_failures"], 0)
            finally:
                store.close()

    def test_pull_records_confirmed_scheduled_offline_transition_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            configuration = self._configuration(root)
            first = self._snapshot()
            first["sequence"] = 7
            first["services"][0]["availability_status"] = "online"
            second = json.loads(json.dumps(first))
            second["sequence"] = 8
            second["observed_at"] = datetime.now(timezone.utc).isoformat()
            second["services"][0]["availability_status"] = "scheduled_offline"
            third = json.loads(json.dumps(second))
            third["sequence"] = 9
            third["services"][0]["availability_status"] = "starting"
            fourth = json.loads(json.dumps(third))
            fourth["sequence"] = 10
            fourth["services"][0]["availability_status"] = "online"
            responses = [
                json.dumps(first),
                json.dumps(second),
                json.dumps(third),
                json.dumps(fourth),
                json.dumps(fourth),
            ]

            def runner(command, _timeout):
                return subprocess.CompletedProcess(command, 0, responses.pop(0), "")

            store = SQLiteCollectorStore(root / "collector.db")
            try:
                collector = SSHPullCollector(configuration, store, runner=runner)
                self.assertEqual(collector.poll_once(), (1, 1))
                self.assertEqual(collector.poll_once(), (1, 1))
                self.assertEqual(collector.poll_once(), (1, 1))
                self.assertEqual(collector.poll_once(), (1, 1))
                self.assertEqual(collector.poll_once(), (1, 1))
                events = store.availability_events()
                self.assertEqual(
                    [event["event_type"] for event in events],
                    ["service_offline", "service_starting", "service_online"],
                )
                self.assertEqual(events[0]["status"], "scheduled_offline")
                self.assertEqual(events[1]["status"], "starting")
                self.assertEqual(events[2]["status"], "online")
                self.assertEqual(events[0]["service_id"], "decode-0")
            finally:
                store.close()

    def test_pull_does_not_treat_missing_availability_as_online(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            configuration = self._configuration(root)
            first = self._snapshot()
            first["services"][0]["availability_status"] = "starting"
            second = json.loads(json.dumps(first))
            second["sequence"] = 8
            second["services"][0].pop("availability_status", None)
            responses = [json.dumps(first), json.dumps(second)]

            def runner(command, _timeout):
                return subprocess.CompletedProcess(command, 0, responses.pop(0), "")

            store = SQLiteCollectorStore(root / "collector.db")
            try:
                collector = SSHPullCollector(configuration, store, runner=runner)
                self.assertEqual(collector.poll_once(), (1, 1))
                self.assertEqual(collector.poll_once(), (1, 1))
                self.assertEqual(store.availability_events(), [])
            finally:
                store.close()

    def test_pull_preserves_agent_waiting_status_from_remote_incident_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            configuration = self._configuration(root)
            snapshot = self._snapshot()
            snapshot["collection_transport"] = "ssh_pull"
            snapshot["incidents"] = [
                {
                    "incident_id": "incident-1",
                    "deployment_key": "deployment-1",
                    "service": "decode-0",
                    "node": "node-a",
                    "status": "waiting_for_user",
                    "agent_status": "waiting_for_user",
                    "updated_at": "2026-12-22T10:01:00+00:00",
                    "signals": ["process_missing"],
                }
            ]

            def runner(command, _timeout):
                return subprocess.CompletedProcess(
                    command, 0, json.dumps(snapshot), ""
                )

            store = SQLiteCollectorStore(root / "collector.db")
            try:
                collector = SSHPullCollector(configuration, store, runner=runner)
                self.assertEqual(collector.poll_once(), (1, 1))
                incident = store.incident("deployment-1", "incident-1")
                self.assertEqual(incident["status"], "waiting_for_user")
                self.assertEqual(incident["agent_status"], "waiting_for_user")
                self.assertIsNone(incident.get("monitor_status"))
            finally:
                store.close()

    def test_pull_records_agent_status_transitions_and_deduplicates_repeats(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            configuration = self._configuration(root)
            first = self._snapshot()
            first["incidents"] = [
                {
                    "incident_id": "incident-agent-timeline",
                    "deployment_key": "deployment-1",
                    "service": "router-0",
                    "node": "node-a",
                    "monitor_status": "detected",
                    "agent_status": "processing",
                    "updated_at": "2026-12-24T09:48:00+00:00",
                    "signals": ["readiness_failed"],
                }
            ]
            second = json.loads(json.dumps(first))
            second["sequence"] = 8
            second["incidents"][0].update(
                {
                    "agent_status": "waiting_for_user",
                    "updated_at": "2026-12-24T09:49:39+00:00",
                    "diagnosis": {
                        "summary": "Router 后端不可用",
                        "root_cause_category": "backend_unavailable",
                        "root_cause": "后端实例未通过 readiness",
                        "evidence": ["readiness probe: HTTP 503"],
                    },
                    "recovery_plan": {
                        "strategy": "inspect_backend_then_restart",
                        "requires_user_approval": True,
                        "steps": [{"title": "检查后端实例状态", "status": "pending"}],
                    },
                }
            )
            responses = [
                json.dumps(first),
                json.dumps(second),
                json.dumps(second),
            ]

            def runner(command, _timeout):
                return subprocess.CompletedProcess(command, 0, responses.pop(0), "")

            store = SQLiteCollectorStore(root / "collector.db")
            try:
                collector = SSHPullCollector(configuration, store, runner=runner)
                self.assertEqual(collector.poll_once(), (1, 1))
                self.assertEqual(collector.poll_once(), (1, 1))
                self.assertEqual(collector.poll_once(), (1, 1))

                incident = store.incident("deployment-1", "incident-agent-timeline")
                agent_events = [
                    event for event in incident["timeline"] if event["source"] == "pi_agent"
                ]
                self.assertEqual(
                    [event["event_type"] for event in agent_events],
                    ["agent_processing", "diagnosis_completed"],
                )
                diagnosis_event = agent_events[-1]
                self.assertEqual(diagnosis_event["status"], "waiting_for_user")
                self.assertEqual(diagnosis_event["service"], "router-0")
                self.assertEqual(diagnosis_event["node"], "node-a")
                self.assertEqual(diagnosis_event["signals"], ["readiness_failed"])
                self.assertEqual(
                    diagnosis_event["summary"],
                    "Agent 已完成 Router 服务异常诊断，等待用户确认恢复方案",
                )
            finally:
                store.close()

    def test_stale_ssh_detected_snapshot_does_not_regress_agent_waiting(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            configuration = self._configuration(root)
            snapshot = self._snapshot()
            snapshot["collection_transport"] = "ssh_pull"
            snapshot["incidents"] = [
                {
                    "incident_id": "incident-1",
                    "deployment_key": "deployment-1",
                    "service": "decode-0",
                    "node": "node-a",
                    "status": "detected",
                    "updated_at": "2026-12-22T10:00:00+00:00",
                    "signals": ["process_missing"],
                }
            ]

            def runner(command, _timeout):
                return subprocess.CompletedProcess(
                    command, 0, json.dumps(snapshot), ""
                )

            store = SQLiteCollectorStore(root / "collector.db")
            try:
                store.ingest_event(
                    {
                        "event_id": "agent-waiting-1",
                        "source": "pi_agent",
                        "deployment_key": "deployment-1",
                        "incident_id": "incident-1",
                        "event_type": "diagnosis_completed",
                        "status": "waiting_for_user",
                        "occurred_at": "2026-12-22T10:01:00+00:00",
                        "service": "decode-0",
                        "node": "node-a",
                        "signals": ["process_missing"],
                    }
                )
                collector = SSHPullCollector(configuration, store, runner=runner)
                self.assertEqual(collector.poll_once(), (1, 1))
                incident = store.incident("deployment-1", "incident-1")
                self.assertEqual(incident["status"], "waiting_for_user")
                self.assertEqual(incident["agent_status"], "waiting_for_user")
                self.assertEqual(incident["monitor_status"], "detected")
                self.assertEqual(len(incident["timeline"]), 2)
                self.assertEqual(
                    [event["source"] for event in incident["timeline"]],
                    ["monitor", "pi_agent"],
                )
            finally:
                store.close()

    def test_failed_poll_keeps_last_snapshot_and_marks_collection_unreachable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            configuration = self._configuration(root)
            results = [
                subprocess.CompletedProcess([], 0, json.dumps(self._snapshot()), ""),
                subprocess.CompletedProcess([], 255, "", "connection timed out"),
            ]

            def runner(_command, _timeout):
                return results.pop(0)

            store = SQLiteCollectorStore(root / "collector.db")
            try:
                collector = SSHPullCollector(configuration, store, runner=runner)
                self.assertEqual(collector.poll_once(), (1, 1))
                self.assertEqual(collector.poll_once(), (0, 1))

                self.assertEqual(len(store.snapshots()), 1)
                collection = store.collection_target("deployment-1")
                self.assertEqual(collection["status"], "unreachable")
                self.assertEqual(collection["consecutive_failures"], 1)
                deployment = CollectorDashboardRepository(store).dashboard()[
                    "deployments"
                ][0]
                self.assertEqual(deployment["status"], "attention")
                self.assertEqual(deployment["collection_status"], "unreachable")
                self.assertTrue(deployment["monitor_stale"])
            finally:
                store.close()

    def test_first_failed_poll_is_visible_as_unreachable_target(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            configuration = self._configuration(root)

            def runner(_command, _timeout):
                return subprocess.CompletedProcess([], 255, "", "connection refused")

            store = SQLiteCollectorStore(root / "collector.db")
            try:
                collector = SSHPullCollector(configuration, store, runner=runner)
                self.assertEqual(collector.poll_once(), (0, 1))

                dashboard = CollectorDashboardRepository(store).dashboard()
                self.assertEqual(dashboard["summary"]["deployment_count"], 1)
                self.assertEqual(
                    dashboard["summary"]["collection_unreachable_count"], 1
                )
                deployment = dashboard["deployments"][0]
                self.assertEqual(deployment["deployment_key"], "deployment-1")
                self.assertEqual(deployment["status"], "attention")
                self.assertEqual(deployment["collection_status"], "unreachable")
                self.assertEqual(deployment["collection_consecutive_failures"], 1)
                self.assertIn("connection refused", deployment["collection_last_error"])
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
