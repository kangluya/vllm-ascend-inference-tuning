#!/usr/bin/env python3
"""Pull sanitized fault-monitor snapshots over SSH into the central collector."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import shlex
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping, Sequence

try:
    from .collector_store import (
        AGENT_STATUSES,
        MONITOR_STATUSES,
        SQLiteCollectorStore,
    )
except ImportError:  # Direct script execution.
    from collector_store import AGENT_STATUSES, MONITOR_STATUSES, SQLiteCollectorStore

LOGGER = logging.getLogger("fault_monitor_ssh_pull")
IDENTIFIER = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
USERNAME = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
MAX_EXPORT_BYTES = 8 * 1024 * 1024
MONITOR_INCIDENT_FIELDS = (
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
    "confirmation_count",
    "first_failed_at",
    "auto_recovery",
    "agent_status",
    "event_version",
    "diagnosis",
    "recovery_plan",
    "recovery",
    "validation",
    "evidence",
)


class PullConfigurationError(ValueError):
    """Raised when the SSH pull configuration is invalid."""


@dataclass(frozen=True)
class Deployment:
    deployment_key: str
    manifest_path: str
    monitor_script_path: str


@dataclass(frozen=True)
class Target:
    target_id: str
    host: str
    port: int
    username: str
    identity_file: Path
    known_hosts_file: Path
    deployments: tuple[Deployment, ...]


@dataclass(frozen=True)
class PullConfiguration:
    poll_interval_seconds: float
    ssh_timeout_seconds: float
    max_parallel_targets: int
    remote_python: str
    targets: tuple[Target, ...]


CommandRunner = Callable[[Sequence[str], float], subprocess.CompletedProcess[str]]


def _required_text(value: Any, field: str) -> str:
    text = str(value or "").strip()
    if not text or "\n" in text or "\r" in text:
        raise PullConfigurationError(f"{field} is required")
    return text


def _identifier(value: Any, field: str) -> str:
    text = _required_text(value, field)
    if not IDENTIFIER.fullmatch(text):
        raise PullConfigurationError(f"invalid {field}")
    return text


def _remote_path(value: Any, field: str) -> str:
    text = _required_text(value, field)
    if not PurePosixPath(text).is_absolute():
        raise PullConfigurationError(f"{field} must be an absolute remote path")
    return text


def _local_file(value: Any, field: str, base: Path) -> Path:
    text = _required_text(value, field)
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = base / path
    path = path.resolve()
    if not path.is_file():
        raise PullConfigurationError(f"{field} does not exist: {path}")
    return path


def load_configuration(path: Path) -> PullConfiguration:
    config_path = path.expanduser().resolve()
    try:
        value = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PullConfigurationError(f"unable to read {config_path}: {exc}") from exc
    if not isinstance(value, Mapping):
        raise PullConfigurationError("configuration must be a JSON object")

    interval = float(value.get("poll_interval_seconds", 30))
    timeout = float(value.get("ssh_timeout_seconds", 15))
    parallel = int(value.get("max_parallel_targets", 4))
    if interval <= 0 or timeout <= 0 or parallel <= 0:
        raise PullConfigurationError("poll interval, timeout, and parallelism must be positive")
    remote_python = _remote_path(
        value.get("remote_python", "/usr/bin/python3"), "remote_python"
    )
    default_script = _remote_path(
        value.get(
            "monitor_script_path", "/data/boom/deployment/vllm_fault_monitor.py"
        ),
        "monitor_script_path",
    )
    raw_targets = value.get("targets")
    if not isinstance(raw_targets, list) or not raw_targets:
        raise PullConfigurationError("targets must be a non-empty array")

    targets: list[Target] = []
    deployment_keys: set[str] = set()
    for index, raw_target in enumerate(raw_targets):
        if not isinstance(raw_target, Mapping):
            raise PullConfigurationError(f"targets[{index}] must be an object")
        prefix = f"targets[{index}]"
        target_id = _identifier(raw_target.get("target_id"), f"{prefix}.target_id")
        host = _required_text(raw_target.get("host"), f"{prefix}.host")
        username = _required_text(raw_target.get("username"), f"{prefix}.username")
        if not USERNAME.fullmatch(username):
            raise PullConfigurationError(f"invalid {prefix}.username")
        port = int(raw_target.get("port", 22))
        if not 1 <= port <= 65535:
            raise PullConfigurationError(f"invalid {prefix}.port")
        identity_file = _local_file(
            raw_target.get("identity_file"), f"{prefix}.identity_file", config_path.parent
        )
        known_hosts_file = _local_file(
            raw_target.get("known_hosts_file"),
            f"{prefix}.known_hosts_file",
            config_path.parent,
        )
        raw_deployments = raw_target.get("deployments")
        if not isinstance(raw_deployments, list) or not raw_deployments:
            raise PullConfigurationError(f"{prefix}.deployments must be non-empty")
        deployments: list[Deployment] = []
        for deployment_index, raw_deployment in enumerate(raw_deployments):
            if not isinstance(raw_deployment, Mapping):
                raise PullConfigurationError(
                    f"{prefix}.deployments[{deployment_index}] must be an object"
                )
            item_prefix = f"{prefix}.deployments[{deployment_index}]"
            deployment_key = _identifier(
                raw_deployment.get("deployment_key"), f"{item_prefix}.deployment_key"
            )
            if deployment_key in deployment_keys:
                raise PullConfigurationError(
                    f"duplicate deployment_key: {deployment_key}"
                )
            deployment_keys.add(deployment_key)
            deployments.append(
                Deployment(
                    deployment_key=deployment_key,
                    manifest_path=_remote_path(
                        raw_deployment.get("manifest_path"),
                        f"{item_prefix}.manifest_path",
                    ),
                    monitor_script_path=_remote_path(
                        raw_deployment.get("monitor_script_path", default_script),
                        f"{item_prefix}.monitor_script_path",
                    ),
                )
            )
        targets.append(
            Target(
                target_id=target_id,
                host=host,
                port=port,
                username=username,
                identity_file=identity_file,
                known_hosts_file=known_hosts_file,
                deployments=tuple(deployments),
            )
        )
    return PullConfiguration(
        poll_interval_seconds=interval,
        ssh_timeout_seconds=timeout,
        max_parallel_targets=parallel,
        remote_python=remote_python,
        targets=tuple(targets),
    )


def _default_runner(
    command: Sequence[str], timeout: float
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(command),
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
    )


def _monitor_incident(value: Mapping[str, Any]) -> dict[str, Any]:
    incident = {
        key: value[key]
        for key in MONITOR_INCIDENT_FIELDS
        if value.get(key) is not None
    }
    status = str(value.get("status") or "")
    monitor_status = str(value.get("monitor_status") or "")
    if monitor_status in MONITOR_STATUSES:
        incident["monitor_status"] = monitor_status
    elif status in MONITOR_STATUSES:
        incident["monitor_status"] = status

    agent_status = str(value.get("agent_status") or "")
    if agent_status in AGENT_STATUSES:
        incident["agent_status"] = agent_status
    elif status in AGENT_STATUSES:
        incident["agent_status"] = status

    return incident


def _monitor_event(
    incident: Mapping[str, Any], target_id: str, observed_at: str
) -> dict[str, Any] | None:
    material = {
        "target_id": target_id,
        "incident": dict(incident),
    }
    digest = hashlib.sha256(
        json.dumps(material, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:40]
    status = str(incident.get("monitor_status") or "")
    if not status:
        return None
    event_type = (
        "recovered_observed" if status == "recovered_observed" else "incident_observed"
    )
    event = {
        "schema_version": 1,
        "event_id": "ssh-" + digest,
        "source": "monitor",
        "actor_id": target_id,
        "transport": "ssh_pull",
        "deployment_key": incident.get("deployment_key"),
        "incident_id": incident.get("incident_id"),
        "event_type": event_type,
        "occurred_at": incident.get("updated_at")
        or incident.get("detected_at")
        or observed_at,
        "summary": (
            "监控进程观察到服务恢复"
            if status == "recovered_observed"
            else "中央服务器通过 SSH 同步故障事件"
        ),
        "status": status,
    }
    for field in (
        "status",
        "service",
        "node",
        "recovery_group",
        "affected_services",
        "signals",
        "auto_recovery",
    ):
        if incident.get(field) is not None:
            event[field] = incident[field]
    return event


class SSHPullCollector:
    def __init__(
        self,
        configuration: PullConfiguration,
        store: SQLiteCollectorStore,
        runner: CommandRunner = _default_runner,
    ) -> None:
        self.configuration = configuration
        self.store = store
        self.runner = runner

    def _command(self, target: Target, deployment: Deployment) -> list[str]:
        remote_command = shlex.join(
            [
                self.configuration.remote_python,
                deployment.monitor_script_path,
                "--manifest",
                deployment.manifest_path,
                "--export-dashboard",
            ]
        )
        return [
            "ssh",
            "-F",
            os.devnull,
            "-o",
            "BatchMode=yes",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "PasswordAuthentication=no",
            "-o",
            "KbdInteractiveAuthentication=no",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            f"UserKnownHostsFile={target.known_hosts_file}",
            "-o",
            f"GlobalKnownHostsFile={os.devnull}",
            "-o",
            f"ConnectTimeout={max(1, int(self.configuration.ssh_timeout_seconds))}",
            "-o",
            "ServerAliveInterval=5",
            "-o",
            "ServerAliveCountMax=2",
            "-o",
            "LogLevel=ERROR",
            "-i",
            str(target.identity_file),
            "-p",
            str(target.port),
            f"{target.username}@{target.host}",
            remote_command,
        ]

    def _ingest(self, target: Target, deployment: Deployment, value: Any) -> None:
        if not isinstance(value, Mapping):
            raise ValueError("remote dashboard export must be an object")
        snapshot = dict(value)
        if snapshot.get("deployment_key") != deployment.deployment_key:
            raise ValueError("remote deployment_key does not match pull configuration")
        raw_incidents = snapshot.get("incidents", [])
        if not isinstance(raw_incidents, list):
            raise ValueError("remote incidents must be an array")
        incidents = [
            _monitor_incident(item)
            for item in raw_incidents
            if isinstance(item, Mapping) and item.get("incident_id")
        ]
        snapshot["incidents"] = incidents
        snapshot["collection_transport"] = "ssh_pull"
        snapshot["collection_target_id"] = target.target_id
        self.store.ingest_snapshot(snapshot)
        observed_at = str(snapshot.get("observed_at") or "")
        for incident in incidents:
            event = _monitor_event(incident, target.target_id, observed_at)
            if event is not None:
                self.store.ingest_event(event)

    def poll_deployment(self, target: Target, deployment: Deployment) -> bool:
        try:
            result = self.runner(
                self._command(target, deployment),
                self.configuration.ssh_timeout_seconds + 5,
            )
            if result.returncode != 0:
                raise RuntimeError(
                    result.stderr.strip()
                    or f"ssh exited with return code {result.returncode}"
                )
            if len(result.stdout.encode("utf-8")) > MAX_EXPORT_BYTES:
                raise RuntimeError("remote dashboard export is too large")
            self._ingest(target, deployment, json.loads(result.stdout))
            self.store.record_collection_success(
                deployment.deployment_key, target.target_id, target.host
            )
            LOGGER.info(
                "collected %s from %s", deployment.deployment_key, target.target_id
            )
            return True
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            self.store.record_collection_failure(
                deployment.deployment_key, target.target_id, target.host, str(exc)
            )
            LOGGER.warning(
                "failed to collect %s from %s: %s",
                deployment.deployment_key,
                target.target_id,
                exc,
            )
            return False

    def poll_target(self, target: Target) -> tuple[int, int]:
        succeeded = sum(
            1 for deployment in target.deployments if self.poll_deployment(target, deployment)
        )
        return succeeded, len(target.deployments)

    def poll_once(self) -> tuple[int, int]:
        succeeded = 0
        total = sum(len(target.deployments) for target in self.configuration.targets)
        with ThreadPoolExecutor(
            max_workers=min(
                self.configuration.max_parallel_targets,
                len(self.configuration.targets),
            )
        ) as executor:
            futures = {
                executor.submit(self.poll_target, target): target
                for target in self.configuration.targets
            }
            for future in as_completed(futures):
                target_succeeded, _ = future.result()
                succeeded += target_succeeded
        return succeeded, total

    def run_forever(self) -> None:
        while True:
            started = time.monotonic()
            succeeded, total = self.poll_once()
            LOGGER.info("SSH collection round completed: %d/%d", succeeded, total)
            elapsed = time.monotonic() - started
            time.sleep(max(0.0, self.configuration.poll_interval_seconds - elapsed))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument(
        "--database", type=Path, default=Path("dashboard-data/collector.db")
    )
    parser.add_argument("--once", action="store_true")
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        configuration = load_configuration(args.config)
    except PullConfigurationError as exc:
        LOGGER.error("invalid SSH pull configuration: %s", exc)
        return 2
    store = SQLiteCollectorStore(args.database)
    collector = SSHPullCollector(configuration, store)
    try:
        if args.once:
            succeeded, total = collector.poll_once()
            return 0 if succeeded == total else 1
        collector.run_forever()
    except KeyboardInterrupt:
        LOGGER.info("SSH pull collector stopped")
        return 0
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
