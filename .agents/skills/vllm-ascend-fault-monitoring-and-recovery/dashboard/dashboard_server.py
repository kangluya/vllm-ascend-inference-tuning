#!/usr/bin/env python3
"""Serve the central collector and read-only fault-monitoring dashboard.

Collector mode accepts sanitized monitor snapshots and incident lifecycle
events into SQLite. Files mode remains available for local/offline inspection.
Neither mode executes probes, recovery actions, or business traffic collection.
"""

from __future__ import annotations

import argparse
import json
import logging
import mimetypes
import os
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import parse_qs, unquote, urlparse

try:
    from .collector_store import SQLiteCollectorStore
except ImportError:  # Direct script execution.
    from collector_store import SQLiteCollectorStore

LOGGER = logging.getLogger("fault_monitor_dashboard")
RESOLVED_STATES = {"recovered", "recovered_degraded", "recovered_observed"}
UNKNOWN_SIGNALS = {"probe_execution_error"}
STATIC_ROOT = Path(__file__).with_name("web")
RECOVERY_DURATION_BUCKETS = (
    ("< 10 分钟", 10 * 60),
    ("10 - 30 分钟", 30 * 60),
    ("30 - 60 分钟", 60 * 60),
    ("1 - 12 小时", 12 * 60 * 60),
    ("12 - 24 小时", 24 * 60 * 60),
    (">= 1 天", None),
)
FAULT_EPISODE_WINDOW_SECONDS = 120


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return default


def _as_dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _as_list(value: Any) -> list[Any]:
    return list(value) if isinstance(value, list) else []


def _text(value: Any, fallback: str = "") -> str:
    if value is None:
        return fallback
    return str(value)


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _age_seconds(value: Any) -> float | None:
    parsed = _parse_time(value)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - parsed).total_seconds())


def _monitor_observed_at(snapshot: Mapping[str, Any]) -> Any:
    """Return the monitor's probe completion time, not collector receipt time."""

    monitor = _as_dict(snapshot.get("monitor"))
    probe_round = _as_dict(snapshot.get("probe_round"))
    return (
        monitor.get("last_probe_completed_at")
        or probe_round.get("completed_at")
        or monitor.get("updated_at")
        or snapshot.get("observed_at")
    )


def _status_label(status: str) -> str:
    return {
        "healthy": "正常",
        "fault": "异常",
        "unknown": "未知",
        "attention": "需关注",
        "no_data": "无数据",
        "recovered_observed": "已观察恢复",
        "recovered": "已恢复",
        "recovered_degraded": "降级恢复",
        "scheduled_offline": "下线",
        "starting": "启动中",
    }.get(status, status or "未知")


def _incident_status(item: Mapping[str, Any]) -> str:
    status = _text(item.get("status"))
    if status in RESOLVED_STATES:
        return status
    signals = {str(signal) for signal in _as_list(item.get("signals"))}
    if signals and signals.issubset(UNKNOWN_SIGNALS):
        return "unknown"
    return "fault"


def _metric_key(item: Mapping[str, Any]) -> tuple[str, str] | None:
    deployment_key = _text(item.get("deployment_key"))
    incident_id = _text(item.get("incident_id"))
    if not deployment_key or not incident_id:
        return None
    return deployment_key, incident_id


def _metric_group_identity(item: Mapping[str, Any]) -> str:
    deployment_key = _text(item.get("deployment_key"))
    # recovery_group describes the recovery unit, so it cannot identify a
    # cluster-wide fault episode when Router/Prefill/Decode use separate groups.
    return f"deployment:{deployment_key}"


def _append_unique(item: dict[str, Any], field: str, value: Any) -> None:
    if value is None or value == "":
        return
    values = item.setdefault(field, [])
    text = str(value)
    if text and text not in values:
        values.append(text)


def _merge_metric_metadata(target: dict[str, Any], value: Mapping[str, Any]) -> None:
    for field in ("service", "node", "recovery_group"):
        text = _text(value.get(field))
        if text and not target.get(field):
            target[field] = text
    for field in ("services", "nodes", "affected_services", "signals"):
        for item in _as_list(value.get(field)):
            _append_unique(target, field, item)
    _append_unique(target, "services", value.get("service"))
    _append_unique(target, "nodes", value.get("node"))


