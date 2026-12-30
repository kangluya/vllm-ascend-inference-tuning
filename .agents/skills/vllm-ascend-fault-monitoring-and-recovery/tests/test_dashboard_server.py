import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

from dashboard.collector_store import CollectorValidationError, SQLiteCollectorStore
from dashboard.dashboard_server import (
    CollectorDashboardRepository,
    DashboardRepository,
    make_handler,
)
from http.server import ThreadingHTTPServer


class DashboardRepositoryTests(unittest.TestCase):
    def _write_json(self, path: Path, value: object) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")

    def test_dashboard_aggregates_probe_results_and_unknown_incidents(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            deployment = root / "deployment-1"
            self._write_json(
                deployment / "monitor-manifest.json",
                {
                    "deployment_key": "deployment-1",
                    "deployment_dir": str(deployment),
                    "services": [
                        {
                            "service_id": "decode-0",
                            "role": "decode",
                            "host": "node-a",
                            "deployment_mode": "bare_metal",
                            "recovery_group": "decode-group",
                            "process_check_command": ["pgrep", "-af", "[v]llm"],
                        },
                        {
                            "service_id": "decode-1",
                            "role": "decode",
                            "host": "node-b",
                            "deployment_mode": "bare_metal",
                            "recovery_group": "decode-group",
                            "process_check_command": ["pgrep", "-af", "[v]llm"],
                        },
                    ],
                },
            )
            self._write_json(
                deployment / "monitor-state.json",
                {
                    "status": "running",
                    "monitor_started_at": "2026-12-17T00:00:00+00:00",
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "heartbeat_count": 4,
                    "probe_round": {
                        "status": "completed",
                        "completed_at": datetime.now(timezone.utc).isoformat(),
                        "service_results": [
                            {
                                "service_id": "decode-0",
                                "signals": [],
                                "inconclusive_probes": [],
                                "observation": {
                                    "process_present": True,
                                    "readiness_ok": True,
                                    "npu_healthy": True,
                                    "probe_results": {
                                        "process": {
                                            "outcome": "ok",
                                            "kind": "ok",
                                            "returncode": 0,
                                            "elapsed_ms": 21,
                                        }
                                    },
                                },
                            },
                            {
                                "service_id": "decode-1",
                                "signals": ["probe_execution_error"],
                                "inconclusive_probes": ["process"],
                                "observation": {
                                    "process_present": None,
                                    "readiness_ok": None,
                                    "npu_healthy": None,
                                    "probe_results": {
                                        "process": {
                                            "outcome": "unknown",
                                            "kind": "command_timeout",
                                            "returncode": 124,
                                            "elapsed_ms": 20000,
                                        }
                                    },
                                },
                            },
                        ],
                    },
                },
            )
            self._write_json(
                deployment / "events" / "incident-unknown.json",
                {
                    "incident_id": "incident-unknown",
                    "deployment_key": "deployment-1",
                    "service": "decode-1",
                    "signals": ["probe_execution_error"],
                    "status": "detected",
                    "detected_at": "2026-12-17T00:00:00+00:00",
                },
            )
            self._write_json(
                deployment / "events" / "incident-recovered-observed.json",
                {
                    "incident_id": "incident-recovered-observed",
                    "deployment_key": "deployment-1",
                    "service": "decode-0",
                    "signals": ["process_missing"],
                    "status": "recovered_observed",
                    "updated_at": "2026-12-17T00:01:00+00:00",
                },
            )

            data = DashboardRepository(root=root).dashboard()

            self.assertEqual(data["summary"]["deployment_count"], 1)
            self.assertEqual(data["summary"]["unknown_count"], 1)
            self.assertFalse(data["business_traffic_metrics"])
            self.assertFalse(data["gateway_metrics"])
            deployment_data = data["deployments"][0]
            self.assertEqual(
                deployment_data["monitor_started_at"],
                "2026-12-17T00:00:00+00:00",
            )
            self.assertEqual(len(deployment_data["active_incidents"]), 1)
            recovered = next(
                item
                for item in deployment_data["incidents"]
                if item["status"] == "recovered_observed"
            )
            self.assertEqual(recovered["panel_status"], "recovered_observed")
            services = {
                service["service_id"]: service
                for service in deployment_data["services"]
            }
            self.assertEqual(services["decode-0"]["status"], "healthy")
            self.assertEqual(services["decode-1"]["status"], "unknown")
            self.assertEqual(
                services["decode-1"]["probe_results"]["process"]["kind"],
                "command_timeout",
            )

    def test_stale_monitor_is_not_reported_as_healthy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            deployment = root / "deployment-1"
            self._write_json(
                deployment / "monitor-manifest.json",
                {
                    "deployment_key": "deployment-1",
                    "deployment_dir": str(deployment),
                    "probe_interval_seconds": 30,
                    "services": [{"service_id": "decode-0", "host": "node-a"}],
                },
            )
            self._write_json(
                deployment / "monitor-state.json",
                {
                    "status": "running",
                    "updated_at": "2020-01-01T00:00:00+00:00",
                    "probe_round": {"service_results": []},
                },
            )

            snapshot = DashboardRepository(root=root).dashboard()["deployments"][0]

            self.assertEqual(snapshot["status"], "attention")
            self.assertTrue(snapshot["monitor_stale"])
            self.assertEqual(snapshot["services"][0]["status"], "attention")

    def test_http_handler_serves_dashboard_and_api(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            deployment = root / "deployment-1"
            self._write_json(
                deployment / "monitor-manifest.json",
                {"deployment_key": "deployment-1", "services": []},
            )
            server = ThreadingHTTPServer(
                ("127.0.0.1", 0),
                make_handler(DashboardRepository(root=root)),
            )
            try:
                port = server.server_address[1]
                import threading

                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                with urlopen(f"http://127.0.0.1:{port}/api/dashboard") as response:
                    payload = json.loads(response.read().decode("utf-8"))
                    self.assertEqual(payload["summary"]["deployment_count"], 1)
                with urlopen(f"http://127.0.0.1:{port}/") as response:
                    self.assertIn("异常监测面板", response.read().decode("utf-8"))
                url = f"http://127.0.0.1:{port}/api/dashboard"
                with urlopen(url + "?window_days=14&deployment_key=missing") as response:
                    scoped = json.loads(response.read())
                    self.assertEqual(scoped["deployment_keys"], ["deployment-1"])
                    self.assertEqual(scoped["deployments"], [])
                    self.assertEqual(len(scoped["fault_metrics"]["daily_incidents"]), 14)
                with self.assertRaises(HTTPError) as invalid:
                    urlopen(url + "?window_days=999999")
                self.assertEqual(invalid.exception.code, 400)
            finally:
                server.shutdown()
                server.server_close()

    def test_collector_combines_monitor_snapshot_and_agent_diagnosis(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteCollectorStore(Path(directory) / "collector.db")
            try:
                completed_at = datetime.now(timezone.utc).isoformat()
                store.ingest_snapshot(
                    {
                        "schema_version": 1,
                        "deployment_key": "deployment-1",
                        "monitor_id": "control-host-a",
                        "sequence": 7,
                        "observed_at": datetime.now(timezone.utc).isoformat(),
                        "monitor": {
                            "status": "running",
                            "heartbeat_count": 7,
                            "updated_at": datetime.now(timezone.utc).isoformat(),
                        },
                        "manifest": {"probe_interval_seconds": 30},
                        "services": [
                            {
                                "service_id": "decode-0",
                                "config": {
                                    "service_id": "decode-0",
                                    "role": "decode",
                                    "host": "node-a",
                                },
                                "signals": ["process_missing"],
                                "inconclusive_probes": [],
                                "observation": {
                                    "process_present": False,
                                    "probe_results": {
                                        "process": {
                                            "outcome": "failed",
                                            "kind": "process_not_found",
                                        }
                                    },
                                },
                            }
                        ],
                        "incidents": [
                            {
                                "incident_id": "incident-1",
                                "status": "detected",
                                "service": "decode-0",
                                "signals": ["process_missing"],
                                "updated_at": "2026-12-20T10:00:00+00:00",
                            }
                        ],
                    }
                )
                store.ingest_event(
                    {
                        "schema_version": 1,
                        "event_id": "agent-event-1",
                        "source": "pi_agent",
                        "actor_id": "pi-session-1",
                        "deployment_key": "deployment-1",
                        "incident_id": "incident-1",
                        "event_type": "diagnosis_completed",
                        "status": "waiting_for_user",
                        "occurred_at": "2026-12-20T10:01:00+00:00",
                        "diagnosis": {
                            "summary": "服务进程退出",
                            "root_cause_category": "process_crashed",
                            "root_cause": "服务进程已退出",
                            "confidence": "high",
                            "evidence": ["process probe: process_not_found"],
                        },
                        "recovery_plan": {
                            "strategy": "restart_service",
                            "requires_user_approval": True,
                            "steps": [{"title": "重启服务", "status": "pending"}],
                        },
                    }
                )

                repository = CollectorDashboardRepository(store)
                dashboard = repository.dashboard()
                deployment = dashboard["deployments"][0]
                incident = deployment["incidents"][0]

                self.assertEqual(deployment["status"], "fault")
                self.assertEqual(deployment["agent_status"], "waiting_for_user")
                self.assertEqual(incident["diagnosis"]["confidence"], "high")
                self.assertEqual(
                    incident["recovery_plan"]["strategy"], "restart_service"
                )
                store.ingest_snapshot(
                    {
                        "schema_version": 1,
                        "deployment_key": "deployment-1",
                        "monitor_id": "control-host-a",
                        "sequence": 8,
                        "observed_at": completed_at,
                        "monitor": {
                            "status": "running",
                            "heartbeat_count": 8,
                            "last_probe_completed_at": completed_at,
                            "updated_at": completed_at,
                        },
                        "manifest": {"probe_interval_seconds": 30},
                        "services": [
                            {
                                "service_id": "decode-0",
                                "config": {"service_id": "decode-0"},
                                "signals": [],
                                "inconclusive_probes": [],
                                "observation": {
                                    "process_present": True,
                                    "probe_results": {
                                        "process": {"outcome": "ok", "kind": "ok"}
                                    },
                                },
                            }
                        ],
                        "incidents": [
                            {
                                "incident_id": "incident-1",
                                "status": "recovered_observed",
                                "service": "decode-0",
                                "signals": ["process_missing"],
                                "updated_at": completed_at,
                            }
                        ],
                    }
                )
                recovered = repository.dashboard()["deployments"][0]
                self.assertEqual(recovered["status"], "healthy")
                self.assertEqual(recovered["agent_status"], "waiting_for_user")
                detail = repository.incident("deployment-1", "incident-1")
                self.assertEqual(len(detail["timeline"]), 1)
            finally:
                store.close()

    def test_active_fault_overrides_stale_starting_availability(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteCollectorStore(Path(directory) / "collector.db")
            try:
                store.ingest_snapshot(
                    {
                        "schema_version": 1,
                        "deployment_key": "deployment-1",
                        "sequence": 1,
                        "observed_at": "2026-12-30T08:00:00+00:00",
                        "monitor": {"status": "running"},
                        "probe_round": {"status": "completed"},
                        "manifest": {"probe_interval_seconds": 30},
                        "services": [
                            {
                                "service_id": "prefill-0",
                                "availability_status": "starting",
                                "signals": [],
                                "inconclusive_probes": [],
                                "observation": {},
                            }
                        ],
                        "incidents": [
                            {
                                "incident_id": "incident-prefill-0",
                                "status": "detected",
                                "monitor_status": "detected",
                                "service": "prefill-0",
                                "signals": ["process_missing"],
                                "updated_at": "2026-12-30T08:00:00+00:00",
                            }
                        ],
                    }
                )

                deployment = CollectorDashboardRepository(store).dashboard()[
                    "deployments"
                ][0]
                self.assertEqual(deployment["services"][0]["status"], "fault")
                self.assertEqual(deployment["status"], "fault")
            finally:
                store.close()

    def test_collector_compares_event_times_across_timezones(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteCollectorStore(Path(directory) / "collector.db")
            try:
                store.ingest_event(
                    {
                        "event_id": "agent-waiting-beijing-time",
                        "source": "pi_agent",
                        "deployment_key": "deployment-1",
                        "incident_id": "incident-1",
                        "event_type": "diagnosis_completed",
                        "status": "waiting_for_user",
                        "occurred_at": "2026-12-24T20:00:00+08:00",
                    }
                )
                store.ingest_event(
                    {
                        "event_id": "monitor-recovered-utc",
                        "source": "monitor",
                        "deployment_key": "deployment-1",
                        "incident_id": "incident-1",
                        "event_type": "recovered_observed",
                        "status": "recovered_observed",
                        "occurred_at": "2026-12-24T12:05:00+00:00",
                    }
                )

                incident = store.incident("deployment-1", "incident-1")
                self.assertEqual(incident["status"], "recovered_observed")
                self.assertEqual(incident["monitor_status"], "recovered_observed")
                self.assertEqual(incident["agent_status"], "waiting_for_user")
                self.assertEqual(
                    incident["updated_at"], "2026-12-24T12:05:00+00:00"
                )
            finally:
                store.close()

    def test_collector_repairs_stale_materialized_incident_from_event_log(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteCollectorStore(Path(directory) / "collector.db")
            try:
                store.ingest_event(
                    {
                        "event_id": "agent-waiting-legacy",
                        "source": "pi_agent",
                        "deployment_key": "deployment-1",
                        "incident_id": "incident-1",
                        "event_type": "diagnosis_completed",
                        "status": "waiting_for_user",
                        "occurred_at": "2026-12-24T20:00:00+08:00",
                    }
                )
                recovery = {
                    "event_id": "monitor-recovered-legacy",
                    "source": "monitor",
                    "deployment_key": "deployment-1",
                    "incident_id": "incident-1",
                    "event_type": "recovered_observed",
                    "status": "recovered_observed",
                    "occurred_at": "2026-12-24T12:05:00+00:00",
                }
                store._connection.execute(
                    """
                    INSERT INTO incident_events (
                        event_key, deployment_key, incident_id, event_version,
                        source, event_type, status, occurred_at, received_at,
                        payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        recovery["event_id"],
                        recovery["deployment_key"],
                        recovery["incident_id"],
                        None,
                        recovery["source"],
                        recovery["event_type"],
                        recovery["status"],
                        recovery["occurred_at"],
                        "2026-12-24T12:05:01+00:00",
                        json.dumps(recovery),
                    ),
                )
                store._connection.commit()

                incident = store.incident("deployment-1", "incident-1")
                self.assertEqual(incident["status"], "recovered_observed")
                self.assertEqual(incident["monitor_status"], "recovered_observed")
            finally:
                store.close()

    def test_collector_uses_monitor_probe_time_and_carries_previous_service_signals(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteCollectorStore(Path(directory) / "collector.db")
            try:
                completed_at = "2026-12-20T10:00:00+00:00"
                store.ingest_snapshot(
                    {
                        "schema_version": 1,
                        "deployment_key": "deployment-1",
                        "monitor_id": "control-host-a",
                        "sequence": 3,
                        "observed_at": completed_at,
                        "monitor": {
                            "status": "running",
                            "heartbeat_count": 3,
                            "updated_at": completed_at,
                            "last_probe_completed_at": completed_at,
                        },
                        "probe_round": {"status": "running", "completed_at": None},
                        "manifest": {"probe_interval_seconds": 30},
                        "services": [
                            {
                                "service_id": "prefill-0",
                                "config": {
                                    "service_id": "prefill-0",
                                    "role": "prefill",
                                    "host": "npu-node-a",
                                },
                                "signals": [],
                                "previous_signals": ["process_missing"],
                                "inconclusive_probes": [],
                                "observation": {},
                                "probe_results": {},
                            }
                        ],
                        "incidents": [
                            {
                                "incident_id": "incident-1",
                                "status": "detected",
                                "service": "prefill-0",
                                "node": "npu-node-a",
                                "signals": ["readiness_failed"],
                                "updated_at": completed_at,
                            }
                        ],
                    }
                )

                deployment = CollectorDashboardRepository(store).dashboard()[
                    "deployments"
                ][0]
                service = deployment["services"][0]
                self.assertEqual(deployment["monitor_updated_at"], completed_at)
                self.assertEqual(service["probe_completed_at"], completed_at)
                self.assertEqual(service["signals"], ["process_missing"])
                self.assertTrue(service["signals_from_previous_round"])
                self.assertFalse(service["has_recorded_probe"])
                self.assertEqual(service["status"], "fault")
                self.assertGreater(deployment["heartbeat_age_seconds"], 0)
            finally:
                store.close()

    def test_incident_timeline_keeps_service_node_and_signals(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteCollectorStore(Path(directory) / "collector.db")
            try:
                store.ingest_event(
                    {
                        "event_id": "monitor-event-1",
                        "source": "monitor",
                        "actor_id": "control-host-a",
                        "deployment_key": "deployment-1",
                        "incident_id": "incident-1",
                        "event_type": "incident_observed",
                        "status": "detected",
                        "occurred_at": "2026-12-20T10:00:00+00:00",
                        "service": "prefill-0",
                        "node": "npu-node-a",
                        "signals": ["process_missing"],
                        "summary": "监控进程更新故障事件",
                    }
                )

                detail = store.incident("deployment-1", "incident-1")
                self.assertEqual(detail["timeline"][0]["service"], "prefill-0")
                self.assertEqual(detail["timeline"][0]["node"], "npu-node-a")
                self.assertEqual(
                    detail["timeline"][0]["signals"], ["process_missing"]
                )
            finally:
                store.close()

    def test_collector_coalesces_unchanged_monitor_observations(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteCollectorStore(Path(directory) / "collector.db")
            try:
                base = {
                    "schema_version": 1,
                    "source": "monitor",
                    "actor_id": "control-host-a",
                    "deployment_key": "deployment-1",
                    "incident_id": "incident-1",
                    "event_type": "incident_observed",
                    "service": "decode-0",
                    "recovery_group": "decode-group",
                    "affected_services": ["decode-0"],
                    "signals": ["process_missing"],
                    "summary": "监控进程更新故障事件",
                }
                first = store.ingest_event(
                    {
                        **base,
                        "event_id": "monitor-event-1",
                        "occurred_at": "2026-12-21T10:00:00+00:00",
                    }
                )
                repeated = store.ingest_event(
                    {
                        **base,
                        "event_id": "monitor-event-2",
                        "occurred_at": "2026-12-21T10:01:00+00:00",
                    }
                )

                detail = store.incident("deployment-1", "incident-1")
                self.assertEqual(first["status"], "stored")
                self.assertEqual(repeated["status"], "coalesced")
                self.assertEqual(len(detail["timeline"]), 1)
            finally:
                store.close()

    def test_first_monitor_event_is_stored_after_snapshot_materializes_incident(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteCollectorStore(Path(directory) / "collector.db")
            try:
                store.ingest_snapshot(
                    {
                        "schema_version": 1,
                        "deployment_key": "deployment-1",
                        "sequence": 1,
                        "observed_at": "2026-12-21T10:00:00+00:00",
                        "services": [],
                        "incidents": [
                            {
                                "incident_id": "incident-1",
                                "service": "decode-0",
                                "node": "node-a",
                                "monitor_status": "detected",
                                "status": "detected",
                                "signals": ["process_missing"],
                                "updated_at": "2026-12-21T10:00:00+00:00",
                            }
                        ],
                    }
                )
                result = store.ingest_event(
                    {
                        "event_id": "monitor-event-first-after-snapshot",
                        "source": "monitor",
                        "deployment_key": "deployment-1",
                        "incident_id": "incident-1",
                        "event_type": "incident_observed",
                        "status": "detected",
                        "occurred_at": "2026-12-21T10:00:00+00:00",
                        "service": "decode-0",
                        "node": "node-a",
                        "signals": ["process_missing"],
                    }
                )

                self.assertEqual(result["status"], "stored")
                detail = store.incident("deployment-1", "incident-1")
                self.assertEqual(len(detail["timeline"]), 1)
                self.assertEqual(detail["timeline"][0]["event_type"], "incident_observed")
            finally:
                store.close()

    def test_fault_metrics_count_incidents_and_recovery_duration(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteCollectorStore(Path(directory) / "collector.db")
            try:
                now = datetime.now(timezone.utc).replace(microsecond=0)
                active_detected_at = (now - timedelta(minutes=8)).isoformat()
                recovered_detected_at = (now - timedelta(minutes=5)).isoformat()
                recovered_at = (now - timedelta(minutes=1)).isoformat()

                store.ingest_event(
                    {
                        "event_id": "monitor-detect-active",
                        "source": "monitor",
                        "deployment_key": "deployment-1",
                        "incident_id": "incident-active",
                        "event_type": "incident_detected",
                        "status": "detected",
                        "occurred_at": active_detected_at,
                        "service": "decode-0",
                        "signals": ["process_missing"],
                    }
                )
                store.ingest_event(
                    {
                        "event_id": "monitor-observe-active",
                        "source": "monitor",
                        "deployment_key": "deployment-1",
                        "incident_id": "incident-active",
                        "event_type": "incident_observed",
                        "status": "detected",
                        "occurred_at": (now - timedelta(minutes=7)).isoformat(),
                        "service": "decode-0",
                        "signals": ["process_missing"],
                    }
                )
                store.ingest_event(
                    {
                        "event_id": "monitor-detect-recovered",
                        "source": "monitor",
                        "deployment_key": "deployment-1",
                        "incident_id": "incident-recovered",
                        "event_type": "incident_detected",
                        "status": "detected",
                        "occurred_at": recovered_detected_at,
                        "service": "decode-1",
                        "signals": ["readiness_failed"],
                    }
                )
                store.ingest_event(
                    {
                        "event_id": "monitor-recovered",
                        "source": "monitor",
                        "deployment_key": "deployment-1",
                        "incident_id": "incident-recovered",
                        "event_type": "recovered_observed",
                        "status": "recovered_observed",
                        "occurred_at": recovered_at,
                        "service": "decode-1",
                        "signals": ["readiness_failed"],
                    }
                )

                monitor_only_metrics = CollectorDashboardRepository(store).dashboard()[
                    "fault_metrics"
                ]
                self.assertEqual(monitor_only_metrics["recovered_count"], 1)
                self.assertEqual(monitor_only_metrics["automatic_recovery_count"], 0)

                store.ingest_event(
                    {
                        "event_id": "agent-recovered",
                        "source": "pi_agent",
                        "deployment_key": "deployment-1",
                        "incident_id": "incident-recovered",
                        "event_type": "recovered",
                        "status": "recovered",
                        "occurred_at": recovered_at,
                        "service": "decode-1",
                        "signals": ["readiness_failed"],
                        "recovery_plan": {
                            "strategy": "restart_service",
                            "requires_user_approval": False,
                            "steps": [{"title": "重启服务", "status": "completed"}],
                        },
                    }
                )

                metrics = CollectorDashboardRepository(store).dashboard()[
                    "fault_metrics"
                ]

                self.assertEqual(
                    sum(item["count"] for item in metrics["daily_incidents"]), 2
                )
                daily_with_incidents = next(
                    item
                    for item in metrics["daily_incidents"]
                    if item["count"]
                )
                self.assertEqual(
                    {
                        item["service"] for item in daily_with_incidents["incidents"]
                    },
                    {"decode-0", "decode-1"},
                )
                self.assertEqual(metrics["total_detected_count"], 2)
                self.assertEqual(metrics["recovered_count"], 1)
                self.assertEqual(metrics["automatic_recovery_count"], 1)
                self.assertEqual(metrics["unrecovered_count"], 1)
                self.assertEqual(metrics["recovery_sample_count"], 1)
                self.assertEqual(
                    next(
                        item["count"]
                        for item in metrics["recovery_duration_buckets"]
                        if item["label"] == "< 10 分钟"
                    ),
                    1,
                )
                active = store.incident("deployment-1", "incident-active")
                recovered = store.incident("deployment-1", "incident-recovered")
                self.assertEqual(active["detected_at"], active_detected_at)
                self.assertEqual(recovered["recovered_at"], recovered_at)
            finally:
                store.close()

    def test_fault_metrics_merge_multi_node_incidents_into_one_episode(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteCollectorStore(Path(directory) / "collector.db")
            try:
                now = datetime.now(timezone.utc).replace(microsecond=0)
                detected = (now - timedelta(minutes=4)).isoformat()
                for index, node in enumerate(("node-a", "node-b", "node-c"), start=1):
                    store.ingest_event(
                        {
                            "event_id": f"multi-node-detected-{index}",
                            "source": "monitor",
                            "deployment_key": "deployment-1",
                            "incident_id": f"incident-node-{index}",
                            "event_type": "incident_detected",
                            "status": "detected",
                            "occurred_at": detected,
                            "service": f"decode-{index}",
                            "node": node,
                            "recovery_group": "decode-group",
                            "signals": ["process_missing"],
                        }
                    )

                metrics = CollectorDashboardRepository(store).dashboard()[
                    "fault_metrics"
                ]

                self.assertEqual(metrics["total_detected_count"], 1)
                daily_with_incidents = next(
                    item for item in metrics["daily_incidents"] if item["count"]
                )
                self.assertEqual(daily_with_incidents["count"], 1)
                self.assertEqual(daily_with_incidents["incidents"][0]["incident_count"], 3)
                self.assertEqual(
                    set(daily_with_incidents["incidents"][0]["nodes"]),
                    {"node-a", "node-b", "node-c"},
                )
            finally:
                store.close()

    def test_filtered_incidents_keep_independent_timelines_and_buckets(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteCollectorStore(Path(directory) / "collector.db")
            try:
                now = datetime.now(timezone.utc).replace(microsecond=0)
                for model in ("ds", "qwen"):
                    store.ingest_snapshot({
                        "deployment_key": model, "sequence": 1, "observed_at": now.isoformat(),
                        "services": [{"service_id": name} for name in ("router", "decode")],
                    })
                    for component in ("router", "decode"):
                        start = now - timedelta(days=9) if component == "decode" else now - timedelta(minutes=10)
                        stages = [(0, "detected"), (42, "processing"), (90, "processing")]
                        if component == "decode":
                            stages.append((180, "recovered"))
                        for delta, status in stages:
                            store.ingest_event({
                                "event_id": f"{model}-{component}-{delta}",
                                "deployment_key": model, "incident_id": component,
                                "service": component, "status": status,
                                "source": "monitor" if status == "detected" else "pi_agent",
                                "event_type": "incident_detected" if not delta else status,
                                "occurred_at": (start + timedelta(seconds=delta)).isoformat(),
                            })
                repo = CollectorDashboardRepository(store)
                self.assertEqual(repo.dashboard()["fault_metrics"]["total_detected_count"], 2)
                scoped = repo.dashboard(window_days=14, deployment_key="ds")
                self.assertEqual(scoped["deployment_keys"], ["ds", "qwen"])
                self.assertEqual(scoped["summary"]["deployment_count"], 1)
                self.assertEqual(scoped["summary"]["active_incident_count"], 1)
                self.assertEqual({i["deployment_key"] for i in scoped["incidents"]}, {"ds"})
                self.assertEqual(scoped["incidents"][0]["phase_times"]["processing"],
                                 (now - timedelta(minutes=10) + timedelta(seconds=42)).isoformat())
                metrics = scoped["fault_metrics"]
                items = [i for day in metrics["daily_incidents"] for i in day["incidents"]]
                self.assertEqual(len(items), 2)
                self.assertEqual(items[0]["duration_bucket"], 0)
                self.assertNotIn("duration_bucket", items[1])
            finally:
                store.close()

    def test_older_monitor_snapshot_only_fills_missing_incident_facts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteCollectorStore(Path(directory) / "collector.db")
            try:
                store.ingest_event(
                    {
                        "event_id": "relay-event-1",
                        "source": "monitor",
                        "deployment_key": "deployment-1",
                        "incident_id": "incident-1",
                        "event_type": "incident_detected",
                        "status": "detected",
                        "occurred_at": "2026-12-22T10:00:05+00:00",
                        "service": "decode-0",
                        "signals": ["process_missing"],
                    }
                )
                store.ingest_snapshot(
                    {
                        "deployment_key": "deployment-1",
                        "sequence": 1,
                        "observed_at": "2026-12-22T10:00:00+00:00",
                        "services": [],
                        "incidents": [
                            {
                                "incident_id": "incident-1",
                                "status": "detected",
                                "updated_at": "2026-12-22T10:00:00+00:00",
                                "service": "decode-0",
                                "recovery_group": "decode-group",
                                "affected_services": ["decode-0"],
                                "signals": ["process_missing"],
                            }
                        ],
                    }
                )

                incident = store.incident("deployment-1", "incident-1")
                self.assertEqual(incident["recovery_group"], "decode-group")
                self.assertEqual(incident["affected_services"], ["decode-0"])
                self.assertEqual(incident["updated_at"], "2026-12-22T10:00:05+00:00")
            finally:
                store.close()

    def test_monitor_detected_cannot_regress_agent_waiting_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteCollectorStore(Path(directory) / "collector.db")
            try:
                store.ingest_event(
                    {
                        "event_id": "relay-event-1",
                        "source": "monitor",
                        "deployment_key": "deployment-1",
                        "incident_id": "incident-1",
                        "event_type": "incident_detected",
                        "status": "detected",
                        "occurred_at": "2026-12-22T10:00:00+00:00",
                        "service": "decode-0",
                        "node": "node-a",
                        "signals": ["process_missing"],
                    }
                )
                store.ingest_event(
                    {
                        "event_id": "agent-waiting-1",
                        "source": "pi_agent",
                        "deployment_key": "deployment-1",
                        "incident_id": "incident-1",
                        "event_type": "diagnosis_completed",
                        "status": "waiting_for_user",
                        "occurred_at": "2026-12-22T10:01:00+00:00",
                    }
                )
                result = store.ingest_event(
                    {
                        "event_id": "ssh-detected-1",
                        "source": "monitor",
                        "transport": "ssh_pull",
                        "deployment_key": "deployment-1",
                        "incident_id": "incident-1",
                        "event_type": "incident_observed",
                        "status": "detected",
                        "occurred_at": "2026-12-22T10:02:00+00:00",
                        "service": "decode-0",
                        "node": "node-a",
                        "signals": ["process_missing"],
                    }
                )

                incident = store.incident("deployment-1", "incident-1")
                self.assertEqual(result["status"], "stored")
                self.assertEqual(incident["status"], "waiting_for_user")
                self.assertEqual(incident["agent_status"], "waiting_for_user")
                self.assertEqual(incident["monitor_status"], "detected")
                self.assertEqual(len(incident["timeline"]), 3)
            finally:
                store.close()

    def test_collector_rejects_legacy_agent_dashboard_fields(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteCollectorStore(Path(directory) / "collector.db")
            try:
                with self.assertRaises(CollectorValidationError):
                    store.ingest_event(
                        {
                            "schema_version": 1,
                            "event_id": "agent-event-legacy",
                            "source": "pi_agent",
                            "actor_id": "pi-session-1",
                            "deployment_key": "deployment-1",
                            "incident_id": "incident-1",
                            "event_type": "diagnosis_completed",
                            "status": "waiting_for_user",
                            "occurred_at": "2026-12-21T10:01:00+00:00",
                            "diagnosis": {
                                "conclusion": "服务进程退出",
                                "evidence_refs": ["evidence-1", "evidence-2"],
                            },
                            "recovery_plan": {
                                "steps": ["重启服务", "观察 readiness"],
                            },
                        }
                    )
            finally:
                store.close()

if __name__ == "__main__":
    unittest.main()
