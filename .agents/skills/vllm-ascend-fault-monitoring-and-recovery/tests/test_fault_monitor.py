import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from scripts.vllm_fault_monitor import (
    CommandResult,
    Monitor,
    RemoteExecutor,
    atomic_write_json,
    append_incident_evidence,
    build_incident,
    update_incident,
    npu_health_ok,
    read_json,
    run_incident_update,
    validate_manifest,
    _find_open_incident,
    _service_probe,
    _signals,
    main as monitor_main,
)


class FaultProbeTests(unittest.TestCase):
    def service(self, **checks):
        return {
            "service_id": "decode-0",
            "host": "node-a",
            "container": "decode-0",
            "process_check_command": ["docker", "exec", "decode-0", "pgrep", "-af", "vllm"],
            **checks,
        }

    def test_direct_curl_checks_preserve_distinct_failure_types(self) -> None:
        command = ["curl", "-fsS", "-w", "http=%{http_code}", "http://localhost/health"]
        cases = [
            (CommandResult(22, "http=503", ""), "http_5xx", 503),
            (CommandResult(22, "http=401", "unauthorized"), "http_4xx", 401),
            (CommandResult(22, "", "HTTP error"), "http_error", None),
            (CommandResult(7, "http=000", "connection refused"), "http_connect_failed", None),
            (CommandResult(28, "http=200", "operation timed out"), "http_timeout", 200),
            (CommandResult(18, "http=200", "transfer closed early"), "http_partial_response", 200),
        ]
        for result, kind, http_status in cases:
            with self.subTest(kind=kind):
                executor = Mock(spec=RemoteExecutor)
                executor.run.side_effect = [
                    CommandResult(0, "running\tfalse\t0", ""),
                    CommandResult(0, "123 vllm", ""),
                    result,
                ]
                observation, _ = _service_probe(executor, self.service(readiness_command=command))
                details = observation["probe_results"]["readiness"]
                self.assertEqual(details["kind"], kind)
                self.assertEqual(details.get("http_status"), http_status)
                self.assertEqual(_signals(observation), ["readiness_failed"])

    def test_probe_errors_do_not_report_process_npu_or_business_failure(self) -> None:
        executor = Mock(spec=RemoteExecutor)
        executor.run.side_effect = [
            CommandResult(0, "running\tfalse\t0", ""),
            CommandResult(124, "", "command timed out", timed_out=True),
            CommandResult(255, "", "connection closed"),
            CommandResult(127, "", "curl: command not found"),
        ]
        service = self.service(
            npu_command=["npu-smi", "info"],
            business_probe_command=["curl", "-f", "-w", "http=%{http_code}", "http://localhost/"],
        )
        with self.assertLogs("vllm_fault_monitor", level="WARNING"):
            observation, _ = _service_probe(executor, service)
        self.assertIsNone(observation["process_present"])
        self.assertIsNone(observation["npu_healthy"])
        self.assertIsNone(observation["business_ok"])
        self.assertEqual(observation["probe_results"]["process"]["kind"], "command_timeout")
        self.assertEqual(observation["probe_results"]["npu"]["kind"], "ssh_failed")
        self.assertEqual(observation["probe_results"]["business_probe"]["kind"], "command_execution_failed")
        self.assertNotIn("elapsed_ms", observation["probe_results"]["process"])
        self.assertEqual(_signals(observation), ["probe_execution_error"])

    def test_business_probe_checks_json_error_and_preserves_curl_result(self) -> None:
        cases = [
            ('{"error":{"message":"generation failed"}}', True, 200, "business_response_error"),
            ('{"error":"generation failed"}', False, None, "business_response_error"),
            ('{"choices":[],"error":null}', True, 200, "ok"),
            ("data: [DONE]\n\n", False, None, "ok"),
            ("", True, 200, "ok"),
        ]
        for body, write_out, status, kind in cases:
            with self.subTest(body=body, write_out=write_out):
                command = ["curl", "-fsS"]
                if write_out:
                    command.extend(["--write-out", "\\nhttp=%{http_code}\\n"])
                command.append("http://localhost/v1/chat/completions")
                stdout = f"{body}\nhttp=200\n" if write_out else body
                executor = Mock(spec=RemoteExecutor)
                executor.run.side_effect = [
                    CommandResult(0, "running\tfalse\t0", ""),
                    CommandResult(0, "123 vllm", ""),
                    CommandResult(0, stdout, "curl progress"),
                ]
                observation, evidence = _service_probe(
                    executor, self.service(business_probe_command=command)
                )
                detail = observation["probe_results"]["business_probe"]
                self.assertEqual(detail["kind"], kind)
                self.assertEqual(detail.get("http_status"), status)
                self.assertEqual(detail["returncode"], 0)
                expected = ["business_failed"] if kind == "business_response_error" else []
                self.assertEqual(_signals(observation), expected)
                if expected:
                    self.assertIn("generation failed", evidence[-1])

    def test_probe_error_incident_does_not_block_service_fault_in_same_group(self) -> None:
        service = self.service(
            recovery_group="decode-group",
            readiness_command=["bash", "-c", "echo '"],
            business_probe_command=["curl", "--invalid-option", "http://localhost/"],
        )
        probe_errors = [
            CommandResult(2, "", "bash: -c: line 1: unexpected EOF while looking for matching `''"),
            CommandResult(2, "", "curl: option --invalid-option: is unknown"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "monitor-manifest.json"
            atomic_write_json(path, {"deployment_key": "deployment-1", "services": [service]})
            monitor = Monitor(path)
            monitor.executor = Mock(spec=RemoteExecutor)
            monitor.executor.run.side_effect = [
                CommandResult(0, "running\tfalse\t0", ""),
                CommandResult(0, "123 vllm", ""),
                *probe_errors,
                CommandResult(0, "exited\tfalse\t1", ""),
                *probe_errors,
            ]
            monitor.probe(service, None)
            probe_path = monitor.report_queue.get_nowait()
            probe_event = read_json(probe_path, {})
            self.assertEqual(probe_event["signals"], ["probe_execution_error"])
            details = probe_event["observation"]["probe_results"]
            self.assertEqual(details["readiness"]["kind"], "shell_syntax_error")
            self.assertEqual(details["business_probe"]["kind"], "curl_execution_failed")
            probe_event["status"] = "processing"
            atomic_write_json(probe_path, probe_event)
            self.assertIsNone(monitor._processing_dependency_incident({"depends_on": ["decode-group"]}))

            monitor.probe(service, None)
            service_path = monitor.report_queue.get_nowait()
            self.assertNotEqual(service_path, probe_path)
            self.assertEqual(read_json(service_path, {})["signals"], ["container_exited"])
            self.assertEqual(read_json(probe_path, {})["signals"], ["probe_execution_error"])
            self.assertTrue(monitor.report_queue.empty())

    def test_unknown_probe_is_reported_after_three_periodic_checks(self) -> None:
        failures = [
            ("command_timeout", CommandResult(124, "", "command timed out", timed_out=True)),
            ("ssh_failed", CommandResult(255, "", "connection closed")),
            ("process_check_failed", CommandResult(1, "", "OCI runtime exec failed")),
        ]
        for kind, failure in failures:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "monitor-manifest.json"
                atomic_write_json(path, {"services": [self.service()]})
                monitor = Monitor(path)
                monitor.executor = Mock(spec=RemoteExecutor)
                monitor.executor.run.side_effect = [
                    CommandResult(0, "running\tfalse\t0", ""), failure
                ] * 4
                monitor.probe_all()
                monitor.probe_all()
                self.assertTrue(monitor.report_queue.empty())

                monitor.probe_all()
                event_path = monitor.report_queue.get_nowait()
                incident = read_json(event_path, {})
                self.assertEqual(incident["signals"], ["probe_execution_error"])
                self.assertEqual(incident["confirmation_count"], 3)
                detail = incident["observation"]["probe_results"]["process"]
                self.assertEqual((detail["outcome"], detail["kind"]), ("unknown", kind))
                self.assertIn(failure.stderr, " ".join(incident["evidence"][0]["items"]))
                self.assertIn(
                    "process: inconclusive for at least 3 consecutive periodic checks",
                    incident["evidence"][0]["items"],
                )

                monitor.probe_all()
                self.assertTrue(monitor.report_queue.empty())
                self.assertEqual(read_json(event_path, {})["confirmation_count"], 4)

    def test_unknown_streaks_reset_on_conclusive_results_and_skipped_probes(self) -> None:
        unknown = {"outcome": "unknown", "kind": "command_timeout"}
        ok = {"outcome": "ok", "kind": "ok"}
        failed_process = {"probe_results": {"process": unknown}}
        failed_readiness = {"probe_results": {"readiness": unknown}}
        recovered_process = {"probe_results": {"process": ok}}
        rounds = [
            failed_process,
            failed_readiness,
            failed_process,
            failed_process,
            recovered_process,
            failed_process,
            failed_process,
            recovered_process,
            failed_process,
            failed_process,
            failed_process,
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "monitor-manifest.json"
            atomic_write_json(path, {"services": [self.service()]})
            monitor = Monitor(path)
            with patch(
                "scripts.vllm_fault_monitor._service_probe",
                side_effect=[(observation, []) for observation in rounds],
            ):
                for _ in range(8):
                    monitor.probe_all()
                    self.assertTrue(monitor.report_queue.empty())
                for _ in range(2):
                    monitor.probe_all()
                    self.assertTrue(monitor.report_queue.empty())
                monitor.probe_all()
                incident = read_json(monitor.report_queue.get_nowait(), {})
            self.assertEqual(incident["signals"], ["probe_execution_error"])
            self.assertEqual(incident["confirmation_count"], 3)

    def test_business_probe_unknown_streak_survives_skipped_rounds(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "monitor-manifest.json"
            service = self.service(
                business_probe_command=["curl", "-fsS", "http://localhost/health"]
            )
            atomic_write_json(path, {"services": [service]})
            monitor = Monitor(path)
            timeout = {
                "business_probe": {
                    "outcome": "unknown",
                    "kind": "http_timeout",
                }
            }

            self.assertEqual(
                monitor._confirm_unknown_probes(
                    service, timeout, periodic=True
                ),
                {},
            )
            self.assertEqual(
                monitor._confirm_unknown_probes(
                    service, timeout, periodic=True
                ),
                {},
            )
            self.assertEqual(
                monitor._confirm_unknown_probes(
                    service, {}, periodic=True, preserve_missing={"business_probe"}
                ),
                {},
            )
            reported = monitor._confirm_unknown_probes(
                service, timeout, periodic=True
            )
            self.assertEqual(reported["business_probe"][0], 3)

    def test_inspect_ssh_failure_only_reports_the_host_fault(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "monitor-manifest.json"
            atomic_write_json(path, {"services": [self.service()]})
            monitor = Monitor(path)
            monitor.executor = Mock(spec=RemoteExecutor)
            monitor.executor.run.return_value = CommandResult(255, "", "connection closed")
            monitor.probe_all()
            event_path = monitor.report_queue.get_nowait()
            self.assertEqual(read_json(event_path, {})["signals"], ["ssh_unreachable"])
            monitor.probe_all()
            monitor.probe_all()
            self.assertTrue(monitor.report_queue.empty())
            self.assertEqual(list(monitor.events_dir.glob("incident-*.json")), [event_path])

    def test_inspect_timeout_is_not_a_docker_runtime_error(self) -> None:
        executor = Mock(spec=RemoteExecutor)
        executor.run.return_value = CommandResult(124, "", "command timed out", timed_out=True)
        with self.assertLogs("vllm_fault_monitor", level="WARNING"):
            observation, _ = _service_probe(executor, self.service())
        executor.run.assert_called_once()
        self.assertEqual(observation["container_status"], "unknown")
        self.assertEqual(_signals(observation), [])

    def test_restarting_container_is_reported_without_checking_process_absence(self) -> None:
        executor = Mock(spec=RemoteExecutor)
        executor.run.return_value = CommandResult(0, "restarting\tfalse\t1", "")
        observation, _ = _service_probe(executor, self.service())
        executor.run.assert_called_once()
        self.assertIsNone(observation["process_present"])
        self.assertEqual(_signals(observation), ["container_not_running"])

    def test_process_absence_requires_a_valid_process_check(self) -> None:
        for stderr, expected in [("", ["process_missing"]), ("OCI runtime exec failed", [])]:
            with self.subTest(stderr=stderr):
                executor = Mock(spec=RemoteExecutor)
                executor.run.side_effect = [
                    CommandResult(0, "running\tfalse\t0", ""),
                    CommandResult(1, "", stderr),
                ]
                observation, _ = _service_probe(executor, self.service())
                self.assertEqual(_signals(observation), expected)

    def test_bare_metal_probe_runs_host_commands_without_docker(self) -> None:
        service = {
            "service_id": "decode-0",
            "deployment_mode": "bare_metal",
            "host": "node-a",
            "process_check_command": ["pgrep", "-af", "[v]llm"],
            "readiness_command": ["curl", "--fail", "http://127.0.0.1:8000/health"],
            "npu_command": ["npu-smi", "info"],
            "log_check_command": ["sh", "-c", "! journalctl -u vllm-decode.service"],
        }
        executor = Mock(spec=RemoteExecutor)
        executor.run.side_effect = [
            CommandResult(0, "123 vllm", ""),
            CommandResult(0, "", ""),
            CommandResult(0, "Health : OK", ""),
            CommandResult(0, "", ""),
        ]

        observation, _ = _service_probe(executor, service)

        self.assertEqual(observation["deployment_mode"], "bare_metal")
        self.assertEqual(observation["container_status"], "not_applicable")
        self.assertTrue(observation["process_present"])
        self.assertTrue(observation["readiness_ok"])
        self.assertTrue(observation["npu_healthy"])
        self.assertFalse(observation["log_error"])
        self.assertNotIn("docker_inspect", observation["probe_results"])
        self.assertEqual(
            [call.args[1] for call in executor.run.call_args_list],
            [
                ["pgrep", "-af", "[v]llm"],
                ["curl", "--fail", "http://127.0.0.1:8000/health"],
                ["npu-smi", "info"],
                ["sh", "-c", "! journalctl -u vllm-decode.service"],
            ],
        )
        self.assertEqual(_signals(observation), [])

    def test_bare_metal_process_absence_is_a_process_fault(self) -> None:
        service = {
            "service_id": "decode-0",
            "deployment_mode": "bare_metal",
            "host": "node-a",
            "process_check_command": ["pgrep", "-af", "[v]llm"],
        }
        executor = Mock(spec=RemoteExecutor)
        executor.run.return_value = CommandResult(1, "", "")

        observation, _ = _service_probe(executor, service)

        self.assertEqual(
            observation["probe_results"]["process"]["kind"], "process_not_found"
        )
        self.assertFalse(observation["process_present"])
        self.assertEqual(_signals(observation), ["process_missing"])

    def test_bare_metal_ssh_failure_is_not_process_absence(self) -> None:
        service = {
            "service_id": "decode-0",
            "deployment_mode": "bare_metal",
            "host": "node-a",
            "process_check_command": ["pgrep", "-af", "[v]llm"],
        }
        executor = Mock(spec=RemoteExecutor)
        executor.run.return_value = CommandResult(255, "", "connection closed")

        observation, _ = _service_probe(executor, service)

        self.assertEqual(observation["probe_results"]["process"]["kind"], "ssh_failed")
        self.assertIsNone(observation["process_present"])
        self.assertEqual(_signals(observation), [])

    def test_oom_incident_only_publishes_confirmed_signals(self) -> None:
        service = self.service(readiness_command=["curl", "-f", "http://localhost/health"])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "monitor-manifest.json"
            atomic_write_json(path, {"deployment_key": "deployment-1", "services": [service]})
            monitor = Monitor(path)
            executor = Mock(spec=RemoteExecutor)
            executor.run.side_effect = [
                CommandResult(0, "exited\ttrue\t137", ""),
                CommandResult(7, "", "connection refused"),
            ] * 3
            monitor.executor = executor
            monitor.probe(service, None)
            event_path = monitor.report_queue.get_nowait()
            first = read_json(event_path, {})
            self.assertEqual(first["signals"], ["container_exited", "oom_killed"])
            self.assertFalse(first["observation"]["readiness_ok"])
            self.assertIsNone(first["observation"]["process_present"])
            monitor.probe(service, None)
            self.assertNotIn("readiness_failed", read_json(event_path, {})["signals"])
            monitor.probe(service, None)
            final = read_json(event_path, {})
            self.assertEqual(final["signals"], ["container_exited", "oom_killed", "readiness_failed"])
            self.assertEqual(final["confirmation_count"], 3)
            self.assertTrue(monitor.report_queue.empty())


class FaultMonitorTests(unittest.TestCase):
    def test_dashboard_export_prints_snapshot_without_starting_monitor(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest_path = root / "monitor-manifest.json"
            atomic_write_json(
                manifest_path,
                {
                    "deployment_key": "deployment-1",
                    "deployment_dir": str(root),
                    "services": [],
                },
            )
            atomic_write_json(
                root / "monitor-state.json",
                {
                    "status": "running",
                    "heartbeat_count": 3,
                    "updated_at": "2026-12-22T10:00:00+00:00",
                },
            )
            output = io.StringIO()
            with patch(
                "sys.argv",
                [
                    "vllm_fault_monitor.py",
                    "--manifest",
                    str(manifest_path),
                    "--export-dashboard",
                ],
            ), redirect_stdout(output):
                self.assertEqual(monitor_main(), 0)

            snapshot = json.loads(output.getvalue())
            self.assertEqual(snapshot["deployment_key"], "deployment-1")
            self.assertEqual(snapshot["monitor"]["heartbeat_count"], 3)

    def test_probe_round_writes_start_and_completion_heartbeat(self) -> None:
        service = {
            "service_id": "decode-0",
            "container": "decode-0",
            "process_check_command": ["docker", "exec", "decode-0", "true"],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "monitor-manifest.json"
            atomic_write_json(path, {"services": [service]})
            monitor = Monitor(path)
            monitor.current_status = "running"
            monitor.write_state = Mock()
            monitor.probe = Mock(
                return_value={
                    "service_id": "decode-0",
                    "signals": [],
                    "inconclusive_probes": [],
                }
            )
            monitor.probe_all()

            self.assertEqual(monitor.write_state.call_count, 2)
            started = monitor.write_state.call_args_list[0].kwargs
            completed = monitor.write_state.call_args_list[1].kwargs
            self.assertEqual(started["probe_round"]["status"], "running")
            self.assertEqual(completed["heartbeat_count"], 1)
            self.assertEqual(completed["probe_round"]["status"], "completed")

    def test_healthy_base_probes_auto_recover_and_release_group(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = {
                "service_id": "decode-0",
                "host": "node-a",
                "container": "decode-0",
                "recovery_group": "decode-group",
                "process_check_command": ["docker", "exec", "decode-0", "pgrep", "-af", "vllm"],
            }
            manifest_path = root / "monitor-manifest.json"
            atomic_write_json(
                manifest_path,
                {
                    "deployment_key": "deployment-1",
                    "deployment_dir": str(root),
                    "services": [service],
                },
            )
            monitor = Monitor(manifest_path)
            incident = build_incident(
                {"deployment_key": "deployment-1"},
                service,
                {"container_status": "exited", "process_present": False},
                ["process missing"],
                signals=["process_missing"],
            )
            incident["status"] = "waiting_for_user"
            event_path = root / "events" / "incident-old.json"
            atomic_write_json(event_path, incident)

            healthy_result = {
                "service_id": "decode-0",
                "signals": [],
                "inconclusive_probes": [],
                "observation": {
                    "service_id": "decode-0",
                    "host": "node-a",
                    "deployment_mode": "container",
                    "container": "decode-0",
                    "ssh_reachable": True,
                    "container_status": "running",
                    "process_present": True,
                    "readiness_ok": None,
                    "npu_healthy": None,
                    "log_error": None,
                    "business_ok": None,
                    "probe_results": {
                        "docker_inspect": {"outcome": "ok", "kind": "ok"},
                        "process": {"outcome": "ok", "kind": "ok"},
                    },
                },
            }
            self.assertFalse(
                monitor._base_probes_healthy(
                    service,
                    {**healthy_result, "signals": ["business_failed"]},
                )
            )
            self.assertTrue(
                monitor._base_probes_healthy(
                    service,
                    {**healthy_result, "inconclusive_probes": ["business_probe"]},
                )
            )
            with patch.object(monitor, "probe", return_value=healthy_result):
                monitor.probe_all()
                monitor.probe_all()
                monitor.probe_all()

            updated = read_json(event_path, {})
            self.assertEqual(updated["status"], "recovered_observed")
            self.assertEqual(updated["monitor_status"], "recovered_observed")
            self.assertEqual(updated["auto_recovery"]["healthy_rounds"], 3)
            self.assertEqual(updated["evidence"][-1]["kind"], "monitor_auto_recovery")
            self.assertIsNone(_find_open_incident(root / "events", "decode-group"))

            monitor._record_incident(
                service,
                {"container_status": "exited", "process_present": False},
                ["process missing"],
                None,
                ["process_missing"],
                1,
                None,
            )
            incident_paths = sorted((root / "events").glob("incident-*.json"))
            self.assertEqual(len(incident_paths), 2)
            self.assertEqual(monitor.report_queue.qsize(), 1)

    def test_auto_recovery_does_not_overwrite_processing_incident(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = {
                "service_id": "decode-0",
                "host": "node-a",
                "container": "decode-0",
                "recovery_group": "decode-group",
                "process_check_command": ["docker", "exec", "decode-0", "pgrep", "-af", "vllm"],
            }
            manifest_path = root / "monitor-manifest.json"
            atomic_write_json(
                manifest_path,
                {
                    "deployment_key": "deployment-1",
                    "deployment_dir": str(root),
                    "services": [service],
                },
            )
            monitor = Monitor(manifest_path)
            incident = build_incident(
                {"deployment_key": "deployment-1"},
                service,
                {"container_status": "exited", "process_present": False},
                ["process missing"],
                signals=["process_missing"],
            )
            incident["status"] = "processing"
            event_path = root / "events" / "incident-processing.json"
            atomic_write_json(event_path, incident)
            healthy_result = {
                "service_id": "decode-0",
                "signals": [],
                "inconclusive_probes": [],
                "observation": {
                    "service_id": "decode-0",
                    "host": "node-a",
                    "deployment_mode": "container",
                    "container": "decode-0",
                    "ssh_reachable": True,
                    "container_status": "running",
                    "process_present": True,
                    "readiness_ok": None,
                    "npu_healthy": None,
                    "log_error": None,
                    "business_ok": None,
                    "probe_results": {
                        "docker_inspect": {"outcome": "ok", "kind": "ok"},
                        "process": {"outcome": "ok", "kind": "ok"},
                    },
                },
            }
            with patch.object(monitor, "probe", return_value=healthy_result):
                monitor.probe_all()
                monitor.probe_all()
                monitor.probe_all()

            self.assertEqual(read_json(event_path, {})["status"], "processing")

    def test_business_failure_needs_one_fresh_success_before_auto_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = {
                "service_id": "decode-0",
                "host": "node-a",
                "container": "decode-0",
                "recovery_group": "decode-group",
                "process_check_command": ["docker", "exec", "decode-0", "pgrep", "-af", "vllm"],
                "business_probe_command": ["curl", "-fsS", "http://localhost/health"],
            }
            manifest_path = root / "monitor-manifest.json"
            atomic_write_json(
                manifest_path,
                {
                    "deployment_key": "deployment-1",
                    "deployment_dir": str(root),
                    "services": [service],
                },
            )
            monitor = Monitor(manifest_path)
            incident = build_incident(
                {"deployment_key": "deployment-1"},
                service,
                {"container_status": "running", "process_present": True, "business_ok": False},
                ["business response error"],
                signals=["business_failed"],
            )
            incident["status"] = "waiting_for_user"
            event_path = root / "events" / "incident-business.json"
            atomic_write_json(event_path, incident)

            healthy_result = {
                "service_id": "decode-0",
                "signals": [],
                "inconclusive_probes": [],
                "observation": {
                    "service_id": "decode-0",
                    "host": "node-a",
                    "deployment_mode": "container",
                    "container": "decode-0",
                    "ssh_reachable": True,
                    "container_status": "running",
                    "process_present": True,
                    "readiness_ok": None,
                    "npu_healthy": None,
                    "log_error": None,
                    "business_ok": None,
                    "probe_results": {
                        "docker_inspect": {"outcome": "ok", "kind": "ok"},
                        "process": {"outcome": "ok", "kind": "ok"},
                    },
                },
            }
            with patch.object(monitor, "probe", return_value=healthy_result):
                monitor.probe_all()
                monitor.probe_all()
                monitor.probe_all()
            self.assertEqual(read_json(event_path, {})["status"], "waiting_for_user")

            business_success_result = {
                **healthy_result,
                "observation": {
                    **healthy_result["observation"],
                    "business_ok": True,
                    "probe_results": {
                        **healthy_result["observation"]["probe_results"],
                        "business_probe": {"outcome": "ok", "kind": "ok"},
                    },
                },
            }
            with patch.object(
                monitor,
                "probe",
                side_effect=[business_success_result, healthy_result, healthy_result],
            ):
                monitor.probe_all()
                self.assertEqual(read_json(event_path, {})["status"], "waiting_for_user")
                monitor.probe_all()
                monitor.probe_all()
            self.assertEqual(read_json(event_path, {})["status"], "recovered_observed")

    def test_business_timeout_needs_fresh_success_before_auto_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = {
                "service_id": "router-0",
                "host": "node-a",
                "container": "router-0",
                "recovery_group": "router-group",
                "process_check_command": ["docker", "exec", "router-0", "pgrep", "-af", "vllm"],
                "business_probe_command": ["curl", "-fsS", "http://localhost/health"],
            }
            manifest_path = root / "monitor-manifest.json"
            atomic_write_json(
                manifest_path,
                {
                    "deployment_key": "deployment-1",
                    "deployment_dir": str(root),
                    "services": [service],
                },
            )
            monitor = Monitor(manifest_path)
            timeout_observation = {
                "service_id": "router-0",
                "host": "node-a",
                "deployment_mode": "container",
                "container": "router-0",
                "ssh_reachable": True,
                "container_status": "running",
                "process_present": True,
                "business_ok": None,
                "probe_results": {
                    "docker_inspect": {"outcome": "ok", "kind": "ok"},
                    "process": {"outcome": "ok", "kind": "ok"},
                    "business_probe": {"outcome": "unknown", "kind": "http_timeout"},
                },
            }
            incident = build_incident(
                {"deployment_key": "deployment-1"},
                service,
                timeout_observation,
                ["business_probe: http_timeout"],
                signals=["probe_execution_error"],
            )
            incident["status"] = "waiting_for_user"
            event_path = root / "events" / "incident-business-timeout.json"
            atomic_write_json(event_path, incident)

            healthy_result = {
                "service_id": "router-0",
                "signals": [],
                "inconclusive_probes": [],
                "observation": {
                    **timeout_observation,
                    "probe_results": {
                        "docker_inspect": {"outcome": "ok", "kind": "ok"},
                        "process": {"outcome": "ok", "kind": "ok"},
                    },
                },
            }
            for sequence in range(1, 4):
                monitor._observe_auto_recovery([service], [healthy_result], sequence)
            self.assertEqual(read_json(event_path, {})["status"], "waiting_for_user")

            business_success_result = {
                **healthy_result,
                "observation": {
                    **healthy_result["observation"],
                    "business_ok": True,
                    "probe_results": {
                        **healthy_result["observation"]["probe_results"],
                        "business_probe": {"outcome": "ok", "kind": "ok"},
                    },
                },
            }
            monitor._observe_auto_recovery([service], [business_success_result], 4)
            monitor._observe_auto_recovery([service], [healthy_result], 5)
            monitor._observe_auto_recovery([service], [healthy_result], 6)
            self.assertEqual(
                read_json(event_path, {})["status"], "recovered_observed"
            )

    def test_npu_health_parser(self) -> None:
        self.assertTrue(npu_health_ok("Health : OK\n", 0))
        self.assertTrue(npu_health_ok("npu-smi info\n", 0))
        self.assertFalse(npu_health_ok("Health : Fault\n", 0))
        self.assertFalse(npu_health_ok("", 1))

    def test_incident_contains_detection_only(self) -> None:
        manifest = {"deployment_key": "deployment-1"}
        service = {
            "service_id": "decode-0",
            "host": "node-a",
            "container": "decode-0",
            "recovery_group": "decode-group",
        }
        observation = {
            "service_id": "decode-0",
            "host": "node-a",
            "container_status": "exited",
            "process_present": False,
            "readiness_ok": False,
        }
        incident = build_incident(
            manifest,
            service,
            observation,
            ["docker_inspect: exited"],
            signals=["container_exited"],
        )
        self.assertEqual(incident["status"], "detected")
        self.assertIn("container_exited", incident["signals"])
        self.assertIsNone(incident["diagnosis"])
        self.assertIsNone(incident["recovery"])
        self.assertEqual(incident["recovery_group"], "decode-group")

    def test_signals_include_soft_observations(self) -> None:
        signals = _signals(
            {
                "readiness_ok": False,
                "log_error": True,
                "business_ok": False,
            }
        )
        self.assertEqual(
            signals,
            ["readiness_failed", "service_log_error", "business_failed"],
        )

    def test_manifest_deployment_mode_selects_process_check_scope(self) -> None:
        validate_manifest(
            {
                "services": [
                    {
                        "service_id": "decode-0",
                        "container": "decode-0",
                        "process_check_command": [
                            "docker",
                            "exec",
                            "decode-0",
                            "pgrep",
                            "-af",
                            "vllm",
                        ],
                    }
                ]
            }
        )
        validate_manifest(
            {
                "services": [
                    {
                        "service_id": "decode-0",
                        "deployment_mode": "bare_metal",
                        "host": "node-a",
                        "process_check_command": ["pgrep", "-af", "[v]llm"],
                    }
                ]
            }
        )
        with self.assertRaises(ValueError):
            validate_manifest(
                {
                    "services": [
                        {
                            "service_id": "decode-0",
                            "container": "decode-0",
                            "process_check_command": ["pgrep", "-af", "vllm"],
                        }
                    ]
                }
            )

        with self.assertRaises(ValueError):
            validate_manifest(
                {
                    "services": [
                        {
                            "service_id": "decode-0",
                            "deployment_mode": "bare_metal",
                            "process_check_command": [
                                "docker",
                                "exec",
                                "decode-0",
                                "pgrep",
                                "-af",
                                "vllm",
                            ],
                        }
                    ]
                }
            )

    def test_availability_schedule_has_startup_observation_window(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest_path = root / "monitor-manifest.json"
            service = {
                "service_id": "decode-0",
                "host": "node-a",
                "container": "decode-0",
                "process_check_command": ["docker", "exec", "decode-0", "true"],
                "availability_schedule": {
                    "timezone": "UTC",
                    "windows": [{"start": "08:00", "end": "22:00"}],
                    "startup_grace_period_seconds": 3600,
                },
            }
            atomic_write_json(
                manifest_path,
                {"deployment_key": "deployment-1", "services": [service]},
            )
            monitor = Monitor(manifest_path)

            starting = monitor._availability_for_service(
                service, datetime(2026, 12, 24, 8, 30, tzinfo=timezone.utc)
            )
            self.assertEqual(starting["status"], "starting")
            self.assertTrue(starting["suppress_incidents"])

            expired = monitor._availability_for_service(
                service, datetime(2026, 12, 24, 9, 1, tzinfo=timezone.utc)
            )
            self.assertEqual(expired["status"], "fault")
            self.assertFalse(expired["suppress_incidents"])

            offline = monitor._availability_for_service(
                service, datetime(2026, 12, 24, 23, 0, tzinfo=timezone.utc)
            )
            self.assertEqual(offline["status"], "scheduled_offline_pending")
            self.assertTrue(offline["suppress_incidents"])
            self.assertTrue(offline["scheduled_offline_pending"])
            self.assertFalse(offline["planned_offline_confirmation"])

            monitor.service_availability["decode-0"].update(
                {"availability_status": "online", "online": True}
            )
            planned_offline = monitor._availability_for_service(
                service, datetime(2026, 12, 24, 23, 0, tzinfo=timezone.utc)
            )
            self.assertTrue(planned_offline["planned_offline_confirmation"])

            self.assertFalse(
                monitor._scheduled_offline_probe_unhealthy(
                    {
                        "signals": [],
                        "observation": {
                            "probe_results": {
                                "process": {"outcome": "ok", "kind": "process_found"},
                            }
                        },
                    }
                )
            )
            self.assertTrue(
                monitor._scheduled_offline_probe_unhealthy(
                    {
                        "signals": ["process_missing"],
                        "observation": {
                            "probe_results": {
                                "process": {"outcome": "failed", "kind": "process_not_found"},
                            }
                        },
                    }
                )
            )

    def test_online_scheduled_service_does_not_fall_back_to_starting(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest_path = root / "monitor-manifest.json"
            service = {
                "service_id": "decode-0",
                "host": "node-a",
                "container": "decode-0",
                "process_check_command": ["docker", "exec", "decode-0", "true"],
                "availability_schedule": {
                    "timezone": "UTC",
                    "windows": [{"start": "08:00", "end": "22:00"}],
                    "startup_grace_period_seconds": 3600,
                },
            }
            atomic_write_json(
                manifest_path,
                {"deployment_key": "deployment-1", "services": [service]},
            )
            monitor = Monitor(manifest_path)
            monitor.service_availability["decode-0"] = {
                "window_key": "2026-12-24:0480-1320:UTC",
                "online": True,
            }

            state = monitor._availability_for_service(
                service, datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)
            )
            self.assertEqual(state["status"], "online")
            self.assertTrue(state["online"])

            monitor.current_status = "running"
            monitor.write_state = Mock(
                side_effect=lambda _status, **extra: monitor.state.update(extra)
            )
            monitor._availability_for_service = Mock(
                return_value={
                    "status": "online",
                    "suppress_incidents": False,
                    "online": True,
                    "schedule": {"grace_seconds": 3600},
                }
            )
            monitor.probe = Mock(
                return_value={
                    "service_id": "decode-0",
                    "signals": ["process_missing"],
                    "inconclusive_probes": [],
                    "observation": {"probe_results": {}},
                }
            )
            monitor.probe_all()
            result = monitor.state["probe_round"]["service_results"][0]
            self.assertEqual(result["availability_status"], "fault")

    def test_dashboard_export_uses_last_completed_round_when_current_round_runs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest_path = root / "monitor-manifest.json"
            service = {
                "service_id": "decode-0",
                "host": "node-a",
                "container": "decode-0",
                "process_check_command": ["docker", "exec", "decode-0", "true"],
            }
            atomic_write_json(
                manifest_path,
                {"deployment_key": "deployment-1", "services": [service]},
            )
            monitor = Monitor(manifest_path)
            monitor.state = {
                "status": "running",
                "updated_at": "2026-12-24T08:01:00+00:00",
                "last_probe_completed_at": "2026-12-24T08:00:00+00:00",
                "last_completed_probe_round": {
                    "sequence": 1,
                    "status": "completed",
                    "completed_at": "2026-12-24T08:00:00+00:00",
                    "service_results": [
                        {
                            "service_id": "decode-0",
                            "availability_status": "starting",
                            "signals": ["process_missing"],
                            "inconclusive_probes": [],
                            "observation": {},
                        }
                    ],
                },
                "probe_round": {
                    "sequence": 2,
                    "status": "running",
                    "service_results": [],
                },
            }

            snapshot = monitor.dashboard_snapshot()
            self.assertEqual(snapshot["probe_round"]["status"], "completed")
            self.assertEqual(snapshot["services"][0]["availability_status"], "starting")
            self.assertEqual(snapshot["observed_at"], "2026-12-24T08:00:00+00:00")

    def test_multiple_monitors_use_isolated_deployment_roots(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            monitors = []
            for deployment_key, container in (
                ("dsv4-prod", "dsv4-0"),
                ("qwen-prod", "qwen-0"),
            ):
                deployment_dir = base / deployment_key
                deployment_dir.mkdir()
                manifest_path = deployment_dir / "monitor-manifest.json"
                atomic_write_json(
                    manifest_path,
                    {
                        "deployment_key": deployment_key,
                        "deployment_dir": str(deployment_dir),
                        "services": [
                            {
                                "service_id": container,
                                "host": "node-a",
                                "container": container,
                                "process_check_command": [
                                    "docker",
                                    "exec",
                                    container,
                                    "pgrep",
                                    "-af",
                                    "[v]llm",
                                ],
                            }
                        ],
                    },
                )
                monitors.append(Monitor(manifest_path))

            self.assertNotEqual(monitors[0].root, monitors[1].root)
            self.assertNotEqual(monitors[0].state_path, monitors[1].state_path)
            self.assertNotEqual(monitors[0].events_dir, monitors[1].events_dir)
            self.assertEqual(monitors[0].state_path.parent.name, "dsv4-prod")
            self.assertEqual(monitors[1].state_path.parent.name, "qwen-prod")

    def test_open_group_incident_collects_new_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "incident.json"
            first = build_incident(
                {"deployment_key": "deployment-1"},
                {
                    "service_id": "decode-0",
                    "container": "decode-0",
                    "recovery_group": "decode-group",
                },
                {"process_present": False},
                ["process missing"],
                signals=["process_missing"],
            )
            atomic_write_json(path, first)
            append_incident_evidence(
                path,
                {
                    "service_id": "decode-1",
                    "container": "decode-1",
                    "recovery_group": "decode-group",
                },
                {"container_status": "exited"},
                ["container exited"],
                ["container_exited"],
            )
            updated = read_json(path, {})
            self.assertEqual(updated["affected_services"], ["decode-0", "decode-1"])
            self.assertIn("container_exited", updated["signals"])
            self.assertEqual(len(updated["evidence"]), 2)
            self.assertEqual(updated["evidence"][1]["service"], "decode-1")
            self.assertEqual(updated["evidence"][1]["repeat_count"], 1)

    def _write_group_incident(
        self, directory: str, name: str, status: str, updated_at: str | None = None
    ) -> Path:
        incident = build_incident(
            {"deployment_key": "deployment-1"},
            {
                "service_id": "decode-0",
                "container": "decode-0",
                "recovery_group": "decode-group",
            },
            {"process_present": False},
            ["process missing"],
            signals=["process_missing"],
        )
        incident["status"] = status
        if updated_at is not None:
            incident["updated_at"] = updated_at
        path = Path(directory) / name
        atomic_write_json(path, incident)
        return path

    def test_unresolved_states_are_append_targets(self) -> None:
        for status in ("detected", "processing", "failed", "waiting_for_user"):
            with tempfile.TemporaryDirectory() as directory:
                path = self._write_group_incident(directory, "incident-a.json", status)
                self.assertEqual(
                    _find_open_incident(Path(directory), "decode-group"), path
                )

    def test_resolved_states_release_recovery_group(self) -> None:
        for status in ("recovered", "recovered_degraded", "recovered_observed"):
            with tempfile.TemporaryDirectory() as directory:
                self._write_group_incident(directory, "incident-a.json", status)
                self.assertIsNone(_find_open_incident(Path(directory), "decode-group"))

    def test_persistent_fault_merges_repeated_findings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_group_incident(
                directory, "incident-a.json", "waiting_for_user"
            )
            first_seen = read_json(path, {})["evidence"][0]["first_seen_at"]
            append_incident_evidence(
                path,
                {
                    "service_id": "decode-0",
                    "container": "decode-0",
                    "recovery_group": "decode-group",
                },
                {"process_present": False},
                ["process missing"],
                ["process_missing"],
            )
            updated = read_json(path, {})
            self.assertEqual(updated["status"], "waiting_for_user")
            self.assertEqual(len(updated["evidence"]), 1)
            entry = updated["evidence"][0]
            self.assertEqual(entry["repeat_count"], 2)
            self.assertEqual(entry["first_seen_at"], first_seen)
            self.assertGreaterEqual(entry["last_seen_at"], first_seen)

    def test_agent_update_preserves_monitor_fields(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_group_incident(directory, "incident-a.json", "detected")
            original = read_json(path, {})
            updated = update_incident(
                path,
                {
                    "status": "waiting_for_user",
                    "diagnosis": {"summary": "需要人工确认"},
                },
            )
            self.assertIsNotNone(updated)
            current = read_json(path, {})
            self.assertEqual(current["status"], "waiting_for_user")
            self.assertEqual(current["agent_status"], "waiting_for_user")
            self.assertEqual(current["monitor_status"], "detected")
            self.assertEqual(current["signals"], original["signals"])
            self.assertEqual(current["evidence"], original["evidence"])

    def test_agent_update_rejects_monitor_owned_fields(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_group_incident(directory, "incident-a.json", "detected")
            with self.assertRaises(ValueError):
                update_incident(path, {"monitor_status": "recovered_observed"})

    def test_incident_update_cli_maps_status_to_agent_status(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_group_incident(directory, "incident-a.json", "detected")
            payload = Path(directory) / "agent-update.json"
            payload.write_text(
                json.dumps({"status": "processing", "diagnosis": {"summary": "复核中"}}),
                encoding="utf-8",
            )
            with redirect_stdout(io.StringIO()):
                self.assertEqual(run_incident_update(path, payload), 0)
            current = read_json(path, {})
            self.assertEqual(current["status"], "processing")
            self.assertEqual(current["agent_status"], "processing")
            self.assertEqual(current["monitor_status"], "detected")

    def test_monitor_does_not_append_to_resolved_incident(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_group_incident(
                directory, "incident-a.json", "recovered_observed"
            )
            before = read_json(path, {})
            outcome = append_incident_evidence(
                path,
                {"service_id": "decode-0", "recovery_group": "decode-group"},
                {"process_present": True},
                ["process healthy"],
                ["process_missing"],
            )
            self.assertEqual(outcome, "resolved")
            self.assertEqual(read_json(path, {}), before)

    def test_changed_findings_append_new_evidence_entry(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_group_incident(directory, "incident-a.json", "detected")
            append_incident_evidence(
                path,
                {
                    "service_id": "decode-0",
                    "container": "decode-0",
                    "recovery_group": "decode-group",
                },
                {"process_present": False, "container_status": "exited"},
                ["process missing", "container exited"],
                ["process_missing", "container_exited"],
            )
            updated = read_json(path, {})
            self.assertEqual(len(updated["evidence"]), 2)
            entry = updated["evidence"][-1]
            self.assertEqual(entry["items"], ["process missing", "container exited"])
            self.assertEqual(entry["repeat_count"], 1)
            self.assertEqual(entry["first_seen_at"], entry["last_seen_at"])

    def test_interleaved_services_do_not_cross_merge(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_group_incident(directory, "incident-a.json", "detected")
            for service_id in ("decode-1", "decode-0"):
                append_incident_evidence(
                    path,
                    {
                        "service_id": service_id,
                        "container": service_id,
                        "recovery_group": "decode-group",
                    },
                    {"process_present": False},
                    ["process missing"],
                    ["process_missing"],
                )
            updated = read_json(path, {})
            self.assertEqual(len(updated["evidence"]), 2)
            repeats = {
                entry["service"]: entry["repeat_count"]
                for entry in updated["evidence"]
            }
            self.assertEqual(repeats, {"decode-0": 2, "decode-1": 1})

    def test_stale_matching_entry_is_not_reused(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_group_incident(directory, "incident-a.json", "detected")
            for findings, finding_signals in (
                (["container exited"], ["container_exited"]),
                (["process missing"], ["process_missing"]),
            ):
                append_incident_evidence(
                    path,
                    {
                        "service_id": "decode-0",
                        "container": "decode-0",
                        "recovery_group": "decode-group",
                    },
                    {"process_present": False},
                    findings,
                    finding_signals,
                )
            updated = read_json(path, {})
            self.assertEqual(len(updated["evidence"]), 3)
            self.assertEqual(updated["evidence"][-1]["repeat_count"], 1)

    def test_suppressed_dependency_entries_merge_by_kind(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_group_incident(directory, "incident-a.json", "detected")
            for _ in range(2):
                append_incident_evidence(
                    path,
                    {
                        "service_id": "decode-1",
                        "container": "decode-1",
                        "recovery_group": "decode-group",
                    },
                    {"readiness_ok": False},
                    ["readiness: connection refused"],
                    ["readiness_failed"],
                    suppressed_by="decode-0",
                )
            updated = read_json(path, {})
            self.assertEqual(len(updated["evidence"]), 2)
            entry = updated["evidence"][-1]
            self.assertEqual(entry["kind"], "suppressed_dependency")
            self.assertEqual(entry["suppressed_by"], "decode-0")
            self.assertEqual(entry["repeat_count"], 2)

    def test_newest_unresolved_incident_wins(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            self._write_group_incident(
                directory, "incident-old.json", "failed", "2025-01-01T00:00:00Z"
            )
            newest = self._write_group_incident(
                directory, "incident-new.json", "waiting_for_user", "2025-01-02T00:00:00Z"
            )
            self.assertEqual(
                _find_open_incident(Path(directory), "decode-group"), newest
            )

    def test_atomic_json_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            atomic_write_json(path, {"status": "running"})
            self.assertEqual(read_json(path, {}), {"status": "running"})
            self.assertFalse(path.with_name(".state.json.unknown.tmp").exists())


if __name__ == "__main__":
    unittest.main()

