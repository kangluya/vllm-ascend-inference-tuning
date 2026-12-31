#!/usr/bin/env python3
"""Resident vLLM fault detector and Pi HTTP notifier.

The monitor observes deployment facts from monitor-manifest.json. It records
facts and emits incident files; recovery decisions remain in the Pi Skill.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import queue
import re
import signal
import shlex
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

LOGGER = logging.getLogger("vllm_fault_monitor")
# Resolved states release the recovery group for a new incident. The monitor
# can observe recovery, but only the Agent can complete the full validation.
RESOLVED_STATES = {"recovered", "recovered_degraded", "recovered_observed"}
AUTO_RECOVERY_ELIGIBLE_STATES = {"detected", "failed", "waiting_for_user"}
AUTO_RECOVERY_HEALTH_CONFIRMATIONS = 3
AGENT_STATUSES = {
    "processing",
    "waiting_for_user",
    "recovered",
    "recovered_degraded",
    "failed",
}
MONITOR_STATUSES = {"detected", "recovered_observed"}
INCIDENT_STATUSES = AGENT_STATUSES | MONITOR_STATUSES
AGENT_UPDATE_FIELDS = (
    "agent_status",
    "diagnosis",
    "recovery_plan",
    "recovery",
    "validation",
)
INCIDENT_LOCK_TIMEOUT_SECONDS = 5.0
STALE_LOCK_SECONDS = 60.0
INCIDENT_APPEND_ATTEMPTS = 3
APPEND_APPENDED = "appended"
APPEND_LOCKED = "locked"
APPEND_RESOLVED = "resolved"
APPEND_INVALID = "invalid"
MAX_EVIDENCE = 2000
MAX_INCIDENT_EVIDENCE = 100
SOFT_SIGNAL_CONFIRMATIONS = 3
UNKNOWN_PROBE_CONFIRMATIONS = 3
PROBE_EXECUTION_ERROR = "probe_execution_error"
STARTUP_TIMEOUT = "startup_timeout"
SCHEDULED_OFFLINE_PENDING = "scheduled_offline_pending"
DEFAULT_PROBE_INTERVAL_SECONDS = 30.0
DEFAULT_BUSINESS_PROBE_INTERVAL_SECONDS = 600.0
DEFAULT_DEPLOYMENT_MODE = "container"
CONTAINER_DEPLOYMENT_MODE = "container"
BARE_METAL_DEPLOYMENT_MODE = "bare_metal"
SUPPORTED_DEPLOYMENT_MODES = {
    CONTAINER_DEPLOYMENT_MODE,
    BARE_METAL_DEPLOYMENT_MODE,
}
PROBE_EXECUTION_ERROR_KINDS = {
    "command_execution_failed",
    "curl_execution_failed",
    "shell_syntax_error",
}
PERSISTENT_UNKNOWN_KINDS = {
    "command_timeout",
    "http_timeout",
    "ssh_failed",
    "process_check_failed",
}
HARD_SIGNALS = {
    "ssh_unreachable",
    "container_exited",
    "oom_killed",
    "docker_runtime_error",
    "process_missing",
    "npu_unhealthy",
}
SOFT_SIGNALS = {
    "container_not_running",
    "readiness_failed",
    "service_log_error",
    "business_failed",
}
HTTP_STATUS_LINE = re.compile(r"^http=([1-5][0-9]{2})(?:\s|$)")
SHELL_SYNTAX_ERROR = re.compile(
    r"^(?:[^:\n]*/)?(?:sh|bash|dash|ash|ksh|zsh|[^:/\n]+\.sh): "
    r"(?:-c: )?(?:(?:line )?\d+: )?(?:syntax error\b|unexpected EOF while looking for matching\b)",
    re.IGNORECASE | re.MULTILINE,
)
CURL_FAILURES = {
    6: "http_dns_failed",
    7: "http_connect_failed",
    18: "http_partial_response",
    22: "http_error",
    28: "http_timeout",
    52: "http_empty_response",
    56: "http_receive_failed",
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return default


def atomic_write_json(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _incident_lock_path(incident_path: Path) -> Path:
    return incident_path.parent / ".locks" / f"{incident_path.name}.lock"


def _remove_incident_lock(lock_path: Path) -> None:
    try:
        lock_path.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        LOGGER.warning("cannot remove incident lock %s: %s", lock_path, exc)


@contextmanager
def incident_lock(
    incident_path: Path,
    timeout_seconds: float = INCIDENT_LOCK_TIMEOUT_SECONDS,
) -> Iterator[bool]:
    """Serialize Monitor and Agent read-modify-write updates for one incident."""

    lock_path = _incident_lock_path(incident_path)
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        LOGGER.warning("cannot create incident lock directory: %s", exc)
        yield False
        return

    acquired = False
    deadline = time.monotonic() + timeout_seconds
    while not acquired and time.monotonic() < deadline:
        try:
            descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                stale = time.time() - lock_path.stat().st_mtime >= STALE_LOCK_SECONDS
            except OSError:
                stale = False
            if stale:
                LOGGER.warning("breaking stale incident lock %s", lock_path)
                _remove_incident_lock(lock_path)
                continue
            time.sleep(0.05)
        except OSError as exc:
            LOGGER.warning("cannot create incident lock %s: %s", lock_path, exc)
            break
        else:
            try:
                os.write(descriptor, f"{os.getpid()} {utc_now()}\n".encode("utf-8"))
            except OSError:
                pass
            finally:
                os.close(descriptor)
            acquired = True

    try:
        yield acquired
    finally:
        if acquired:
            _remove_incident_lock(lock_path)


def effective_incident_status(incident: Mapping[str, Any]) -> str | None:
    """Compute the effective status while preserving monitor recovery precedence."""

    monitor_status = str(incident.get("monitor_status") or "")
    if monitor_status == "recovered_observed":
        return monitor_status
    agent_status = str(incident.get("agent_status") or "")
    if agent_status in AGENT_STATUSES:
        return agent_status
    # Legacy Agent writes updated the top-level status directly. Preserve that
    # interpretation while old event files are migrated to agent_status.
    legacy_status = str(incident.get("status") or "")
    if legacy_status in AGENT_STATUSES:
        return legacy_status
    if legacy_status in MONITOR_STATUSES:
        return legacy_status
    if monitor_status in MONITOR_STATUSES:
        return monitor_status
    return legacy_status or None


def process_start_time(pid: int) -> str:
    stat_path = Path(f"/proc/{pid}/stat")
    fields = stat_path.read_text(encoding="utf-8").split()
    if len(fields) <= 21:
        raise RuntimeError(f"invalid process stat for pid {pid}")
    return fields[21]


def truncate(value: str) -> str:
    value = value.strip()
    return value if len(value) <= MAX_EVIDENCE else value[:MAX_EVIDENCE] + "...<truncated>"


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0


class RemoteExecutor:
    def __init__(self, timeout_seconds: int = 20) -> None:
        self.timeout_seconds = timeout_seconds

    def run(self, host: str, argv: Sequence[str]) -> CommandResult:
        remote = " ".join(shlex.quote(str(part)) for part in argv)
        command = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=5",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=3",
            host,
            remote,
        ]
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            return CommandResult(
                124,
                str(exc.stdout or ""),
                str(exc.stderr or "") + " command timed out",
                timed_out=True,
            )
        except OSError as exc:
            return CommandResult(-1, "", str(exc))
        return CommandResult(
            completed.returncode,
            completed.stdout,
            completed.stderr,
        )


def npu_health_ok(output: str, returncode: int) -> bool:
    if returncode != 0:
        return False
    lowered = output.lower()
    bad_markers = ("fault", "unhealthy", "not ok", "no device", "error")
    return not any(marker in lowered for marker in bad_markers)


def _host(service: Mapping[str, Any]) -> str:
    return str(service.get("ssh_target") or service.get("host") or "")


def _command(value: Any) -> list[str] | None:
    if not isinstance(value, list) or not value or any(not isinstance(item, str) for item in value):
        return None
    return value


def _recovery_group(service: Mapping[str, Any]) -> str:
    service_id = str(service.get("service_id") or service.get("container") or "unknown")
    return str(service.get("recovery_group") or service_id)


def _deployment_mode(service: Mapping[str, Any]) -> str:
    return str(service.get("deployment_mode") or DEFAULT_DEPLOYMENT_MODE).strip().lower()


def _schedule_time(value: Any, field: str) -> int:
    text = str(value or "")
    match = re.fullmatch(r"([01][0-9]|2[0-3]):([0-5][0-9])", text)
    if not match:
        raise ValueError(f"{field} must use HH:MM format")
    return int(match[1]) * 60 + int(match[2])


def _validated_schedule(
    value: Any, service_id: str
) -> tuple[str, list[tuple[int, int]], float] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError(f"service {service_id} availability_schedule must be an object")
    timezone_name = str(value.get("timezone") or "").strip()
    if not timezone_name:
        raise ValueError(f"service {service_id} availability_schedule requires timezone")
    try:
        ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(
            f"service {service_id} availability_schedule has unknown timezone {timezone_name!r}"
        ) from exc
    raw_windows = value.get("windows")
    if not isinstance(raw_windows, list) or not raw_windows:
        raise ValueError(f"service {service_id} availability_schedule requires windows")
    windows: list[tuple[int, int]] = []
    for index, raw_window in enumerate(raw_windows):
        if not isinstance(raw_window, Mapping):
            raise ValueError(
                f"service {service_id} availability_schedule.windows[{index}] must be an object"
            )
        start = _schedule_time(raw_window.get("start"), f"windows[{index}].start")
        end = _schedule_time(raw_window.get("end"), f"windows[{index}].end")
        if start >= end:
            raise ValueError(
                f"service {service_id} availability_schedule.windows[{index}] must not cross midnight"
            )
        windows.append((start, end))
    windows.sort()
    try:
        grace_seconds = float(value.get("startup_grace_period_seconds", 3600))
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"service {service_id} startup_grace_period_seconds must be positive"
        ) from exc
    if grace_seconds <= 0:
        raise ValueError(
            f"service {service_id} startup_grace_period_seconds must be positive"
        )
    return timezone_name, windows, grace_seconds


def validate_manifest(manifest: Mapping[str, Any]) -> None:
    services = manifest.get("services")
    if not isinstance(services, list):
        raise ValueError("manifest services must be a list")
    try:
        business_probe_interval = float(
            manifest.get(
                "business_probe_interval_seconds",
                DEFAULT_BUSINESS_PROBE_INTERVAL_SECONDS,
            )
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("business_probe_interval_seconds must be positive") from exc
    if business_probe_interval <= 0:
        raise ValueError("business_probe_interval_seconds must be positive")
    for service in services:
        if not isinstance(service, Mapping):
            raise ValueError("each service in manifest must be an object")
        service_id = str(service.get("service_id") or service.get("container") or "unknown")
        deployment_mode = _deployment_mode(service)
        _validated_schedule(service.get("availability_schedule"), service_id)
        if deployment_mode not in SUPPORTED_DEPLOYMENT_MODES:
            raise ValueError(
                "service "
                f"{service_id} deployment_mode must be one of "
                f"{sorted(SUPPORTED_DEPLOYMENT_MODES)}"
            )
        container = str(service.get("container") or "")
        command = _command(service.get("process_check_command"))
        if command is None:
            raise ValueError(f"service {service_id} requires process_check_command")
        if deployment_mode == CONTAINER_DEPLOYMENT_MODE:
            if not container:
                raise ValueError(f"service {service_id} requires container")
            if len(command) < 3 or command[0] != "docker":
                raise ValueError(
                    f"service {service_id} process_check_command must be container-scoped"
                )
            if command[1] not in {"exec", "top"} or command[2] != container:
                raise ValueError(
                    f"service {service_id} process_check_command must target {container}"
                )
        elif command[0] == "docker":
            raise ValueError(
                f"service {service_id} bare_metal process_check_command must run on the host"
            )


def _probe_details(
    name: str,
    command: Sequence[str],
    result: CommandResult,
    *,
    deployment_mode: str = DEFAULT_DEPLOYMENT_MODE,
) -> dict[str, Any]:
    outcome, kind = ("ok", "ok") if result.ok else ("failed", "check_failed")
    http_status = None
    if result.timed_out:
        outcome, kind = "unknown", "command_timeout"
    elif result.returncode == 255:
        outcome, kind = "unknown", "ssh_failed"
    elif result.returncode < 0 or result.returncode in {126, 127}:
        outcome, kind = "unknown", "command_execution_failed"
    elif not result.ok and SHELL_SYNTAX_ERROR.search(result.stderr):
        outcome, kind = "unknown", "shell_syntax_error"
    elif name in {"readiness", "business_probe"} and command[0].rsplit("/", 1)[-1] == "curl":
        body = result.stdout
        # Only interpret an explicit curl write-out marker, not a response body or log line.
        if any(
            option in {"-w", "--write-out"} and "http=%{http_code}" in fmt
            for option, fmt in zip(command, command[1:])
        ):
            before_status, _, last_line = body.rstrip().rpartition("\n")
            match = HTTP_STATUS_LINE.match(last_line)
            if match:
                http_status = int(match[1])
                body = before_status
        if result.returncode in {0, 22} and http_status is not None and http_status >= 400:
            outcome, kind = "failed", "http_5xx" if http_status >= 500 else "http_4xx"
        elif result.returncode in {1, 2, 3, 4, 23, 26, 27, 48, 77}:
            outcome, kind = "unknown", "curl_execution_failed"
        elif name == "business_probe" and result.returncode == 28:
            outcome, kind = "unknown", "http_timeout"
        elif not result.ok:
            kind = CURL_FAILURES.get(result.returncode, "http_check_failed")
        elif name == "business_probe":
            try:
                response = json.loads(body)
            except (ValueError, RecursionError):
                response = None
            if isinstance(response, dict) and response.get("error") is not None:
                outcome, kind = "failed", "business_response_error"
    elif name == "process" and not result.ok:
        # A failed docker top cannot prove absence. For process checks, only a
        # clean negative result (e.g. pgrep exiting 1) proves the process is missing.
        valid_missing = result.returncode == 1 and not result.stderr.strip()
        if deployment_mode == CONTAINER_DEPLOYMENT_MODE:
            valid_missing = (
                len(command) > 1
                and command[0] == "docker"
                and command[1] == "exec"
                and valid_missing
            )
        if not valid_missing:
            outcome, kind = "unknown", "process_check_failed"
        else:
            kind = "process_not_found"
    elif name == "npu" and not npu_health_ok(result.stdout, result.returncode):
        outcome, kind = "failed", "npu_check_failed"
    detail = {
        "outcome": outcome,
        "kind": kind,
        "returncode": result.returncode,
    }
    if http_status is not None:
        detail["http_status"] = http_status
    return detail


def _service_probe(
    executor: RemoteExecutor,
    service: Mapping[str, Any],
    *,
    include_business_probe: bool = True,
) -> tuple[dict[str, Any], list[str]]:
    service_id = str(service.get("service_id") or service.get("container") or "unknown")
    host = _host(service)
    deployment_mode = _deployment_mode(service)
    container = str(service.get("container") or "")
    probe_results: dict[str, dict[str, Any]] = {}
    observation: dict[str, Any] = {
        "service_id": service_id,
        "host": host,
        "deployment_mode": deployment_mode,
        "container": container,
        "ssh_reachable": True,
        "container_status": (
            "unknown"
            if deployment_mode == CONTAINER_DEPLOYMENT_MODE
            else "not_applicable"
        ),
        "process_present": None,
        "readiness_ok": None,
        "npu_healthy": None,
        "log_error": None,
        "business_ok": None,
        "probe_results": probe_results,
    }
    evidence: list[str] = []

    if not host or (
        deployment_mode == CONTAINER_DEPLOYMENT_MODE and not container
    ):
        observation["probe_error"] = (
            "manifest missing host or container"
            if deployment_mode == CONTAINER_DEPLOYMENT_MODE
            else "manifest missing host"
        )
        return observation, [
            "manifest_missing_host_or_container"
            if deployment_mode == CONTAINER_DEPLOYMENT_MODE
            else "manifest_missing_host"
        ]

    def run_probe(name: str, command: Sequence[str]) -> CommandResult:
        result = executor.run(host, command)
        detail = _probe_details(
            name,
            command,
            result,
            deployment_mode=deployment_mode,
        )
        probe_results[name] = detail
        status = f" http={detail['http_status']}" if "http_status" in detail else ""
        summary = f"{name}: {detail['kind']} rc={result.returncode}{status}"
        output = result.stdout or result.stderr
        if (
            detail["outcome"] != "ok"
            and detail["kind"] != "business_response_error"
            and result.stderr
        ):
            output = result.stderr
        evidence.append(f"{summary} {truncate(output)}".rstrip())
        if detail["outcome"] == "unknown":
            LOGGER.warning("inconclusive probe for %s (%s): %s", service_id, host, summary)
        return result

    if deployment_mode == CONTAINER_DEPLOYMENT_MODE:
        inspect = run_probe(
            "docker_inspect",
            [
                "docker",
                "inspect",
                "--format",
                "{{.State.Status}}\t{{.State.OOMKilled}}\t{{.State.ExitCode}}\t{{if .State.Health}}{{.State.Health.Status}}{{end}}",
                container,
            ],
        )
        inspect_details = probe_results["docker_inspect"]
        if inspect_details["kind"] == "ssh_failed":
            observation["ssh_reachable"] = False
            return observation, evidence

        if inspect_details["outcome"] == "unknown":
            observation["ssh_reachable"] = None
        elif not inspect.ok:
            error = (inspect.stderr + inspect.stdout).lower()
            missing = "no such object" in error or "no such container" in error
            observation["container_status"] = "not_found" if missing else "docker_runtime_error"
        else:
            parts = inspect.stdout.strip().split("\t")
            observation["container_status"] = parts[0] if parts else "unknown"
            observation["oom_killed"] = len(parts) > 1 and parts[1].lower() == "true"
            observation["exit_code"] = parts[2] if len(parts) > 2 else ""

    for name, command_key, observation_key in (
        ("process", "process_check_command", "process_present"),
        ("readiness", "readiness_command", "readiness_ok"),
        ("npu", "npu_command", "npu_healthy"),
        ("log_check", "log_check_command", "log_error"),
        ("business_probe", "business_probe_command", "business_ok"),
    ):
        if name == "business_probe" and not include_business_probe:
            continue
        command = _command(service.get(command_key))
        if command is None or (
            name == "process"
            and deployment_mode == CONTAINER_DEPLOYMENT_MODE
            and observation["container_status"] != "running"
        ):
            continue
        run_probe(name, command)
        outcome = probe_results[name]["outcome"]
        if outcome != "unknown":
            observation[observation_key] = outcome == ("failed" if name == "log_check" else "ok")

    return observation, evidence


def _signals(observation: Mapping[str, Any]) -> list[str]:
    signals: list[str] = []
    deployment_mode = str(
        observation.get("deployment_mode") or DEFAULT_DEPLOYMENT_MODE
    )
    if observation.get("ssh_reachable") is False:
        signals.append("ssh_unreachable")
    if deployment_mode == CONTAINER_DEPLOYMENT_MODE:
        if observation.get("container_status") in {"exited", "created", "dead", "not_found"}:
            signals.append("container_exited")
        if observation.get("container_status") in {"paused", "restarting"}:
            signals.append("container_not_running")
        if observation.get("oom_killed") is True:
            signals.append("oom_killed")
        if observation.get("container_status") == "docker_runtime_error":
            signals.append("docker_runtime_error")
    if observation.get("process_present") is False:
        signals.append("process_missing")
    if observation.get("readiness_ok") is False:
        signals.append("readiness_failed")
    if observation.get("npu_healthy") is False:
        signals.append("npu_unhealthy")
    if observation.get("log_error") is True:
        signals.append("service_log_error")
    if observation.get("business_ok") is False:
        signals.append("business_failed")
    if any(
        detail["kind"] in PROBE_EXECUTION_ERROR_KINDS
        for detail in observation.get("probe_results", {}).values()
    ):
        signals.append(PROBE_EXECUTION_ERROR)
    return signals


def _incident_path(events_dir: Path, incident_id: str) -> Path:
    return events_dir / f"{incident_id}.json"


def _find_open_incident(
    events_dir: Path,
    recovery_group: str,
    *,
    probe_only: bool = False,
) -> Path | None:
    # Unresolved incidents (anything but resolved states) are append targets:
    # the monitor never opens a duplicate incident or re-notifies the Agent
    # while a failed/waiting_for_user incident still represents the fault.
    if not events_dir.exists():
        return None
    newest: Path | None = None
    newest_updated = ""
    for path in events_dir.glob("incident-*.json"):
        item = read_json(path, {})
        if not isinstance(item, dict):
            continue
        if effective_incident_status(item) in RESOLVED_STATES:
            continue
        if (item.get("signals") == [PROBE_EXECUTION_ERROR]) != probe_only:
            continue
        item_group = item.get("recovery_group") or item.get("service")
        if item_group != recovery_group:
            continue
        updated = str(item.get("updated_at") or "")
        if updated >= newest_updated:
            newest = path
            newest_updated = updated
    return newest


def append_incident_evidence(
    path: Path,
    service: Mapping[str, Any],
    observation: Mapping[str, Any],
    evidence: Sequence[str],
    signals: Sequence[str],
    confirmation_count: int = 1,
    first_failed_at: str | None = None,
    suppressed_by: str | None = None,
) -> str:
    """Merge monitor evidence into the latest incident under its lock."""

    with incident_lock(path) as acquired:
        if not acquired:
            LOGGER.warning("skip evidence append for %s: lock busy", path)
            return APPEND_LOCKED
        incident = read_json(path, {})
        if not isinstance(incident, dict):
            return APPEND_INVALID
        if effective_incident_status(incident) in RESOLVED_STATES:
            return APPEND_RESOLVED
        service_id = str(service.get("service_id") or service.get("container") or "unknown")
        affected = incident.setdefault("affected_services", [])
        if isinstance(affected, list) and service_id not in affected:
            affected.append(service_id)
        if suppressed_by is None:
            existing_signals = incident.setdefault("signals", [])
            if isinstance(existing_signals, list):
                incident["signals"] = sorted(set(existing_signals).union(signals))
        else:
            suppressed_signals = incident.setdefault("suppressed_signals", {})
            if isinstance(suppressed_signals, dict):
                for signal in signals:
                    suppressed_signals[signal] = int(suppressed_signals.get(signal, 0) or 0) + 1
        existing_evidence = incident.setdefault("evidence", [])
        if isinstance(existing_evidence, list):
            evidence_kind = "suppressed_dependency" if suppressed_by else "monitor_probe"
            now = utc_now()
            items = [truncate(item) for item in evidence]
            target = None
            for entry in reversed(existing_evidence):
                if not isinstance(entry, dict):
                    continue
                if entry.get("kind") != evidence_kind or entry.get("service") != service_id:
                    continue
                previous = entry.get("items")
                same_items = (
                    isinstance(previous, list)
                    and previous
                    and {str(value) for value in previous} == set(items)
                )
                if not same_items:
                    break
                target = entry
                break
            if target is not None:
                target["repeat_count"] = int(target.get("repeat_count", 1) or 1) + 1
                target["last_seen_at"] = now
            else:
                existing_evidence.append(
                    {
                        "kind": evidence_kind,
                        "service": service_id,
                        "items": items,
                        "first_seen_at": now,
                        "last_seen_at": now,
                        "repeat_count": 1,
                        **({"suppressed_by": suppressed_by} if suppressed_by else {}),
                    }
                )
            if len(existing_evidence) > MAX_INCIDENT_EVIDENCE:
                dropped = len(existing_evidence) - MAX_INCIDENT_EVIDENCE
                incident["evidence_dropped"] = int(incident.get("evidence_dropped", 0) or 0) + dropped
                del existing_evidence[:-MAX_INCIDENT_EVIDENCE]
        if suppressed_by is not None:
            incident["suppressed_count"] = int(incident.get("suppressed_count", 0) or 0) + 1
        incident["confirmation_count"] = max(
            int(incident.get("confirmation_count", 1) or 1), confirmation_count
        )
        if first_failed_at is not None and not incident.get("first_failed_at"):
            incident["first_failed_at"] = first_failed_at
        incident["last_observation"] = dict(observation)
        incident["updated_at"] = utc_now()
        atomic_write_json(path, incident)
        return APPEND_APPENDED


def update_incident(
    path: Path,
    updates: Mapping[str, Any],
    *,
    timeout_seconds: float = INCIDENT_LOCK_TIMEOUT_SECONDS,
) -> dict[str, Any] | None:
    """Apply Agent-owned fields without overwriting Monitor-owned fields."""

    payload = dict(updates)
    if "status" in payload:
        if "agent_status" in payload:
            raise ValueError("use either status or agent_status, not both")
        payload["agent_status"] = payload.pop("status")
    unsupported = sorted(set(payload) - set(AGENT_UPDATE_FIELDS))
    if unsupported:
        raise ValueError("unsupported incident update fields: " + ", ".join(unsupported))
    if "agent_status" in payload and payload["agent_status"] not in AGENT_STATUSES:
        raise ValueError(f"unsupported Agent status: {payload['agent_status']!r}")
    with incident_lock(path, timeout_seconds) as acquired:
        if not acquired:
            return None
        incident = read_json(path, {})
        if not isinstance(incident, dict):
            raise ValueError(f"incident is missing or invalid: {path}")
        for field, value in payload.items():
            incident[field] = value
        incident["status"] = effective_incident_status(incident) or "detected"
        incident["updated_at"] = utc_now()
        atomic_write_json(path, incident)
        return incident


def build_incident(
    manifest: Mapping[str, Any],
    service: Mapping[str, Any],
    observation: Mapping[str, Any],
    evidence: Sequence[str],
    *,
    signals: Sequence[str],
    event: Mapping[str, Any] | None = None,
    confirmation_count: int = 1,
    first_failed_at: str | None = None,
) -> dict[str, Any]:
    incident_id = "incident-" + uuid.uuid4().hex
    detected_at = utc_now()
    return {
        "schema_version": 1,
        "incident_id": incident_id,
        "deployment_key": manifest.get("deployment_key"),
        "detected_at": detected_at,
        "service": service.get("service_id") or service.get("container"),
        "node": service.get("host"),
        "recovery_group": _recovery_group(service),
        "affected_services": [service.get("service_id") or service.get("container")],
        "signals": list(signals),
        "evidence": [
            {
                "kind": "monitor_probe",
                "service": service.get("service_id") or service.get("container"),
                "items": [truncate(item) for item in evidence],
                "first_seen_at": detected_at,
                "last_seen_at": detected_at,
                "repeat_count": 1,
            }
        ]
        if evidence
        else [],
        "evidence_dropped": 0,
        "observation": dict(observation),
        "trigger": dict(event or {}),
        "status": "detected",
        "monitor_status": "detected",
        "confirmation_count": confirmation_count,
        "first_failed_at": first_failed_at or detected_at,
        "diagnosis": None,
        "recovery": None,
        "validation": None,
        "updated_at": utc_now(),
    }


def _dashboard_service_config(service: Mapping[str, Any]) -> dict[str, Any]:
    keys = (
        "service_id",
        "role",
        "host",
        "container",
        "deployment_mode",
        "recovery_group",
        "recovery_scope",
        "depends_on",
        "availability_schedule",
    )
    return {key: service[key] for key in keys if key in service}


def _dashboard_incident(incident: Mapping[str, Any]) -> dict[str, Any]:
    keys = (
        "schema_version",
        "incident_id",
        "deployment_key",
        "detected_at",
        "updated_at",
        "service",
        "node",
        "recovery_group",
        "affected_services",
        "signals",
        "status",
        "monitor_status",
        "agent_status",
        "confirmation_count",
        "first_failed_at",
        "diagnosis",
        "recovery_plan",
        "recovery",
        "validation",
        "auto_recovery",
    )
    return {key: incident[key] for key in keys if incident.get(key) is not None}


class Monitor:
    def __init__(
        self,
        manifest_path: Path,
    ) -> None:
        self.manifest_path = manifest_path
        self.manifest = read_json(manifest_path, {})
        if not isinstance(self.manifest, dict):
            raise ValueError("manifest must be a JSON object")
        validate_manifest(self.manifest)
        self.root = Path(str(self.manifest.get("deployment_dir") or manifest_path.parent))
        self.events_dir = self.root / "events"
        self.state_path = self.root / "monitor-state.json"
        state = read_json(self.state_path, {})
        self.state = dict(state) if isinstance(state, dict) else {}
        stored_availability = self.state.get("service_availability", {})
        self.service_availability: dict[str, dict[str, Any]] = (
            {
                str(key): dict(value)
                for key, value in stored_availability.items()
                if isinstance(value, Mapping)
            }
            if isinstance(stored_availability, Mapping)
            else {}
        )
        heartbeat_count = self.state.get("heartbeat_count", 0)
        self.heartbeat_count = (
            heartbeat_count
            if isinstance(heartbeat_count, int) and heartbeat_count >= 0
            else 0
        )
        self.current_status: str | None = None
        self.business_probe_interval_seconds = float(
            self.manifest.get(
                "business_probe_interval_seconds",
                DEFAULT_BUSINESS_PROBE_INTERVAL_SECONDS,
            )
        )
        self.last_business_probe_started: float | None = None
        self.executor = RemoteExecutor(
            int(self.manifest.get("probe_timeout_seconds", 20))
        )
        self.stop_event = threading.Event()
        self.report_queue: queue.Queue[Path] = queue.Queue()
        self.soft_failure_counts: dict[tuple[str, str], int] = {}
        self.soft_failure_first_seen: dict[tuple[str, str], str] = {}
        self.unknown_probe_streaks: dict[str, dict[str, tuple[int, str]]] = {}
        self.auto_recovery_health_streaks: dict[str, tuple[int, str]] = {}
        self.business_recovery_confirmed_services: dict[str, set[str]] = {}
        self.reporter = threading.Thread(
            target=self._report_loop,
            name="pi-http-reporter",
            daemon=True,
        )

    @property
    def services(self) -> list[Mapping[str, Any]]:
        values = self.manifest.get("services", [])
        return [item for item in values if isinstance(item, dict)]

    def _schedule_window(
        self, service: Mapping[str, Any], now: datetime | None = None
    ) -> dict[str, Any] | None:
        service_id = str(service.get("service_id") or service.get("container") or "unknown")
        validated = _validated_schedule(service.get("availability_schedule"), service_id)
        if validated is None:
            return None
        timezone_name, windows, grace_seconds = validated
        zone = ZoneInfo(timezone_name)
        now_utc = now or datetime.now(timezone.utc)
        local = now_utc.astimezone(zone)
        minute = local.hour * 60 + local.minute
        active_window = next(
            ((start, end) for start, end in windows if start <= minute < end),
            None,
        )
        if active_window is None:
            return {
                "active": False,
                "timezone": timezone_name,
                "grace_seconds": grace_seconds,
                "now": now_utc,
            }
        start_minute, end_minute = active_window
        start_local = local.replace(
            hour=start_minute // 60,
            minute=start_minute % 60,
            second=0,
            microsecond=0,
        )
        window_key = (
            f"{local.date().isoformat()}:{start_minute:04d}-{end_minute:04d}:"
            f"{timezone_name}"
        )
        return {
            "active": True,
            "timezone": timezone_name,
            "grace_seconds": grace_seconds,
            "window_key": window_key,
            "window_start": start_local.astimezone(timezone.utc),
            "now": now_utc,
        }

    def _availability_for_service(
        self, service: Mapping[str, Any], now: datetime | None = None
    ) -> dict[str, Any]:
        service_id = str(service.get("service_id") or service.get("container") or "unknown")
        schedule = self._schedule_window(service, now)
        if schedule is None:
            self.service_availability.pop(service_id, None)
            return {"status": "online", "suppress_incidents": False}
        if not schedule["active"]:
            runtime = self.service_availability.get(service_id, {})
            previous_status = str(runtime.get("availability_status") or "")
            if previous_status == "fault":
                return {
                    "status": "fault",
                    "suppress_incidents": False,
                    "outside_window": True,
                    "planned_offline_confirmation": False,
                    "schedule": schedule,
                }
            planned_offline_confirmation = runtime.get("online") is True
            if runtime.get("availability_status") != "scheduled_offline":
                runtime["availability_status"] = SCHEDULED_OFFLINE_PENDING
                runtime["schedule_timezone"] = schedule["timezone"]
                runtime["offline_window_key"] = schedule.get("window_key")
                self.service_availability[service_id] = runtime
                return {
                    "status": SCHEDULED_OFFLINE_PENDING,
                    "suppress_incidents": True,
                    "scheduled_offline_pending": True,
                    "planned_offline_confirmation": planned_offline_confirmation,
                    "schedule": schedule,
                }
            return {
                "status": "scheduled_offline",
                "suppress_incidents": True,
                "schedule": schedule,
            }

        runtime = self.service_availability.get(service_id, {})
        if runtime.get("window_key") != schedule["window_key"]:
            runtime = {
                "window_key": schedule["window_key"],
                "online": False,
                "startup_started_at": schedule["window_start"].isoformat(),
            }
        runtime["schedule_timezone"] = schedule["timezone"]
        runtime["startup_grace_period_seconds"] = schedule["grace_seconds"]
        self.service_availability[service_id] = runtime
        if runtime.get("online") is True:
            return {
                "status": "online",
                "suppress_incidents": False,
                "online": True,
                "schedule": schedule,
            }
        startup_expired = (
            schedule["now"]
            >= schedule["window_start"] + timedelta(seconds=schedule["grace_seconds"])
        )
        return {
            "status": "fault" if startup_expired else "starting",
            "suppress_incidents": not startup_expired,
            "startup_expired": startup_expired,
            "schedule": schedule,
        }

    @staticmethod
    def _scheduled_offline_probe_unhealthy(result: Mapping[str, Any]) -> bool:
        """Return whether a base probe explicitly confirms service shutdown."""
        observation = result.get("observation")
        if not isinstance(observation, Mapping):
            return False
        signals = set(result.get("signals", []))
        if signals.intersection(HARD_SIGNALS | {"readiness_failed", "container_not_running"}):
            return True
        probe_results = observation.get("probe_results")
        if not isinstance(probe_results, Mapping):
            return False
        for name, detail in probe_results.items():
            if name == "business_probe" or not isinstance(detail, Mapping):
                continue
            if detail.get("outcome") == "failed" and detail.get("kind") not in PERSISTENT_UNKNOWN_KINDS:
                return True
        return False

    def _availability_result(
        self, service: Mapping[str, Any], status: str
    ) -> dict[str, Any]:
        service_id = str(service.get("service_id") or service.get("container") or "unknown")
        host = _host(service)
        deployment_mode = _deployment_mode(service)
        return {
            "service_id": service_id,
            "availability_status": status,
            "signals": [],
            "inconclusive_probes": [],
            "observation": {
                "service_id": service_id,
                "host": host,
                "deployment_mode": deployment_mode,
                "container": str(service.get("container") or ""),
                "availability_status": status,
                "scheduled_offline": status == "scheduled_offline",
                "ssh_reachable": None,
                "container_status": (
                    "not_applicable"
                    if deployment_mode == BARE_METAL_DEPLOYMENT_MODE
                    else "not_probed"
                ),
                "process_present": None,
                "readiness_ok": None,
                "npu_healthy": None,
                "log_error": None,
                "business_ok": None,
                "probe_results": {},
            },
        }

    def write_state(self, status: str, **extra: Any) -> None:
        self.current_status = status
        monitor_started_at = self.state.get("monitor_started_at")
        if not isinstance(monitor_started_at, str) or not monitor_started_at.strip():
            monitor_started_at = utc_now()
        self.state.update(
            {
                "schema_version": 1,
                "status": status,
                "monitor_started_at": monitor_started_at,
                "monitor_pid": os.getpid(),
                "monitor_pgid": os.getpgrp(),
                "process_start_time": process_start_time(os.getpid()),
                "command": " ".join(shlex.quote(part) for part in os.sys.argv),
                "deployment_key": self.manifest.get("deployment_key"),
                "manifest_path": str(self.manifest_path.resolve()),
                "updated_at": utc_now(),
            }
        )
        self.state.update(extra)
        atomic_write_json(self.state_path, self.state)

    def dashboard_snapshot(self) -> dict[str, Any]:
        probe_round_value = self.state.get("probe_round", {})
        probe_round = (
            dict(probe_round_value)
            if isinstance(probe_round_value, Mapping)
            else {}
        )
        previous_round_value = self.state.get("last_completed_probe_round", {})
        previous_round = (
            dict(previous_round_value)
            if isinstance(previous_round_value, Mapping)
            else {}
        )
        current_round_completed = probe_round.get("status") == "completed"
        export_round = probe_round if current_round_completed else previous_round
        results = {
            str(result.get("service_id")): result
            for result in export_round.get("service_results", [])
            if isinstance(result, Mapping)
        }
        services: list[dict[str, Any]] = []
        for service in self.services:
            service_id = str(
                service.get("service_id") or service.get("container") or "unknown"
            )
            result = results.get(service_id, {})
            observation = (
                dict(result.get("observation", {}))
                if isinstance(result.get("observation"), Mapping)
                else {}
            )
            services.append(
                {
                    "service_id": service_id,
                    "config": _dashboard_service_config(service),
                    "availability_status": result.get("availability_status"),
                    "signals": list(result.get("signals", [])),
                    "previous_signals": [],
                    "inconclusive_probes": list(
                        result.get("inconclusive_probes", [])
                    ),
                    "observation": observation,
                    "probe_results": dict(observation.get("probe_results", {})),
                    "probe_round_status": export_round.get("status"),
                }
            )
        incidents: list[dict[str, Any]] = []
        if self.events_dir.exists():
            for path in sorted(self.events_dir.glob("incident-*.json")):
                incident = read_json(path, {})
                if isinstance(incident, Mapping):
                    incidents.append(_dashboard_incident(incident))
        control_host = self.manifest.get("control_host")
        if isinstance(control_host, Mapping):
            monitor_id = str(
                control_host.get("name")
                or control_host.get("host")
                or control_host.get("ssh_target")
                or self.manifest.get("deployment_key")
                or "fault-monitor"
            )
        else:
            monitor_id = str(
                control_host
                or self.manifest.get("deployment_key")
                or "fault-monitor"
            )
        return {
            "schema_version": 1,
            "deployment_key": self.manifest.get("deployment_key"),
            "monitor_id": monitor_id,
            "sequence": int(export_round.get("sequence") or self.heartbeat_count),
            "observed_at": str(
                export_round.get("completed_at")
                or self.state.get("last_probe_completed_at")
                or self.state.get("updated_at")
                or utc_now()
            ),
            "monitor": {
                "status": self.state.get("status"),
                "monitor_started_at": self.state.get("monitor_started_at"),
                "heartbeat_count": self.state.get("heartbeat_count"),
                "updated_at": self.state.get("updated_at"),
                "last_probe_completed_at": self.state.get(
                    "last_probe_completed_at"
                ),
            },
            "probe_round": {
                key: export_round.get(key)
                for key in (
                    "sequence",
                    "status",
                    "started_at",
                    "completed_at",
                    "duration_ms",
                    "service_count",
                    "completed_services",
                )
            },
            "manifest": {
                "schema_version": self.manifest.get("schema_version"),
                "deployment_mode": self.manifest.get("deployment_mode"),
                "probe_interval_seconds": self.manifest.get(
                    "probe_interval_seconds", DEFAULT_PROBE_INTERVAL_SECONDS
                ),
                "business_probe_interval_seconds": self.manifest.get(
                    "business_probe_interval_seconds",
                    DEFAULT_BUSINESS_PROBE_INTERVAL_SECONDS,
                ),
            },
            "services": services,
            "incidents": incidents,
        }

    def _service_keys(self, service: Mapping[str, Any]) -> set[str]:
        return {
            str(value)
            for value in (
                service.get("service_id"),
                service.get("container"),
                service.get("recovery_group"),
            )
            if value
        }

    def _dependency_keys(self, service: Mapping[str, Any]) -> set[str]:
        pending = [str(value) for value in service.get("depends_on", []) if value]
        dependencies: set[str] = set()
        while pending:
            dependency = pending.pop()
            if dependency in dependencies:
                continue
            dependencies.add(dependency)
            target = next(
                (
                    candidate
                    for candidate in self.services
                    if dependency in self._service_keys(candidate)
                ),
                None,
            )
            if target is not None:
                dependencies.update(self._service_keys(target))
                pending.extend(str(value) for value in target.get("depends_on", []) if value)
        return dependencies

    def _processing_dependency_incident(
        self,
        service: Mapping[str, Any],
    ) -> tuple[Path, str] | None:
        dependencies = self._dependency_keys(service)
        if not dependencies or not self.events_dir.exists():
            return None
        for path in self.events_dir.glob("incident-*.json"):
            item = read_json(path, {})
            if not isinstance(item, dict) or effective_incident_status(item) != "processing":
                continue
            if item.get("signals") == [PROBE_EXECUTION_ERROR]:
                continue
            group = str(item.get("recovery_group") or item.get("service") or "")
            if group in dependencies:
                incident_id = str(item.get("incident_id") or path.stem)
                return path, incident_id
        return None

    def confirm_signals(
        self,
        service: Mapping[str, Any],
        signals: Sequence[str],
        *,
        preserve_missing: set[str] | None = None,
    ) -> tuple[list[str], int, str | None]:
        service_id = str(service.get("service_id") or service.get("container") or "unknown")
        current_soft = set(signals).intersection(SOFT_SIGNALS)
        preserve_missing = preserve_missing or set()
        confirmed: list[str] = [signal for signal in signals if signal in HARD_SIGNALS]
        first_failed_at: str | None = None
        confirmation_count = 1

        for signal in SOFT_SIGNALS:
            key = (service_id, signal)
            if signal not in current_soft:
                if signal in preserve_missing:
                    continue
                self.soft_failure_counts.pop(key, None)
                self.soft_failure_first_seen.pop(key, None)
                continue
            count = self.soft_failure_counts.get(key, 0) + 1
            self.soft_failure_counts[key] = count
            first_seen = self.soft_failure_first_seen.setdefault(key, utc_now())
            if count >= SOFT_SIGNAL_CONFIRMATIONS:
                confirmed.append(signal)
                confirmation_count = max(confirmation_count, count)
                first_failed_at = first_seen

        return sorted(set(confirmed)), confirmation_count, first_failed_at

    def _confirm_unknown_probes(
        self,
        service: Mapping[str, Any],
        probe_results: Mapping[str, Mapping[str, Any]],
        *,
        periodic: bool,
        preserve_missing: set[str] | None = None,
    ) -> dict[str, tuple[int, str]]:
        service_id = str(service.get("service_id") or service.get("container") or "unknown")
        previous = self.unknown_probe_streaks.get(service_id, {})
        preserve_missing = preserve_missing or set()
        if not periodic:
            for name, detail in probe_results.items():
                if detail["outcome"] != "unknown":
                    previous.pop(name, None)
            return {}

        # A conclusive check or removed probe breaks the streak. A probe skipped
        # only because of frequency reduction keeps its prior count, but does
        # not add another observation or report the same threshold again.
        current: dict[str, tuple[int, str]] = {}
        observed: set[str] = set()
        now = utc_now()
        for name, detail in probe_results.items():
            kind = detail["kind"]
            if kind not in PERSISTENT_UNKNOWN_KINDS:
                continue
            if name == "docker_inspect" and kind == "ssh_failed":
                continue  # The first SSH failure already has a hard signal.
            count, first_seen = previous.get(name, (0, now))
            current[name] = (count + 1, first_seen)
            observed.add(name)
        for name in preserve_missing:
            if name not in current and name in previous:
                current[name] = previous[name]

        if current:
            self.unknown_probe_streaks[service_id] = current
        else:
            self.unknown_probe_streaks.pop(service_id, None)
        return {
            name: streak
            for name, streak in current.items()
            if name in observed and streak[0] >= UNKNOWN_PROBE_CONFIRMATIONS
        }

    def _base_probes_healthy(
        self,
        service: Mapping[str, Any],
        result: Mapping[str, Any] | None,
        *,
        ignore_business_failures: bool = False,
    ) -> bool:
        """Return whether non-business probes prove the service is healthy."""
        if not isinstance(result, Mapping):
            return False
        observation = result.get("observation")
        if not isinstance(observation, Mapping):
            return False
        if observation.get("ssh_reachable") is not True:
            return False

        deployment_mode = _deployment_mode(service)
        probe_results = observation.get("probe_results")
        if not isinstance(probe_results, Mapping):
            return False
        if deployment_mode == CONTAINER_DEPLOYMENT_MODE:
            if observation.get("container_status") != "running":
                return False
            inspect = probe_results.get("docker_inspect")
            if not isinstance(inspect, Mapping) or inspect.get("outcome") != "ok":
                return False
            if observation.get("oom_killed") is True:
                return False

        required_probes = (
            ("process", "process_check_command", "process_present", True),
            ("readiness", "readiness_command", "readiness_ok", True),
            ("npu", "npu_command", "npu_healthy", True),
            ("log_check", "log_check_command", "log_error", False),
        )
        for name, command_key, observation_key, expected in required_probes:
            if _command(service.get(command_key)) is None:
                continue
            if observation.get(observation_key) is not expected:
                return False
            detail = probe_results.get(name)
            if not isinstance(detail, Mapping) or detail.get("outcome") != "ok":
                return False

        # A business timeout or other business-probe uncertainty does not
        # block automatic recovery because high load can delay a request. A
        # confirmed business failure remains a blocker for recovery.
        for signal in result.get("signals", []):
            if signal == "business_failed":
                if ignore_business_failures:
                    continue
                return False
            if signal != PROBE_EXECUTION_ERROR:
                return False
            non_business_unknown = any(
                name != "business_probe"
                and isinstance(detail, Mapping)
                and (
                    detail.get("outcome") == "unknown"
                    or detail.get("kind") in PROBE_EXECUTION_ERROR_KINDS
                )
                for name, detail in probe_results.items()
            )
            if non_business_unknown:
                return False
        if any(name != "business_probe" for name in result.get("inconclusive_probes", [])):
            return False
        return True

    def _business_failures_cleared(
        self,
        recovery_group: str,
        services: Sequence[Mapping[str, Any]],
        results: Sequence[Mapping[str, Any]],
    ) -> bool:
        """Require one successful business probe after a business failure or timeout."""
        result_by_service = {
            str(result.get("service_id")): result
            for result in results
            if isinstance(result, Mapping)
        }
        has_business_failure = False
        for path in self.events_dir.glob("incident-*.json"):
            incident = read_json(path, {})
            if not isinstance(incident, dict):
                continue
            if incident.get("recovery_group") != recovery_group:
                continue
            if effective_incident_status(incident) not in AUTO_RECOVERY_ELIGIBLE_STATES:
                continue
            signals = set(incident.get("signals", []))
            business_issue = "business_failed" in signals
            if not business_issue and "probe_execution_error" in signals:
                for observation_key in ("last_observation", "observation"):
                    observation = incident.get(observation_key)
                    if not isinstance(observation, Mapping):
                        continue
                    probe_results = observation.get("probe_results")
                    if not isinstance(probe_results, Mapping):
                        continue
                    detail = probe_results.get("business_probe")
                    if isinstance(detail, Mapping) and (
                        detail.get("outcome") == "unknown"
                        or detail.get("kind") in PERSISTENT_UNKNOWN_KINDS
                    ):
                        business_issue = True
                        break
            if business_issue:
                has_business_failure = True
                break
        if not has_business_failure:
            self.business_recovery_confirmed_services.pop(recovery_group, None)
            return True

        required_services: set[str] = set()
        for service in services:
            if _recovery_group(service) != recovery_group:
                continue
            if _command(service.get("business_probe_command")) is None:
                continue
            service_id = str(
                service.get("service_id") or service.get("container") or "unknown"
            )
            required_services.add(service_id)

        if not required_services:
            self.business_recovery_confirmed_services.pop(recovery_group, None)
            return False

        confirmed_services = self.business_recovery_confirmed_services.setdefault(
            recovery_group, set()
        )
        confirmed_services.intersection_update(required_services)
        for service_id in required_services:
            result = result_by_service.get(service_id)
            observation = result.get("observation") if isinstance(result, Mapping) else None
            probe_results = (
                observation.get("probe_results")
                if isinstance(observation, Mapping)
                else None
            )
            detail = probe_results.get("business_probe") if isinstance(probe_results, Mapping) else None
            if isinstance(detail, Mapping) and detail.get("outcome") == "ok":
                confirmed_services.add(service_id)
        return required_services.issubset(confirmed_services)

    def _mark_group_recovered_observed(
        self,
        recovery_group: str,
        *,
        healthy_rounds: int,
        first_healthy_at: str,
        sequence: int,
        healthy_services: Sequence[str],
    ) -> None:
        if not self.events_dir.exists():
            return
        observed_at = utc_now()
        for path in self.events_dir.glob("incident-*.json"):
            with incident_lock(path) as acquired:
                if not acquired:
                    LOGGER.warning("skip auto recovery update for %s: lock busy", path)
                    continue
                incident = read_json(path, {})
                if not isinstance(incident, dict):
                    continue
                if incident.get("recovery_group") != recovery_group:
                    continue
                if effective_incident_status(incident) not in AUTO_RECOVERY_ELIGIBLE_STATES:
                    continue
                incident["status"] = "recovered_observed"
                incident["monitor_status"] = "recovered_observed"
                incident["auto_recovery"] = {
                "actor": "monitor",
                "reason": "base_probes_healthy",
                "healthy_rounds": healthy_rounds,
                "required_healthy_rounds": AUTO_RECOVERY_HEALTH_CONFIRMATIONS,
                "first_healthy_at": first_healthy_at,
                "observed_at": observed_at,
                "probe_sequence": sequence,
                "healthy_services": list(healthy_services),
                }
                evidence = incident.setdefault("evidence", [])
                if isinstance(evidence, list):
                    evidence.append(
                        {
                            "kind": "monitor_auto_recovery",
                            "service": incident.get("service"),
                            "items": [
                                "base probes healthy for "
                                f"{healthy_rounds} consecutive completed rounds"
                            ],
                            "first_seen_at": first_healthy_at,
                            "last_seen_at": observed_at,
                            "repeat_count": 1,
                        }
                    )
                    if len(evidence) > MAX_INCIDENT_EVIDENCE:
                        del evidence[:-MAX_INCIDENT_EVIDENCE]
                incident["updated_at"] = observed_at
                atomic_write_json(path, incident)
            LOGGER.info(
                "incident automatically marked recovered_observed: %s",
                incident.get("incident_id", path.stem),
            )

    def _observe_auto_recovery(
        self,
        services: Sequence[Mapping[str, Any]],
        results: Sequence[Mapping[str, Any]],
        sequence: int,
    ) -> None:
        result_by_service = {
            str(result.get("service_id")): result
            for result in results
            if isinstance(result, Mapping)
        }
        grouped: dict[str, list[tuple[str, bool]]] = {}
        for service in services:
            service_id = str(
                service.get("service_id") or service.get("container") or "unknown"
            )
            group = _recovery_group(service)
            grouped.setdefault(group, []).append(
                (service_id, self._base_probes_healthy(service, result_by_service.get(service_id)))
            )

        for recovery_group, service_health in grouped.items():
            if not service_health or not all(healthy for _, healthy in service_health):
                self.auto_recovery_health_streaks.pop(recovery_group, None)
                continue
            if not self._business_failures_cleared(recovery_group, services, results):
                self.auto_recovery_health_streaks.pop(recovery_group, None)
                continue
            previous_count, first_healthy_at = self.auto_recovery_health_streaks.get(
                recovery_group, (0, utc_now())
            )
            healthy_rounds = previous_count + 1
            if previous_count == 0:
                first_healthy_at = utc_now()
            self.auto_recovery_health_streaks[recovery_group] = (
                healthy_rounds,
                first_healthy_at,
            )
            if healthy_rounds >= AUTO_RECOVERY_HEALTH_CONFIRMATIONS:
                self._mark_group_recovered_observed(
                    recovery_group,
                    healthy_rounds=healthy_rounds,
                    first_healthy_at=first_healthy_at,
                    sequence=sequence,
                    healthy_services=[service_id for service_id, _ in service_health],
                )

    def probe(
        self,
        service: Mapping[str, Any],
        trigger: Mapping[str, Any] | None,
        *,
        include_business_probe: bool = True,
        suppress_incidents: bool = False,
    ) -> dict[str, Any]:
        observation, evidence = _service_probe(
            self.executor,
            service,
            include_business_probe=include_business_probe,
        )
        observed_signals = _signals(observation)
        preserve_business = (
            not include_business_probe
            and _command(service.get("business_probe_command")) is not None
        )
        if "business_failed" in observed_signals:
            self.business_recovery_confirmed_services.pop(
                _recovery_group(service), None
            )
        signals, confirmation_count, first_failed_at = self.confirm_signals(
            service,
            observed_signals,
            preserve_missing={"business_failed"}
            if preserve_business
            else None,
        )
        if signals and not suppress_incidents:
            self._record_incident(
                service, observation, evidence, trigger, signals, confirmation_count, first_failed_at
            )
        unknown_probes = self._confirm_unknown_probes(
            service,
            observation["probe_results"],
            periodic=trigger is None,
            preserve_missing={"business_probe"} if preserve_business else None,
        )
        if (PROBE_EXECUTION_ERROR in observed_signals or unknown_probes) and not suppress_incidents:
            for name in unknown_probes:
                evidence.append(
                    f"{name}: inconclusive for at least {UNKNOWN_PROBE_CONFIRMATIONS} "
                    "consecutive periodic checks"
                )
            self._record_incident(
                service,
                observation,
                evidence,
                trigger,
                [PROBE_EXECUTION_ERROR],
                max((count for count, _ in unknown_probes.values()), default=1),
                min((first_seen for _, first_seen in unknown_probes.values()), default=None),
            )
        return {
            "service_id": str(
                service.get("service_id") or service.get("container") or "unknown"
            ),
            "signals": sorted(set(observed_signals)),
            "inconclusive_probes": sorted(
                name
                for name, detail in observation.get("probe_results", {}).items()
                if detail.get("outcome") == "unknown"
            ),
            "availability_status": "starting" if suppress_incidents else "online",
            # Keep the latest structured probe facts in monitor-state.json so
            # read-only observers can render the current service state without
            # reading command output or reconstructing a probe round.
            "observation": observation,
        }

    def _record_incident(
        self,
        service: Mapping[str, Any],
        observation: Mapping[str, Any],
        evidence: Sequence[str],
        trigger: Mapping[str, Any] | None,
        signals: list[str],
        confirmation_count: int,
        first_failed_at: str | None,
    ) -> None:
        service_id = str(service.get("service_id") or service.get("container"))
        recovery_group = _recovery_group(service)
        for _ in range(INCIDENT_APPEND_ATTEMPTS):
            if set(signals).issubset(SOFT_SIGNALS):
                dependency_incident = self._processing_dependency_incident(service)
                if dependency_incident is not None:
                    outcome = append_incident_evidence(
                        dependency_incident[0],
                        service,
                        observation,
                        evidence,
                        signals,
                        confirmation_count,
                        first_failed_at,
                        suppressed_by=dependency_incident[1],
                    )
                    if outcome in {APPEND_APPENDED, APPEND_LOCKED}:
                        return
                    continue
            existing = _find_open_incident(
                self.events_dir,
                recovery_group,
                probe_only=signals == [PROBE_EXECUTION_ERROR],
            )
            if existing is None:
                break
            outcome = append_incident_evidence(
                existing,
                service,
                observation,
                evidence,
                signals,
                confirmation_count,
                first_failed_at,
            )
            if outcome in {APPEND_APPENDED, APPEND_LOCKED}:
                return
        incident = build_incident(
            self.manifest,
            service,
            observation,
            evidence,
            signals=signals,
            event=trigger,
            confirmation_count=confirmation_count,
            first_failed_at=first_failed_at,
        )
        path = _incident_path(self.events_dir, incident["incident_id"])
        atomic_write_json(path, incident)
        self.report_queue.put(path)
        LOGGER.warning("incident detected: %s %s", service_id, signals)

    def probe_all(self) -> None:
        services = self.services
        sequence = self.heartbeat_count + 1
        started_at = utc_now()
        started = time.monotonic()
        include_business_probe = (
            self.last_business_probe_started is None
            or started - self.last_business_probe_started
            >= self.business_probe_interval_seconds
        )
        if include_business_probe:
            self.last_business_probe_started = started
        track_state = self.current_status is not None
        previous_completed_round_value = self.state.get(
            "last_completed_probe_round", {}
        )
        previous_completed_round = (
            dict(previous_completed_round_value)
            if isinstance(previous_completed_round_value, Mapping)
            else {}
        )
        current_round_value = self.state.get("probe_round")
        if (
            isinstance(current_round_value, Mapping)
            and current_round_value.get("status") == "completed"
        ):
            previous_completed_round = dict(current_round_value)
        if track_state:
            self.write_state(
                self.current_status,
                heartbeat_count=self.heartbeat_count,
                last_completed_probe_round=previous_completed_round,
                probe_round={
                    "sequence": sequence,
                    "status": "running",
                    "started_at": started_at,
                    "completed_at": None,
                    "duration_ms": None,
                    "service_count": len(services),
                    "problem_services": [],
                    "service_results": [],
                },
            )

        problem_services: list[dict[str, Any]] = []
        service_results: list[dict[str, Any]] = []
        completed_services = 0
        round_status = "completed"
        try:
            for service in services:
                if self.stop_event.is_set():
                    round_status = "interrupted"
                    break
                availability = self._availability_for_service(service)
                if availability["status"] == "scheduled_offline":
                    result = self._availability_result(service, "scheduled_offline")
                else:
                    result = self.probe(
                        service,
                        None,
                        include_business_probe=include_business_probe,
                        suppress_incidents=bool(availability["suppress_incidents"]),
                    )
                    if availability.get("scheduled_offline_pending"):
                        service_id = str(
                            service.get("service_id") or service.get("container") or "unknown"
                        )
                        runtime = self.service_availability.setdefault(service_id, {})
                        if self._scheduled_offline_probe_unhealthy(result):
                            if availability.get("planned_offline_confirmation"):
                                runtime["availability_status"] = "scheduled_offline"
                                runtime["online"] = False
                                runtime["offline_confirmed_at"] = utc_now()
                                result = self._availability_result(service, "scheduled_offline")
                            else:
                                runtime["availability_status"] = "fault"
                                result["availability_status"] = "fault"
                                result["signals"] = sorted(
                                    set(result.get("signals", [])) | {STARTUP_TIMEOUT}
                                )
                                self._record_incident(
                                    service,
                                    result.get("observation", {}),
                                    [
                                        "service did not become healthy before the availability window ended"
                                    ],
                                    None,
                                    result["signals"],
                                    1,
                                    None,
                                )
                        else:
                            runtime["availability_status"] = SCHEDULED_OFFLINE_PENDING
                            runtime["online"] = True
                            runtime["online_at"] = utc_now()
                            result["availability_status"] = "online"
                            result["signals"] = []
                            result["inconclusive_probes"] = []
                    if availability.get("outside_window"):
                        healthy = self._base_probes_healthy(
                            service,
                            result,
                            ignore_business_failures=True,
                        )
                        service_id = str(
                            service.get("service_id") or service.get("container") or "unknown"
                        )
                        runtime = self.service_availability.setdefault(service_id, {})
                        if healthy:
                            runtime["availability_status"] = "online"
                            runtime["online"] = True
                            runtime["online_at"] = utc_now()
                            result["availability_status"] = "online"
                        else:
                            runtime["availability_status"] = "fault"
                            result["availability_status"] = "fault"
                    elif (
                        availability.get("schedule") is not None
                        and not availability.get("scheduled_offline_pending")
                    ):
                        healthy = self._base_probes_healthy(
                            service,
                            result,
                            ignore_business_failures=True,
                        )
                        service_id = str(
                            service.get("service_id") or service.get("container") or "unknown"
                        )
                        runtime = self.service_availability.setdefault(service_id, {})
                        if healthy:
                            runtime["availability_status"] = "online"
                            runtime["online"] = True
                            runtime["online_at"] = utc_now()
                            result["availability_status"] = "online"
                        elif availability.get("online"):
                            runtime["availability_status"] = "fault"
                            result["availability_status"] = "fault"
                        elif availability.get("startup_expired"):
                            runtime["availability_status"] = "fault"
                            result["availability_status"] = "fault"
                            result["signals"] = sorted(
                                set(result.get("signals", [])) | {STARTUP_TIMEOUT}
                            )
                            self._record_incident(
                                service,
                                result.get("observation", {}),
                                [
                                    "service did not become healthy within startup grace period "
                                    f"({availability['schedule']['grace_seconds']} seconds)"
                                ],
                                None,
                                result["signals"],
                                1,
                                None,
                            )
                        else:
                            runtime["availability_status"] = "starting"
                            result["availability_status"] = "starting"
                completed_services += 1
                service_results.append(result)
                if result["signals"] or result["inconclusive_probes"]:
                    problem_services.append(
                        {
                            "service_id": result["service_id"],
                            "signals": result["signals"],
                            "inconclusive_probes": result["inconclusive_probes"],
                        }
                    )
        except Exception:
            round_status = "failed"
            raise
        finally:
            completed_at = utc_now() if round_status == "completed" else None
            if round_status == "completed":
                self.heartbeat_count = sequence
                try:
                    self._observe_auto_recovery(services, service_results, sequence)
                except Exception:
                    LOGGER.exception("automatic recovery observation failed")
            if track_state:
                extra: dict[str, Any] = {
                    "heartbeat_count": self.heartbeat_count,
                    "service_availability": self.service_availability,
                    "probe_round": {
                        "sequence": sequence,
                        "status": round_status,
                        "started_at": started_at,
                        "completed_at": completed_at,
                        "duration_ms": int((time.monotonic() - started) * 1000),
                        "service_count": len(services),
                        "completed_services": completed_services,
                        "problem_services": problem_services,
                        "service_results": service_results,
                    },
                    "last_completed_probe_round": previous_completed_round,
                }
                if completed_at is not None:
                    extra["last_probe_completed_at"] = completed_at
                    extra["last_completed_probe_round"] = dict(extra["probe_round"])
                self.write_state(self.current_status, **extra)

    def _report_loop(self) -> None:
        notify = self.manifest.get("agent_notify", {})
        endpoint = notify.get("endpoint") if isinstance(notify, dict) else None
        if not endpoint:
            LOGGER.warning("agent_notify.endpoint is not configured")
        while not self.stop_event.is_set() or not self.report_queue.empty():
            try:
                path = self.report_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if not endpoint:
                self.report_queue.task_done()
                continue
            payload = read_json(path, {})
            if not isinstance(payload, dict):
                self.report_queue.task_done()
                continue
            if effective_incident_status(payload) in RESOLVED_STATES:
                self.report_queue.task_done()
                continue
            body = {
                "schema_version": 1,
                "deployment_key": self.manifest.get("deployment_key"),
                "incident_id": payload.get("incident_id"),
                "event_path": str(path.relative_to(self.root)).replace(os.sep, "/"),
                "summary": {
                    "service": payload.get("service"),
                    "node": payload.get("node"),
                    "signals": payload.get("signals", []),
                },
            }
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers = {"Content-Type": "application/json"}
            request = urllib.request.Request(
                str(endpoint),
                data=data,
                headers=headers,
                method="POST",
            )
            delivered = False
            for attempt in range(5):
                try:
                    with urllib.request.urlopen(request, timeout=5) as response:
                        delivered = 200 <= response.status < 300
                    if delivered:
                        break
                except (urllib.error.URLError, TimeoutError, OSError) as exc:
                    LOGGER.warning(
                        "Pi notification failed for %s (attempt %d): %s",
                        path,
                        attempt + 1,
                        exc,
                    )
                    if self.stop_event.wait(min(2**attempt, 30)):
                        break
            if not delivered:
                latest = read_json(path, {})
                if isinstance(latest, dict) and effective_incident_status(latest) in RESOLVED_STATES:
                    self.report_queue.task_done()
                    continue
                self.report_queue.put(path)
            self.report_queue.task_done()

    def queue_pending_incidents(self) -> None:
        if not self.events_dir.exists():
            return
        for path in sorted(self.events_dir.glob("incident-*.json")):
            item = read_json(path, {})
            if isinstance(item, dict) and effective_incident_status(item) in {"detected", "processing"}:
                self.report_queue.put(path)

    def run(self) -> int:
        self.write_state("starting")
        self.events_dir.mkdir(parents=True, exist_ok=True)
        self.reporter.start()
        self.queue_pending_incidents()
        self.probe_all()
        self.write_state("running")
        interval = float(
            self.manifest.get("probe_interval_seconds", DEFAULT_PROBE_INTERVAL_SECONDS)
        )
        next_probe_at = time.monotonic() + interval
        try:
            while not self.stop_event.is_set():
                self.stop_event.wait(max(0, next_probe_at - time.monotonic()))
                if time.monotonic() >= next_probe_at and not self.stop_event.is_set():
                    self.probe_all()
                    next_probe_at = time.monotonic() + interval
        finally:
            self.stop_event.set()
            self.reporter.join(timeout=5)
            self.write_state("stopped")
        return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Resident fault monitor and shared incident update entry."
    )
    parser.add_argument("--manifest", type=Path)
    parser.add_argument(
        "--export-dashboard",
        action="store_true",
        help="print one sanitized dashboard snapshot and exit without probing",
    )
    parser.add_argument(
        "--update-incident",
        type=Path,
        dest="update_incident",
        help="update Agent-owned incident fields under the incident lock",
    )
    parser.add_argument(
        "--input",
        type=Path,
        help="JSON update file; reads stdin when omitted",
    )
    args = parser.parse_args()
    if (args.manifest is None) == (args.update_incident is None):
        parser.error("exactly one of --manifest or --update-incident is required")
    if (
        args.update_incident is not None
        and args.input is None
        and (sys.stdin is None or sys.stdin.isatty())
    ):
        parser.error("--update-incident requires JSON on stdin or --input")
    if args.update_incident is not None and args.export_dashboard:
        parser.error("--export-dashboard cannot be used with --update-incident")
    return args


def run_incident_update(incident_path: Path, input_path: Path | None) -> int:
    try:
        raw = (
            input_path.read_text(encoding="utf-8")
            if input_path is not None
            else sys.stdin.read()
        )
        updates = json.loads(raw)
        if not isinstance(updates, dict):
            raise ValueError("incident update payload must be an object")
        updated = update_incident(incident_path, updates)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        LOGGER.error("cannot update incident: %s", exc)
        return 2
    if updated is None:
        LOGGER.error("incident lock busy; retry the update")
        return 3
    print(json.dumps(updated, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("VLLM_MONITOR_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    args = parse_args()
    if args.update_incident is not None:
        return run_incident_update(args.update_incident, args.input)
    monitor = Monitor(args.manifest)
    if args.export_dashboard:
        print(json.dumps(monitor.dashboard_snapshot(), ensure_ascii=False))
        return 0

    def stop(_signum: int, _frame: Any) -> None:
        monitor.stop_event.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    return monitor.run()


if __name__ == "__main__":
    raise SystemExit(main())