def _metric_records(
    events: list[Mapping[str, Any]],
    incidents: list[Mapping[str, Any]],
) -> dict[tuple[str, str], dict[str, Any]]:
    records: dict[tuple[str, str], dict[str, Any]] = {}

    def _agent_recovery_is_automatic(value: Mapping[str, Any]) -> bool:
        status = _text(value.get("agent_status")) or _text(value.get("status"))
        if status not in {"recovered", "recovered_degraded"}:
            return False
        plan = value.get("recovery_plan")
        return isinstance(plan, Mapping) and plan.get("requires_user_approval") is False

    def add(value: Mapping[str, Any], *, event_type: str = "") -> None:
        key = _metric_key(value)
        timestamp = _metric_time(value)
        if key is None:
            return
        record = records.setdefault(
            key,
            {
                "identity": _metric_group_identity(value),
                "detected": None,
                "recovered": None,
                "monitor_recovered": None,
                "agent_recovered": None,
                "automatic_recovered": None,
                "metadata": {
                    "deployment_key": key[0],
                    "incident_id": key[1],
                    "incident_ids": [key[1]],
                    "services": [],
                    "nodes": [],
                    "affected_services": [],
                    "signals": [],
                },
            },
        )
        _merge_metric_metadata(record["metadata"], value)
        if timestamp is None:
            return
        kind = event_type or _text(value.get("event_type"))
        if kind == "incident_detected":
            current = record["detected"]
            record["detected"] = timestamp if current is None else min(current, timestamp)
        elif kind == "recovered_observed":
            current = record["monitor_recovered"]
            record["monitor_recovered"] = (
                timestamp if current is None else min(current, timestamp)
            )
            current = record["recovered"]
            record["recovered"] = timestamp if current is None else min(current, timestamp)
        elif kind in {"recovered", "recovered_degraded"}:
            current = record["recovered"]
            record["recovered"] = timestamp if current is None else min(current, timestamp)
            current = record["agent_recovered"]
            record["agent_recovered"] = (
                timestamp if current is None else min(current, timestamp)
            )
            if _agent_recovery_is_automatic(value):
                current = record["automatic_recovered"]
                record["automatic_recovered"] = (
                    timestamp if current is None else min(current, timestamp)
                )

    for event in events:
        add(event)
    for incident in incidents:
        add(incident, event_type="incident_detected")
        incident_status = _text(incident.get("status"))
        agent_status = _text(incident.get("agent_status"))
        if incident_status == "recovered_observed":
            add(
                {
                    **incident,
                    "event_type": "recovered_observed",
                    "occurred_at": incident.get("recovered_at")
                    or incident.get("updated_at"),
                }
            )
        completed_agent_status = (
            agent_status if agent_status in {"recovered", "recovered_degraded"}
            else incident_status if incident_status in {"recovered", "recovered_degraded"}
            else ""
        )
        if completed_agent_status:
            add(
                {
                    **incident,
                    "event_type": completed_agent_status,
                    "occurred_at": incident.get("recovered_at")
                    or incident.get("updated_at"),
                }
            )
    return records


