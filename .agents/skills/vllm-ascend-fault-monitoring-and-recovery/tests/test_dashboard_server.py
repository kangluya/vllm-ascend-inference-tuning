import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import urlopen

from dashboard.dashboard_server import DashboardRepository, make_handler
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
                    self.assertIn("故障监测面板", response.read().decode("utf-8"))
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