def _group_metric_records(records: Mapping[tuple[str, str], Mapping[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for record in records.values():
        if record.get("detected") is None:
            continue
        grouped.setdefault(str(record["identity"]), []).append(dict(record))

    episodes: list[dict[str, Any]] = []
    for identity, values in grouped.items():
        values.sort(key=lambda item: item["detected"])
        identity_episodes: list[dict[str, Any]] = []
        for record in values:
            current = identity_episodes[-1] if identity_episodes else None
            if (
                current is None
                or (record["detected"] - current["last_detected"]).total_seconds()
                > FAULT_EPISODE_WINDOW_SECONDS
            ):
                current = {
                    "identity": identity,
                    "records": [],
                    "last_detected": record["detected"],
                }
                identity_episodes.append(current)
            current["records"].append(record)
            current["last_detected"] = max(current["last_detected"], record["detected"])
        episodes.extend(identity_episodes)

    result: list[dict[str, Any]] = []
    for episode in episodes:
        values = episode["records"]
        first = min(values, key=lambda item: item["detected"])
        metadata = dict(first["metadata"])
        metadata["incident_ids"] = []
        metadata["services"] = []
        metadata["nodes"] = []
        metadata["affected_services"] = []
        metadata["signals"] = []
        for value in values:
            _merge_metric_metadata(metadata, value["metadata"])
            _append_unique(metadata, "incident_ids", value["metadata"].get("incident_id"))
        metadata["incident_count"] = len(values)
        detected = min(value["detected"] for value in values)
        recovery_times = [value["recovered"] for value in values]
        recovered = max(recovery_times) if recovery_times and all(recovery_times) else None
        agent_recovery_times = [value.get("agent_recovered") for value in values]
        agent_recovered = (
            max(agent_recovery_times)
            if agent_recovery_times and all(agent_recovery_times)
            else None
        )
        automatic_recovery_times = [value.get("automatic_recovered") for value in values]
        automatic_recovered = (
            max(automatic_recovery_times)
            if automatic_recovery_times and all(automatic_recovery_times)
            else None
        )
        result.append(
            {
                "metadata": metadata,
                "detected": detected,
                "recovered": recovered,
                "agent_recovered": agent_recovered,
                "automatic_recovered": automatic_recovered,
            }
        )
    return result


def _metric_time(item: Mapping[str, Any]) -> datetime | None:
    value = (
        item.get("occurred_at")
        or item.get("detected_at")
        or item.get("recovered_at")
        or item.get("updated_at")
    )
    parsed = _parse_time(value)
    if parsed is None:
        return None
    return parsed.replace(tzinfo=parsed.tzinfo or timezone.utc).astimezone(timezone.utc)


def _build_fault_metrics(
    events: list[Mapping[str, Any]],
    incidents: list[Mapping[str, Any]],
    *,
    window_days: int = 7,
) -> dict[str, Any]:
    """Build dashboard metrics from incident lifecycle timestamps.

    A deployment can emit many observations for one incident. Metrics therefore
    use the first detection and first recovery timestamp for each incident key,
    rather than counting every monitor update.
    """

    now = datetime.now(timezone.utc)
    first_day = now.date() - timedelta(days=window_days - 1)
    daily = {
        first_day + timedelta(days=index): 0 for index in range(window_days)
    }
    episodes = _group_metric_records(_metric_records(events, incidents))
    detected_in_window = [
        episode
        for episode in episodes
        if first_day <= episode["detected"].date() <= now.date()
    ]
    daily_items: dict[date, list[dict[str, Any]]] = {
        item_date: [] for item_date in daily
    }
    for episode in detected_in_window:
        timestamp = episode["detected"]
        if timestamp.date() in daily:
            daily[timestamp.date()] += 1
            daily_items[timestamp.date()].append(episode["metadata"])

    recovered_in_window = [episode for episode in detected_in_window if episode["recovered"]]
    durations = []
    bucket_counts = {label: 0 for label, _ in RECOVERY_DURATION_BUCKETS}
    for episode in recovered_in_window:
        duration = max(
            0.0,
            (episode["recovered"] - episode["detected"]).total_seconds(),
        )
        durations.append(duration)
        for index, (label, upper_bound) in enumerate(RECOVERY_DURATION_BUCKETS):
            if upper_bound is None or duration < upper_bound:
                bucket_counts[label] += 1
                episode["metadata"]["duration_bucket"] = index
                break

    average = sum(durations) / len(durations) if durations else None
    return {
        "window_days": window_days,
        "total_detected_count": len(detected_in_window),
        "daily_incidents": [
            {
                "date": item_date.isoformat(),
                "count": daily[item_date],
                "incidents": sorted(
                    daily_items[item_date],
                    key=lambda item: (
                        _text(item.get("service")),
                        _text(item.get("node")),
                        _text(item.get("incident_id")),
                    ),
                ),
            }
            for item_date in sorted(daily)
        ],
        "recovery_duration_buckets": [
            {"label": label, "count": bucket_counts[label]}
            for label, _ in RECOVERY_DURATION_BUCKETS
        ],
        "recovered_count": len(recovered_in_window),
        "automatic_recovery_count": sum(
            1 for episode in detected_in_window if episode["automatic_recovered"]
        ),
        "unrecovered_count": max(
            0, len(detected_in_window) - len(recovered_in_window)
        ),
        "recovery_sample_count": len(durations),
        "average_duration_seconds": round(average, 1) if average is not None else None,
        "recovery_duration_basis": "recovered_observed_or_agent_recovery",
    }


def _safe_service_config(service: Mapping[str, Any]) -> dict[str, Any]:
    """Return display fields without exposing executable command arrays."""

    keys = (
        "service_id",
        "role",
        "host",
        "ssh_target",
        "container",
        "deployment_mode",
        "recovery_group",
        "recovery_scope",
        "depends_on",
        "availability_schedule",
    )
    return {key: service[key] for key in keys if key in service}


class DashboardRepository:
    """Load one deployment or all deployments below a configurable root."""

    def __init__(
        self,
        *,
        root: Path | None = None,
        manifest: Path | None = None,
    ) -> None:
        self.root = root.expanduser() if root is not None else None
        self.manifest = manifest.expanduser() if manifest is not None else None

    def manifest_paths(self) -> list[Path]:
        if self.manifest is not None:
            return [self.manifest] if self.manifest.is_file() else []
        if self.root is None or not self.root.exists():
            return []

        candidates: set[Path] = set()
        direct = self.root / "monitor-manifest.json"
        if direct.is_file():
            candidates.add(direct)
        try:
            for path in self.root.rglob("monitor-manifest.json"):
                if path.is_file():
                    candidates.add(path)
        except OSError:
            LOGGER.exception("failed to scan dashboard root: %s", self.root)
        return sorted(candidates, key=lambda path: str(path))

    def _deployment_dir(self, manifest_path: Path, manifest: Mapping[str, Any]) -> Path:
        raw = manifest.get("deployment_dir")
        if not raw:
            return manifest_path.parent
        directory = Path(str(raw)).expanduser()
        if not directory.is_absolute():
            directory = manifest_path.parent / directory
        return directory

    def _read_incidents(self, deployment_dir: Path) -> list[dict[str, Any]]:
        events_dir = deployment_dir / "events"
        if not events_dir.is_dir():
            return []
        items: list[dict[str, Any]] = []
        try:
            paths = events_dir.glob("incident-*.json")
            for path in paths:
                item = read_json(path, {})
                if isinstance(item, dict):
                    item = dict(item)
                    item["_path"] = str(path)
                    item["panel_status"] = _incident_status(item)
                    items.append(item)
        except OSError:
            LOGGER.exception("failed to read incidents from %s", events_dir)
        items.sort(
            key=lambda item: _text(item.get("updated_at") or item.get("detected_at")),
            reverse=True,
        )
        return items

    @staticmethod
    def _active_incidents(incidents: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
        return [
            dict(item)
            for item in incidents
            if _text(item.get("status")) not in RESOLVED_STATES
        ]

    @staticmethod
    def _service_id(service: Mapping[str, Any]) -> str:
        return _text(service.get("service_id") or service.get("container"), "unknown")

    def _service_rows(
        self,
        manifest: Mapping[str, Any],
        state: Mapping[str, Any],
        incidents: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        probe_round = _as_dict(state.get("probe_round"))
        previous_round = _as_dict(state.get("last_completed_probe_round"))
        current_round_completed = probe_round.get("status") == "completed"
        effective_round = probe_round if current_round_completed else previous_round
        recorded_results = {}
        for result in _as_list(effective_round.get("service_results")):
            if isinstance(result, Mapping):
                service_id = _text(result.get("service_id"), "unknown")
                recorded_results[service_id] = dict(result)
        # Compatibility with state files written before service_results existed.
        for result in _as_list(probe_round.get("problem_services")):
            if isinstance(result, Mapping):
                service_id = _text(result.get("service_id"), "unknown")
                recorded_results.setdefault(service_id, dict(result))

        active_incidents = self._active_incidents(incidents)
        monitor_stale = self._monitor_stale(manifest, state)
        probe_completed_at = (
            _as_dict(state.get("probe_round")).get("completed_at")
            or state.get("last_probe_completed_at")
            or state.get("updated_at")
        )
        rows: list[dict[str, Any]] = []
        for configured in _as_list(manifest.get("services")):
            if not isinstance(configured, Mapping):
                continue
            service = dict(configured)
            service_id = self._service_id(service)
            result = recorded_results.get(service_id, {})
            current_signals = [
                str(signal) for signal in _as_list(result.get("signals"))
            ]
            previous_result = next(
                (
                    item
                    for item in _as_list(previous_round.get("service_results"))
                    if isinstance(item, Mapping)
                    and self._service_id(item) == service_id
                ),
                {},
            )
            previous_signals = [
                str(signal) for signal in _as_list(previous_result.get("signals"))
            ]
            has_recorded_probe = bool(result)
            signals_from_previous_round = (
                not current_round_completed
                and not has_recorded_probe
                and bool(previous_signals)
            )
            signals = previous_signals if signals_from_previous_round else current_signals
            inconclusive = [
                str(name) for name in _as_list(result.get("inconclusive_probes"))
            ]
            related_incidents = [
                item
                for item in active_incidents
                if item.get("service") == service_id
                or service_id in _as_list(item.get("affected_services"))
            ]
            has_fault_incident = any(
                item.get("panel_status") == "fault" for item in related_incidents
            )
            has_unknown_incident = any(
                item.get("panel_status") == "unknown" for item in related_incidents
            )
            availability_status = _text(result.get("availability_status"))
            if availability_status == "scheduled_offline":
                status = availability_status
            elif has_fault_incident or any(signals) and not set(signals).issubset(
                UNKNOWN_SIGNALS
            ):
                status = "fault"
            elif availability_status == "fault":
                status = "fault"
            elif availability_status == "starting":
                status = "starting"
            elif has_unknown_incident or inconclusive or signals:
                status = "unknown"
            elif monitor_stale:
                status = "attention"
            elif _text(state.get("status")) in {"running", "starting"}:
                status = "healthy"
            else:
                status = "attention"

            observation = _as_dict(result.get("observation"))
            probe_results = _as_dict(observation.get("probe_results"))
            rows.append(
                {
                    "service_id": service_id,
                    "config": _safe_service_config(service),
                    "availability_status": availability_status or None,
                    "status": status,
                    "status_label": _status_label(status),
                    "signals": signals,
                    "inconclusive_probes": inconclusive,
                    "observation": observation,
                    "probe_results": probe_results,
                    "incidents": related_incidents,
                    "has_recorded_probe": has_recorded_probe,
                    "signals_from_previous_round": signals_from_previous_round,
                    "probe_round_status": probe_round.get("status"),
                    "probe_completed_at": probe_completed_at,
                    "probe_age_seconds": _age_seconds(probe_completed_at),
                }
            )
        return rows

    @staticmethod
    def _monitor_stale(
        manifest: Mapping[str, Any], state: Mapping[str, Any]
    ) -> bool:
        if not state:
            return False
        try:
            interval = float(manifest.get("probe_interval_seconds", 30))
        except (TypeError, ValueError):
            interval = 30.0
        probe_round = _as_dict(state.get("probe_round"))
        observed_at = (
            probe_round.get("completed_at")
            or state.get("last_probe_completed_at")
            or state.get("updated_at")
        )
        age = _age_seconds(observed_at)
        return age is None or age > max(90.0, interval * 3)

    def _snapshot(self, manifest_path: Path) -> dict[str, Any]:
        manifest_value = read_json(manifest_path, {})
        if not isinstance(manifest_value, dict):
            return {
                "deployment_key": manifest_path.parent.name,
                "status": "no_data",
                "status_label": "无数据",
                "error": "monitor-manifest.json is not a JSON object",
                "manifest_path": str(manifest_path),
                "services": [],
                "incidents": [],
            }

        manifest = dict(manifest_value)
        deployment_dir = self._deployment_dir(manifest_path, manifest)
        state_value = read_json(deployment_dir / "monitor-state.json", {})
        state = dict(state_value) if isinstance(state_value, dict) else {}
        incidents = self._read_incidents(deployment_dir)
        active_incidents = self._active_incidents(incidents)
        services = self._service_rows(manifest, state, incidents)
        monitor_stale = self._monitor_stale(manifest, state)

        fault_incidents = [
            item for item in active_incidents if item.get("panel_status") == "fault"
        ]
        unknown_incidents = [
            item for item in active_incidents if item.get("panel_status") == "unknown"
        ]
        if not state:
            status = "no_data"
        elif fault_incidents or any(item["status"] == "fault" for item in services):
            status = "fault"
        elif unknown_incidents or any(item["status"] == "unknown" for item in services):
            status = "unknown"
        elif services and all(item["status"] == "scheduled_offline" for item in services):
            status = "scheduled_offline"
        elif any(item["status"] == "starting" for item in services):
            status = "starting"
        elif monitor_stale:
            status = "attention"
        elif _text(state.get("status")) in {"running", "starting"}:
            status = "healthy"
        else:
            status = "attention"

        monitor_observed_at = (
            _as_dict(state.get("probe_round")).get("completed_at")
            or state.get("last_probe_completed_at")
            or state.get("updated_at")
        )
        monitor_started_at = state.get("monitor_started_at")
        probe_round = _as_dict(state.get("probe_round"))
        return {
            "deployment_key": _text(
                manifest.get("deployment_key"), manifest_path.parent.name
            ),
            "deployment_dir": str(deployment_dir),
            "manifest_path": str(manifest_path),
            "status": status,
            "status_label": _status_label(status),
            "monitor_status": _text(state.get("status"), "no_data"),
            "monitor_started_at": monitor_started_at,
            "monitor_updated_at": monitor_observed_at,
            "heartbeat_age_seconds": _age_seconds(monitor_observed_at),
            "monitor_stale": monitor_stale,
            "heartbeat_count": state.get("heartbeat_count"),
            "probe_round": probe_round,
            "services": services,
            "incidents": incidents,
            "active_incidents": active_incidents,
            "active_fault_count": len(fault_incidents),
            "active_unknown_count": len(unknown_incidents),
            "service_count": len(services),
            "healthy_service_count": sum(
                1 for service in services if service["status"] == "healthy"
            ),
            "unknown_service_count": sum(
                1 for service in services if service["status"] == "unknown"
            ),
            "fault_service_count": sum(
                1 for service in services if service["status"] == "fault"
            ),
            "manifest": {
                "schema_version": manifest.get("schema_version"),
                "deployment_mode": manifest.get("deployment_mode"),
                "probe_interval_seconds": manifest.get("probe_interval_seconds"),
                "business_probe_interval_seconds": manifest.get(
                    "business_probe_interval_seconds"
                ),
            },
        }

    def snapshots(self) -> list[dict[str, Any]]:
        snapshots: list[dict[str, Any]] = []
        for manifest_path in self.manifest_paths():
            try:
                snapshots.append(self._snapshot(manifest_path))
            except OSError:
                LOGGER.exception("failed to load %s", manifest_path)
                snapshots.append(
                    {
                        "deployment_key": manifest_path.parent.name,
                        "status": "no_data",
                        "status_label": "无数据",
                        "error": "unable to read deployment artifacts",
                        "manifest_path": str(manifest_path),
                        "services": [],
                        "incidents": [],
                    }
                )
        snapshots.sort(key=lambda item: item.get("deployment_key", ""))
        return snapshots

    def dashboard(self, *, window_days: int = 7, deployment_key: str = "") -> dict[str, Any]:
        deployments = self.snapshots()
        keys = [item["deployment_key"] for item in deployments]
        if deployment_key:
            deployments = [item for item in deployments if item["deployment_key"] == deployment_key]
        incidents = [
            {
                **item,
                "deployment_key": deployment["deployment_key"],
            }
            for deployment in deployments
            for item in deployment.get("incidents", [])
        ]
        incidents.sort(
            key=lambda item: _text(item.get("updated_at") or item.get("detected_at")),
            reverse=True,
        )
        return {
            "generated_at": utc_now(),
            "source": str(self.root or self.manifest or ""),
            "deployment_keys": keys,
            "scope": "health_and_fault_monitoring",
            "business_traffic_metrics": False,
            "gateway_metrics": False,
            "summary": {
                "deployment_count": len(deployments),
                "healthy_count": sum(
                    1 for item in deployments if item.get("status") == "healthy"
                ),
                "fault_count": sum(
                    1 for item in deployments if item.get("status") == "fault"
                ),
                "unknown_count": sum(
                    1 for item in deployments if item.get("status") == "unknown"
                ),
                "no_data_count": sum(
                    1 for item in deployments if item.get("status") == "no_data"
                ),
                "active_incident_count": sum(
                    len(item.get("active_incidents", [])) for item in deployments
                ),
            },
            "deployments": deployments,
            "incidents": incidents,
            "fault_metrics": _build_fault_metrics([], incidents, window_days=window_days),
        }

    def deployment(self, deployment_key: str) -> dict[str, Any] | None:
        return next(
            (
                item
                for item in self.snapshots()
                if item.get("deployment_key") == deployment_key
            ),
            None,
        )


class CollectorDashboardRepository:
    """Build the dashboard view from snapshots stored by the collector."""

    def __init__(self, store: SQLiteCollectorStore) -> None:
        self.store = store

    @staticmethod
    def _monitor_stale(snapshot: Mapping[str, Any]) -> bool:
        manifest = _as_dict(snapshot.get("manifest"))
        try:
            interval = float(manifest.get("probe_interval_seconds", 30))
        except (TypeError, ValueError):
            interval = 30.0
        age = _age_seconds(_monitor_observed_at(snapshot))
        return age is None or age > max(90.0, interval * 3)

    def _services(
        self,
        snapshot: Mapping[str, Any],
        incidents: list[dict[str, Any]],
        monitor_stale: bool,
    ) -> list[dict[str, Any]]:
        active_incidents = [
            item
            for item in incidents
            if _text(item.get("status")) not in RESOLVED_STATES
        ]
        rows: list[dict[str, Any]] = []
        for value in _as_list(snapshot.get("services")):
            if not isinstance(value, Mapping):
                continue
            item = dict(value)
            config = _as_dict(item.get("config"))
            if not config:
                config = _safe_service_config(item)
            service_id = _text(
                item.get("service_id") or config.get("service_id"), "unknown"
            )
            signals = [str(signal) for signal in _as_list(item.get("signals"))]
            inconclusive = [
                str(name) for name in _as_list(item.get("inconclusive_probes"))
            ]
            related = [
                incident
                for incident in active_incidents
                if incident.get("service") == service_id
                or service_id in _as_list(incident.get("affected_services"))
            ]
            has_fault = any(
                incident.get("panel_status") == "fault" for incident in related
            )
            has_unknown = any(
                incident.get("panel_status") == "unknown" for incident in related
            )
            availability_status = _text(item.get("availability_status"))
            observation = _as_dict(item.get("observation"))
            probe_results = _as_dict(
                item.get("probe_results") or observation.get("probe_results")
            )
            has_recorded_probe = bool(observation or probe_results)
            probe_round = _as_dict(snapshot.get("probe_round"))
            previous_signals = [
                str(signal) for signal in _as_list(item.get("previous_signals"))
            ]
            current_round_completed = probe_round.get("status") == "completed"
            signals_from_previous_round = (
                not current_round_completed
                and not has_recorded_probe
                and bool(previous_signals)
            )
            if signals_from_previous_round:
                signals = previous_signals
            if availability_status == "scheduled_offline":
                status = availability_status
            elif has_fault or signals and not set(signals).issubset(UNKNOWN_SIGNALS):
                status = "fault"
            elif availability_status == "fault":
                status = "fault"
            elif availability_status == "starting":
                status = "starting"
            elif has_unknown or signals or inconclusive:
                status = "unknown"
            elif monitor_stale:
                status = "attention"
            else:
                status = _text(item.get("status"), "healthy")
                if status not in {"healthy", "fault", "unknown", "attention"}:
                    status = "healthy"
            probe_completed_at = (
                probe_round.get("completed_at")
                or _as_dict(snapshot.get("monitor")).get("last_probe_completed_at")
                or _as_dict(snapshot.get("monitor")).get("updated_at")
                or snapshot.get("observed_at")
            )
            rows.append(
                {
                    "service_id": service_id,
                    "config": config,
                    "availability_status": availability_status or None,
                    "status": status,
                    "status_label": _status_label(status),
                    "signals": signals,
                    "inconclusive_probes": inconclusive,
                    "observation": observation,
                    "probe_results": probe_results,
                    "incidents": related,
                    "has_recorded_probe": has_recorded_probe,
                    "signals_from_previous_round": signals_from_previous_round,
                    "probe_round_status": probe_round.get("status"),
                    "probe_completed_at": probe_completed_at,
                    "probe_age_seconds": _age_seconds(probe_completed_at),
                }
            )
        return rows

    def _snapshot(self, value: Mapping[str, Any]) -> dict[str, Any]:
        snapshot = dict(value)
        deployment_key = _text(snapshot.get("deployment_key"), "unknown")
        collection = self.store.collection_target(deployment_key) or {}
        collection_unreachable = collection.get("status") == "unreachable"
        incidents = self.store.incidents(deployment_key)
        for incident in incidents:
            incident["panel_status"] = _incident_status(incident)
        active_incidents = [
            incident
            for incident in incidents
            if _text(incident.get("status")) not in RESOLVED_STATES
        ]
        monitor_stale = self._monitor_stale(snapshot) or collection_unreachable
        services = self._services(snapshot, incidents, monitor_stale)
        fault_incidents = [
            item for item in active_incidents if item.get("panel_status") == "fault"
        ]
        unknown_incidents = [
            item
            for item in active_incidents
            if item.get("panel_status") == "unknown"
        ]
        if fault_incidents or any(item["status"] == "fault" for item in services):
            status = "fault"
        elif unknown_incidents or any(
            item["status"] == "unknown" for item in services
        ):
            status = "unknown"
        elif services and all(item["status"] == "scheduled_offline" for item in services):
            status = "scheduled_offline"
        elif any(item["status"] == "starting" for item in services):
            status = "starting"
        elif monitor_stale:
            status = "attention"
        elif services:
            status = "healthy"
        else:
            status = "no_data"

        monitor = _as_dict(snapshot.get("monitor"))
        manifest = _as_dict(snapshot.get("manifest"))
        probe_round = _as_dict(snapshot.get("probe_round"))
        pending_agent_statuses = [
            _text(item.get("agent_status"))
            for item in incidents
            if item.get("agent_status")
            and _text(item.get("agent_status"))
            not in {"recovered", "recovered_degraded", "failed"}
        ]
        return {
            "deployment_key": deployment_key,
            "deployment_dir": "collector://" + _text(
                snapshot.get("monitor_id"), deployment_key
            ),
            "source_label": _text(snapshot.get("monitor_id"), deployment_key),
            "status": status,
            "status_label": _status_label(status),
            "agent_status": pending_agent_statuses[0] if pending_agent_statuses else "idle",
            "monitor_status": _text(monitor.get("status"), "no_data"),
            "monitor_started_at": monitor.get("monitor_started_at"),
            "monitor_updated_at": _monitor_observed_at(snapshot),
            "heartbeat_age_seconds": _age_seconds(_monitor_observed_at(snapshot)),
            "monitor_stale": monitor_stale,
            "collection": collection,
            "collection_status": collection.get("status") or "push",
            "collection_target_id": collection.get("target_id"),
            "collection_host": collection.get("host"),
            "collection_last_attempt_at": collection.get("last_attempt_at"),
            "collection_last_success_at": collection.get("last_success_at"),
            "collection_consecutive_failures": collection.get(
                "consecutive_failures", 0
            ),
            "collection_last_error": collection.get("last_error"),
            "heartbeat_count": monitor.get("heartbeat_count"),
            "probe_round": probe_round,
            "services": services,
            "incidents": incidents,
            "active_incidents": active_incidents,
            "active_fault_count": len(fault_incidents),
            "active_unknown_count": len(unknown_incidents),
            "service_count": len(services),
            "healthy_service_count": sum(
                1 for service in services if service["status"] == "healthy"
            ),
            "unknown_service_count": sum(
                1 for service in services if service["status"] == "unknown"
            ),
            "fault_service_count": sum(
                1 for service in services if service["status"] == "fault"
            ),
            "manifest": manifest,
        }

    def snapshots(self) -> list[dict[str, Any]]:
        values = self.store.snapshots()
        known = {_text(item.get("deployment_key")) for item in values}
        for collection in self.store.collection_targets():
            deployment_key = _text(collection.get("deployment_key"))
            if deployment_key in known:
                continue
            values.append(
                {
                    "deployment_key": deployment_key,
                    "monitor_id": collection.get("target_id"),
                    "collection_transport": "ssh_pull",
                    "manifest": {},
                    "monitor": {},
                    "services": [],
                    "incidents": [],
                    "_received_at": collection.get("last_success_at"),
                }
            )
        snapshots = [self._snapshot(item) for item in values]
        snapshots.sort(key=lambda item: _text(item.get("deployment_key")))
        return snapshots

    def dashboard(self, *, window_days: int = 7, deployment_key: str = "") -> dict[str, Any]:
        deployments = self.snapshots()
        # Incident notifications can arrive before the first snapshot.
        incidents = self.store.incidents()
        keys = sorted({item["deployment_key"] for item in deployments + incidents})
        if deployment_key:
            deployments = [item for item in deployments if item["deployment_key"] == deployment_key]
            incidents = [item for item in incidents if item["deployment_key"] == deployment_key]
        incident_events = self.store.incident_events(deployment_key or None)
        # Share the first timestamp of each recorded phase with the list view.
        # Keep full event payloads on the detail endpoint, not in every poll.
        phases: dict[tuple[str, str], dict[str, datetime]] = {}
        for event in incident_events:
            key = _metric_key(event)
            phase = event.get("status")
            when = _metric_time(event)
            if key and phase and when:
                times = phases.setdefault(key, {})
                times[phase] = min(when, times.get(phase, when))
        for incident in incidents:
            incident["panel_status"] = _incident_status(incident)
            key = _metric_key(incident)
            if key is not None and key in phases:
                incident["phase_times"] = {
                    phase: when.isoformat() for phase, when in phases[key].items()
                }
        incidents.sort(
            key=lambda item: _text(item.get("updated_at") or item.get("detected_at")),
            reverse=True,
        )
        return {
            "generated_at": utc_now(),
            "source": "central_collector",
            "deployment_keys": keys,
            "scope": "health_and_fault_monitoring",
            "business_traffic_metrics": False,
            "gateway_metrics": False,
            "summary": {
                "deployment_count": len(deployments),
                "healthy_count": sum(
                    1 for item in deployments if item.get("status") == "healthy"
                ),
                "fault_count": sum(
                    1 for item in deployments if item.get("status") == "fault"
                ),
                "unknown_count": sum(
                    1 for item in deployments if item.get("status") == "unknown"
                ),
                "no_data_count": sum(
                    1 for item in deployments if item.get("status") == "no_data"
                ),
                "attention_count": sum(
                    1 for item in deployments if item.get("status") == "attention"
                ),
                "collection_unreachable_count": sum(
                    1
                    for item in deployments
                    if item.get("collection_status") == "unreachable"
                ),
                "active_incident_count": sum(
                    item.get("status") not in RESOLVED_STATES for item in incidents
                ),
            },
            "deployments": deployments,
            "incidents": incidents,
            "fault_metrics": _build_fault_metrics(incident_events, incidents, window_days=window_days),
        }

    def deployment(self, deployment_key: str) -> dict[str, Any] | None:
        return next(
            (
                item
                for item in self.snapshots()
                if item.get("deployment_key") == deployment_key
            ),
            None,
        )

    def incident(
        self, deployment_key: str, incident_id: str
    ) -> dict[str, Any] | None:
        value = self.store.incident(deployment_key, incident_id)
        if value is not None:
            value["panel_status"] = _incident_status(value)
        return value


def _json_bytes(payload: Any) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def make_handler(
    repository: Any,
) -> type[BaseHTTPRequestHandler]:
    class DashboardHandler(BaseHTTPRequestHandler):
        server_version = "FaultMonitorDashboard/2.0"

        def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status: int, payload: Any) -> None:
            self._send_bytes(status, _json_bytes(payload), "application/json; charset=utf-8")

        def _serve_static(self, relative_path: str) -> None:
            requested = (STATIC_ROOT / relative_path).resolve()
            try:
                requested.relative_to(STATIC_ROOT.resolve())
            except ValueError:
                self._send_json(404, {"error": "not_found"})
                return
            if not requested.is_file():
                self._send_json(404, {"error": "not_found"})
                return
            content_type = mimetypes.guess_type(str(requested))[0] or "application/octet-stream"
            if content_type.startswith("text/") or content_type == "application/javascript":
                content_type += "; charset=utf-8"
            self._send_bytes(200, requested.read_bytes(), content_type)

        def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            if path == "/healthz":
                self._send_json(200, {"status": "ok", "generated_at": utc_now()})
                return
            if path == "/api/dashboard":
                query = parse_qs(parsed.query)
                days = query.get("window_days", ["7"])[0]
                if days not in {"7", "14", "30"}:
                    self._send_json(400, {"error": "invalid_window_days"})
                    return
                self._send_json(
                    200,
                    repository.dashboard(
                        window_days=int(days),
                        deployment_key=query.get("deployment_key", [""])[0],
                    ),
                )
                return
            if path.startswith("/api/deployments/"):
                key = path.removeprefix("/api/deployments/")
                deployment = repository.deployment(key)
                if deployment is None:
                    self._send_json(404, {"error": "deployment_not_found"})
                else:
                    self._send_json(200, deployment)
                return
            if path.startswith("/api/v1/incidents/") and hasattr(
                repository, "incident"
            ):
                parts = path.removeprefix("/api/v1/incidents/").split("/", 1)
                if len(parts) != 2:
                    self._send_json(404, {"error": "incident_not_found"})
                    return
                incident = repository.incident(parts[0], parts[1])
                if incident is None:
                    self._send_json(404, {"error": "incident_not_found"})
                else:
                    self._send_json(200, incident)
                return
            if path == "/" or path == "/index.html":
                self._serve_static("index.html")
                return
            if path == "/favicon.ico":
                self._send_bytes(204, b"", "image/x-icon")
                return
            if path.startswith("/static/"):
                self._serve_static(path.removeprefix("/static/"))
                return
            self._send_json(404, {"error": "not_found"})

        def log_message(self, format: str, *args: Any) -> None:
            LOGGER.info("%s - %s", self.address_string(), format % args)

    return DashboardHandler


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source",
        choices=("collector", "files"),
        default="collector",
        help="collector uses SQLite ingest data; files scans local deployment artifacts",
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument(
        "--root",
        type=Path,
        help="root containing deployment directories in files mode",
    )
    source.add_argument(
        "--manifest",
        type=Path,
        help="read one explicit monitor-manifest.json instead of scanning --root",
    )
    parser.add_argument(
        "--database",
        type=Path,
        default=Path("dashboard-data/collector.db"),
        help="SQLite database used in collector mode",
    )
    parser.add_argument("--bind", default="127.0.0.1", help="listen address")
    parser.add_argument("--port", type=int, default=8787, help="listen port")
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    store: SQLiteCollectorStore | None = None
    if args.source == "collector":
        store = SQLiteCollectorStore(args.database)
        repository: Any = CollectorDashboardRepository(store)
    else:
        root = args.root or Path("/data/boom/deployment")
        repository = DashboardRepository(
            root=None if args.manifest else root,
            manifest=args.manifest,
        )
    server = ThreadingHTTPServer(
        (args.bind, args.port),
        make_handler(repository),
    )
    LOGGER.info("fault monitor dashboard listening on http://%s:%s", args.bind, args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        LOGGER.info("dashboard stopped")
    finally:
        server.server_close()
        if store is not None:
            store.close()


if __name__ == "__main__":
    main()
