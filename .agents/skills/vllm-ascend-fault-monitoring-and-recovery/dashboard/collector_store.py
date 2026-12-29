"""SQLite persistence for the central fault-monitor dashboard collector."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

IDENTIFIER = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
MONITOR_STATUSES = {
    "detected",
    "recovered_observed",
}
AGENT_STATUSES = {
    "processing",
    "waiting_for_user",
    "failed",
    "recovered",
    "recovered_degraded",
}


class CollectorValidationError(ValueError):
    """Raised when an ingest payload violates the collector contract."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_event_time(value: Any) -> datetime | None:
    """Parse an event timestamp and normalize it to UTC for comparisons."""

    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _json(value: Mapping[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _identifier(value: Any, field: str) -> str:
    text = str(value or "")
    if not IDENTIFIER.fullmatch(text):
        raise CollectorValidationError(f"invalid {field}")
    return text


def _mapping(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise CollectorValidationError(f"{field} must be an object")
    return dict(value)


def _event_key(payload: Mapping[str, Any]) -> str:
    explicit = payload.get("event_id")
    if explicit:
        return _identifier(explicit, "event_id")
    digest = hashlib.sha256(_json(payload).encode("utf-8")).hexdigest()
    return "event-" + digest


def _list_value(value: Any) -> list[Any]:
    if value is None:
        return []
    return list(value) if isinstance(value, list) else [value]


def _string_list(value: Any, field: str) -> None:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise CollectorValidationError(f"{field} must be an array of strings")


def _validate_diagnosis(value: Any) -> None:
    diagnosis = _mapping(value, "diagnosis")
    for field in ("summary", "root_cause_category", "root_cause"):
        if not isinstance(diagnosis.get(field), str) or not diagnosis[field].strip():
            raise CollectorValidationError(f"diagnosis.{field} is required")
    _string_list(diagnosis.get("evidence"), "diagnosis.evidence")
    for field in ("uncertainties", "excluded_hypotheses"):
        if field in diagnosis:
            _string_list(diagnosis[field], f"diagnosis.{field}")


def _validate_recovery_plan(value: Any) -> None:
    plan = _mapping(value, "recovery_plan")
    if not isinstance(plan.get("strategy"), str) or not plan["strategy"].strip():
        raise CollectorValidationError("recovery_plan.strategy is required")
    if not isinstance(plan.get("requires_user_approval"), bool):
        raise CollectorValidationError(
            "recovery_plan.requires_user_approval is required"
        )
    steps = plan.get("steps")
    if not isinstance(steps, list):
        raise CollectorValidationError("recovery_plan.steps must be an array")
    for index, value in enumerate(steps):
        step = _mapping(value, f"recovery_plan.steps[{index}]")
        for field in ("title", "status"):
            if not isinstance(step.get(field), str) or not step[field].strip():
                raise CollectorValidationError(
                    f"recovery_plan.steps[{index}].{field} is required"
                )


def _monitor_observation_signature(payload: Mapping[str, Any]) -> str | None:
    if (
        payload.get("source") != "monitor"
        or payload.get("event_type") != "incident_observed"
    ):
        return None
    material = {
        "service": payload.get("service"),
        "node": payload.get("node"),
        "recovery_group": payload.get("recovery_group"),
        "affected_services": sorted(
            str(item) for item in _list_value(payload.get("affected_services"))
        ),
        "signals": sorted(
            str(item) for item in _list_value(payload.get("signals"))
        ),
    }
    return hashlib.sha256(_json(material).encode("utf-8")).hexdigest()


def _coalesce_timeline(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for event in events:
        signature = _monitor_observation_signature(event)
        previous = result[-1] if result else None
        if (
            signature is not None
            and previous is not None
            and _monitor_observation_signature(previous) == signature
        ):
            previous["repeat_count"] = int(previous.get("repeat_count") or 1) + 1
            previous["last_occurred_at"] = event.get("occurred_at")
            continue
        item = dict(event)
        if signature is not None:
            item["repeat_count"] = 1
        result.append(item)
    return result


def _newer_or_equal(incoming: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
    incoming_raw = str(
        incoming.get("updated_at")
        or incoming.get("occurred_at")
        or incoming.get("detected_at")
        or ""
    )
    current_raw = str(
        current.get("updated_at")
        or current.get("occurred_at")
        or current.get("detected_at")
        or ""
    )
    current_time = _parse_event_time(current_raw)
    incoming_time = _parse_event_time(incoming_raw)
    if current_time is None:
        return True
    if incoming_time is None:
        return not current_raw or incoming_raw >= current_raw
    return incoming_time >= current_time


def _effective_status(value: Mapping[str, Any]) -> str | None:
    monitor_status = str(value.get("monitor_status") or "")
    if monitor_status == "recovered_observed":
        return monitor_status
    return (
        str(value.get("agent_status") or "")
        or monitor_status
        or str(value.get("status") or "")
        or None
    )


def _incident_update_from_event(
    payload: Mapping[str, Any], current_incident: Mapping[str, Any]
) -> dict[str, Any]:
    """Build the materialized incident update represented by one event."""

    deployment_key = str(payload.get("deployment_key") or "")
    incident_id = str(payload.get("incident_id") or "")
    source = str(payload.get("source") or "")
    event_type = str(payload.get("event_type") or "")
    status = str(payload.get("status") or "") or None
    occurred_at = str(payload.get("occurred_at") or utc_now())
    incoming: dict[str, Any] = {
        "incident_id": incident_id,
        "deployment_key": deployment_key,
        "updated_at": occurred_at,
        "last_event_type": event_type,
        "last_event_source": source,
    }
    for field in (
        "service",
        "node",
        "recovery_group",
        "affected_services",
        "signals",
        "summary",
        "diagnosis",
        "recovery_plan",
        "recovery",
        "validation",
        "evidence",
    ):
        if payload.get(field) is not None:
            incoming[field] = payload[field]
    if source == "monitor" and status is not None:
        incoming["monitor_status"] = status
    if source in {"pi_agent", "user"} and status is not None:
        incoming["agent_status"] = status
    if event_type == "incident_detected" and not current_incident.get("detected_at"):
        incoming["detected_at"] = occurred_at
    elif event_type in {"recovered_observed", "recovered"} and not current_incident.get(
        "recovered_at"
    ):
        incoming["recovered_at"] = occurred_at
    return incoming


def _merge_incident(
    current: Mapping[str, Any],
    incoming: Mapping[str, Any],
    *,
    source: str = "",
) -> dict[str, Any]:
    merged = dict(current)
    incoming_newer = _newer_or_equal(incoming, current)

    if source in {"pi_agent", "user"}:
        if incoming_newer:
            for key, value in incoming.items():
                if value is not None:
                    merged[key] = value
    elif source in {"monitor", "ssh_pull"}:
        if incoming.get("monitor_status") is not None and (
            incoming_newer or merged.get("monitor_status") is None
        ):
            merged["monitor_status"] = incoming["monitor_status"]
        if incoming_newer:
            for key, value in incoming.items():
                if key in {"agent_status", "status"}:
                    continue
                if value is not None:
                    merged[key] = value
        else:
            for key in (
                "detected_at",
                "service",
                "node",
                "recovery_group",
                "affected_services",
                "signals",
                "confirmation_count",
                "first_failed_at",
                "auto_recovery",
            ):
                value = incoming.get(key)
                if value is not None and merged.get(key) is None:
                    merged[key] = value
        if incoming.get("agent_status") is not None and (
            incoming_newer or merged.get("agent_status") is None
        ):
            merged["agent_status"] = incoming["agent_status"]
            for key in ("diagnosis", "recovery_plan", "recovery", "validation", "evidence"):
                if incoming.get(key) is not None:
                    merged[key] = incoming[key]
    else:
        if incoming_newer:
            for key, value in incoming.items():
                if value is not None:
                    merged[key] = value

    effective = _effective_status(merged)
    if effective:
        merged["status"] = effective
    return merged


class SQLiteCollectorStore:
    """Persist latest deployment snapshots and append-only incident events."""

    def __init__(self, path: Path) -> None:
        self.path = path.expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(
            str(self.path), check_same_thread=False, timeout=10
        )
        self._connection.row_factory = sqlite3.Row
        self._materialized_reconciled = False
        with self._lock:
            self._connection.execute("PRAGMA journal_mode=WAL")
            self._connection.execute("PRAGMA foreign_keys=ON")
            self._connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS monitor_snapshots (
                    deployment_key TEXT PRIMARY KEY,
                    sequence INTEGER NOT NULL,
                    observed_at TEXT NOT NULL,
                    received_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS incidents (
                    deployment_key TEXT NOT NULL,
                    incident_id TEXT NOT NULL,
                    status TEXT,
                    updated_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY (deployment_key, incident_id)
                );

                CREATE TABLE IF NOT EXISTS incident_events (
                    event_key TEXT PRIMARY KEY,
                    deployment_key TEXT NOT NULL,
                    incident_id TEXT NOT NULL,
                    event_version INTEGER,
                    source TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    status TEXT,
                    occurred_at TEXT NOT NULL,
                    received_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_incident_events_incident
                    ON incident_events (deployment_key, incident_id, occurred_at);

                CREATE TABLE IF NOT EXISTS availability_events (
                    event_key TEXT PRIMARY KEY,
                    deployment_key TEXT NOT NULL,
                    service_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    previous_status TEXT,
                    occurred_at TEXT NOT NULL,
                    received_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_availability_events_deployment
                    ON availability_events (deployment_key, occurred_at);

                CREATE TABLE IF NOT EXISTS collection_targets (
                    deployment_key TEXT PRIMARY KEY,
                    target_id TEXT NOT NULL,
                    host TEXT NOT NULL,
                    status TEXT NOT NULL,
                    last_attempt_at TEXT NOT NULL,
                    last_success_at TEXT,
                    consecutive_failures INTEGER NOT NULL,
                    last_error TEXT
                );
                """
            )
            self._connection.commit()

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def record_collection_success(
        self, deployment_key: str, target_id: str, host: str
    ) -> dict[str, Any]:
        deployment_key = _identifier(deployment_key, "deployment_key")
        target_id = _identifier(target_id, "target_id")
        now = utc_now()
        with self._lock:
            self._connection.execute(
                """
                INSERT INTO collection_targets (
                    deployment_key, target_id, host, status, last_attempt_at,
                    last_success_at, consecutive_failures, last_error
                ) VALUES (?, ?, ?, 'ok', ?, ?, 0, NULL)
                ON CONFLICT(deployment_key) DO UPDATE SET
                    target_id = excluded.target_id,
                    host = excluded.host,
                    status = 'ok',
                    last_attempt_at = excluded.last_attempt_at,
                    last_success_at = excluded.last_success_at,
                    consecutive_failures = 0,
                    last_error = NULL
                """,
                (deployment_key, target_id, host, now, now),
            )
            self._connection.commit()
        return self.collection_target(deployment_key) or {}

    def record_collection_failure(
        self, deployment_key: str, target_id: str, host: str, error: str
    ) -> dict[str, Any]:
        deployment_key = _identifier(deployment_key, "deployment_key")
        target_id = _identifier(target_id, "target_id")
        now = utc_now()
        message = str(error).strip()[:1000] or "SSH collection failed"
        with self._lock:
            self._connection.execute(
                """
                INSERT INTO collection_targets (
                    deployment_key, target_id, host, status, last_attempt_at,
                    last_success_at, consecutive_failures, last_error
                ) VALUES (?, ?, ?, 'unreachable', ?, NULL, 1, ?)
                ON CONFLICT(deployment_key) DO UPDATE SET
                    target_id = excluded.target_id,
                    host = excluded.host,
                    status = 'unreachable',
                    last_attempt_at = excluded.last_attempt_at,
                    consecutive_failures = collection_targets.consecutive_failures + 1,
                    last_error = excluded.last_error
                """,
                (deployment_key, target_id, host, now, message),
            )
            self._connection.commit()
        return self.collection_target(deployment_key) or {}

    def collection_target(self, deployment_key: str) -> dict[str, Any] | None:
        deployment_key = _identifier(deployment_key, "deployment_key")
        with self._lock:
            row = self._connection.execute(
                """
                SELECT deployment_key, target_id, host, status, last_attempt_at,
                       last_success_at, consecutive_failures, last_error
                FROM collection_targets WHERE deployment_key = ?
                """,
                (deployment_key,),
            ).fetchone()
        return dict(row) if row is not None else None

    def collection_targets(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT deployment_key, target_id, host, status, last_attempt_at,
                       last_success_at, consecutive_failures, last_error
                FROM collection_targets ORDER BY deployment_key
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def _current_incident(
        self, deployment_key: str, incident_id: str
    ) -> dict[str, Any]:
        row = self._connection.execute(
            """
            SELECT payload_json FROM incidents
            WHERE deployment_key = ? AND incident_id = ?
            """,
            (deployment_key, incident_id),
        ).fetchone()
        return json.loads(row["payload_json"]) if row is not None else {}

    def _upsert_incident(
        self,
        deployment_key: str,
        item: Mapping[str, Any],
        *,
        source: str = "",
    ) -> dict[str, Any]:
        incident_id = _identifier(item.get("incident_id"), "incident_id")
        incoming = dict(item)
        incoming["deployment_key"] = deployment_key
        if (
            source in {"monitor", "ssh_pull"}
            and incoming.get("status") in MONITOR_STATUSES
            and not incoming.get("monitor_status")
        ):
            incoming["monitor_status"] = incoming["status"]
        current = self._current_incident(deployment_key, incident_id)
        merged = _merge_incident(current, incoming, source=source)
        updated_at = str(
            merged.get("updated_at")
            or merged.get("occurred_at")
            or merged.get("detected_at")
            or utc_now()
        )
        self._connection.execute(
            """
            INSERT INTO incidents (
                deployment_key, incident_id, status, updated_at, payload_json
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(deployment_key, incident_id) DO UPDATE SET
                status = excluded.status,
                updated_at = excluded.updated_at,
                payload_json = excluded.payload_json
            """,
            (
                deployment_key,
                incident_id,
                merged.get("status"),
                updated_at,
                _json(merged),
            ),
        )
        return merged

    def ingest_snapshot(self, value: Any) -> dict[str, Any]:
        payload = _mapping(value, "snapshot")
        deployment_key = _identifier(payload.get("deployment_key"), "deployment_key")
        sequence = payload.get("sequence")
        if not isinstance(sequence, int) or sequence < 0:
            raise CollectorValidationError("sequence must be a non-negative integer")
        observed_at = str(payload.get("observed_at") or "")
        if not observed_at:
            raise CollectorValidationError("observed_at is required")
        services = payload.get("services", [])
        incidents = payload.get("incidents", [])
        if not isinstance(services, list):
            raise CollectorValidationError("services must be a list")
        if not isinstance(incidents, list):
            raise CollectorValidationError("incidents must be a list")

        received_at = utc_now()
        with self._lock:
            row = self._connection.execute(
                "SELECT sequence FROM monitor_snapshots WHERE deployment_key = ?",
                (deployment_key,),
            ).fetchone()
            current_sequence = int(row["sequence"]) if row is not None else -1
            accepted = sequence >= current_sequence
            if accepted:
                self._connection.execute(
                    """
                    INSERT INTO monitor_snapshots (
                        deployment_key, sequence, observed_at, received_at, payload_json
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(deployment_key) DO UPDATE SET
                        sequence = excluded.sequence,
                        observed_at = excluded.observed_at,
                        received_at = excluded.received_at,
                        payload_json = excluded.payload_json
                    """,
                    (
                        deployment_key,
                        sequence,
                        observed_at,
                        received_at,
                        _json(payload),
                    ),
                )
                for incident in incidents:
                    if isinstance(incident, Mapping) and incident.get("incident_id"):
                        source = (
                            "ssh_pull"
                            if payload.get("collection_transport") == "ssh_pull"
                            else "monitor"
                        )
                        self._upsert_incident(
                            deployment_key, incident, source=source
                        )
                self._connection.commit()
        return {
            "accepted": accepted,
            "status": "stored" if accepted else "stale_snapshot",
            "deployment_key": deployment_key,
            "sequence": sequence,
        }

    def snapshot(self, deployment_key: str) -> dict[str, Any] | None:
        deployment_key = _identifier(deployment_key, "deployment_key")
        with self._lock:
            row = self._connection.execute(
                """
                SELECT payload_json, received_at FROM monitor_snapshots
                WHERE deployment_key = ?
                """,
                (deployment_key,),
            ).fetchone()
        if row is None:
            return None
        payload = json.loads(row["payload_json"])
        payload["_received_at"] = row["received_at"]
        return payload

    def ingest_availability_event(self, value: Any) -> dict[str, Any]:
        payload = _mapping(value, "availability event")
        event_key = _event_key(payload)
        deployment_key = _identifier(payload.get("deployment_key"), "deployment_key")
        service_id = _identifier(payload.get("service_id"), "service_id")
        event_type = _identifier(payload.get("event_type"), "event_type")
        status = str(payload.get("status") or "").strip()
        if not status:
            raise CollectorValidationError("availability event status is required")
        occurred_at = str(payload.get("occurred_at") or utc_now())
        received_at = utc_now()
        with self._lock:
            cursor = self._connection.execute(
                """
                INSERT OR IGNORE INTO availability_events (
                    event_key, deployment_key, service_id, event_type, status,
                    previous_status, occurred_at, received_at, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_key,
                    deployment_key,
                    service_id,
                    event_type,
                    status,
                    payload.get("previous_status"),
                    occurred_at,
                    received_at,
                    _json(payload),
                ),
            )
            self._connection.commit()
        return {
            "accepted": True,
            "status": "duplicate" if cursor.rowcount == 0 else "stored",
            "deployment_key": deployment_key,
            "service_id": service_id,
            "event_key": event_key,
        }

    def availability_events(
        self, deployment_key: str | None = None
    ) -> list[dict[str, Any]]:
        query = "SELECT payload_json FROM availability_events"
        parameters: tuple[Any, ...] = ()
        if deployment_key is not None:
            deployment_key = _identifier(deployment_key, "deployment_key")
            query += " WHERE deployment_key = ?"
            parameters = (deployment_key,)
        query += " ORDER BY occurred_at, received_at"
        with self._lock:
            rows = self._connection.execute(query, parameters).fetchall()
        return [json.loads(row["payload_json"]) for row in rows]

    def ingest_event(self, value: Any) -> dict[str, Any]:
        payload = _mapping(value, "event")
        deployment_key = _identifier(payload.get("deployment_key"), "deployment_key")
        incident_id = _identifier(payload.get("incident_id"), "incident_id")
        source = str(payload.get("source") or "")
        if source not in {"monitor", "pi_agent", "user"}:
            raise CollectorValidationError("invalid source")
        event_type = _identifier(payload.get("event_type"), "event_type")
        status = str(payload.get("status") or "") or None
        if status is not None:
            allowed = MONITOR_STATUSES if source == "monitor" else AGENT_STATUSES
            if status not in allowed:
                raise CollectorValidationError(
                    f"source {source} cannot publish status {status}"
                )
        if payload.get("diagnosis") is not None:
            _validate_diagnosis(payload["diagnosis"])
        if payload.get("recovery_plan") is not None:
            _validate_recovery_plan(payload["recovery_plan"])
        occurred_at = str(payload.get("occurred_at") or utc_now())
        event_version = payload.get("event_version")
        if event_version is not None and (
            not isinstance(event_version, int) or event_version < 0
        ):
            raise CollectorValidationError(
                "event_version must be a non-negative integer"
            )
        key = _event_key(payload)
        received_at = utc_now()

        with self._lock:
            signature = _monitor_observation_signature(payload)
            if signature is not None:
                row = self._connection.execute(
                    """
                    SELECT event_key, payload_json FROM incident_events
                    WHERE deployment_key = ? AND incident_id = ?
                      AND source = 'monitor' AND event_type = 'incident_observed'
                    ORDER BY occurred_at DESC, received_at DESC LIMIT 1
                    """,
                    (deployment_key, incident_id),
                ).fetchone()
                if row is not None and _monitor_observation_signature(
                    json.loads(row["payload_json"])
                ) == signature:
                    return {
                        "accepted": True,
                        "status": "coalesced",
                        "deployment_key": deployment_key,
                        "incident_id": incident_id,
                        "event_key": row["event_key"],
                    }
            if (
                source == "monitor"
                and event_type == "incident_observed"
                and status == "detected"
            ):
                current = self._current_incident(deployment_key, incident_id)
                if (
                    current.get("monitor_status") == "detected"
                    and current.get("signals") == payload.get("signals")
                    and current.get("service") == payload.get("service")
                    and current.get("node") == payload.get("node")
                ):
                    return {
                        "accepted": True,
                        "status": "coalesced",
                        "deployment_key": deployment_key,
                        "incident_id": incident_id,
                        "event_key": key,
                    }
            cursor = self._connection.execute(
                """
                INSERT OR IGNORE INTO incident_events (
                    event_key, deployment_key, incident_id, event_version,
                    source, event_type, status, occurred_at, received_at, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    key,
                    deployment_key,
                    incident_id,
                    event_version,
                    source,
                    event_type,
                    status,
                    occurred_at,
                    received_at,
                    _json(payload),
                ),
            )
            duplicate = cursor.rowcount == 0
            if not duplicate:
                current_incident = self._current_incident(
                    deployment_key, incident_id
                )
                incoming = _incident_update_from_event(payload, current_incident)
                self._upsert_incident(
                    deployment_key, incoming, source=source
                )
                self._connection.commit()
        return {
            "accepted": True,
            "status": "duplicate" if duplicate else "stored",
            "deployment_key": deployment_key,
            "incident_id": incident_id,
            "event_key": key,
        }

    def _reconcile_materialized_incidents(self) -> None:
        """Repair summaries left stale by older timezone-unaware merges."""

        if self._materialized_reconciled:
            return
        with self._lock:
            if self._materialized_reconciled:
                return
            rows = self._connection.execute(
                """
                SELECT deployment_key, incident_id, occurred_at, received_at,
                       payload_json
                FROM incident_events
                ORDER BY received_at
                """
            ).fetchall()
            grouped: dict[tuple[str, str], list[tuple[dict[str, Any], str, str]]] = {}
            for row in rows:
                payload = json.loads(row["payload_json"])
                key = (row["deployment_key"], row["incident_id"])
                grouped.setdefault(key, []).append(
                    (payload, str(row["occurred_at"]), str(row["received_at"]))
                )

            for (deployment_key, incident_id), events in grouped.items():
                events.sort(
                    key=lambda item: (
                        0,
                        _parse_event_time(item[1])
                        if _parse_event_time(item[1]) is not None
                        else datetime.min.replace(tzinfo=timezone.utc),
                        item[2],
                    )
                )
                for payload, _, _ in events:
                    current = self._current_incident(deployment_key, incident_id)
                    incoming = _incident_update_from_event(payload, current)
                    self._upsert_incident(
                        deployment_key,
                        incoming,
                        source=str(payload.get("source") or ""),
                    )
            self._connection.commit()
            self._materialized_reconciled = True

    def snapshots(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT deployment_key, sequence, observed_at, received_at, payload_json
                FROM monitor_snapshots ORDER BY deployment_key
                """
            ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            payload = json.loads(row["payload_json"])
            payload["_received_at"] = row["received_at"]
            items.append(payload)
        return items

    def incidents(self, deployment_key: str | None = None) -> list[dict[str, Any]]:
        self._reconcile_materialized_incidents()
        query = "SELECT payload_json FROM incidents"
        parameters: tuple[Any, ...] = ()
        if deployment_key is not None:
            query += " WHERE deployment_key = ?"
            parameters = (deployment_key,)
        query += " ORDER BY updated_at DESC"
        with self._lock:
            rows = self._connection.execute(query, parameters).fetchall()
        return [json.loads(row["payload_json"]) for row in rows]

    def incident_events(
        self, deployment_key: str | None = None
    ) -> list[dict[str, Any]]:
        query = "SELECT payload_json FROM incident_events"
        parameters: tuple[Any, ...] = ()
        if deployment_key is not None:
            query += " WHERE deployment_key = ?"
            parameters = (deployment_key,)
        query += " ORDER BY occurred_at, received_at"
        with self._lock:
            rows = self._connection.execute(query, parameters).fetchall()
        return [json.loads(row["payload_json"]) for row in rows]

    def incident(
        self, deployment_key: str, incident_id: str
    ) -> dict[str, Any] | None:
        self._reconcile_materialized_incidents()
        deployment_key = _identifier(deployment_key, "deployment_key")
        incident_id = _identifier(incident_id, "incident_id")
        with self._lock:
            current = self._current_incident(deployment_key, incident_id)
            if not current:
                return None
            rows = self._connection.execute(
                """
                SELECT payload_json FROM incident_events
                WHERE deployment_key = ? AND incident_id = ?
                ORDER BY occurred_at, received_at
                """,
                (deployment_key, incident_id),
            ).fetchall()
        current["timeline"] = _coalesce_timeline(
            [json.loads(row["payload_json"]) for row in rows]
        )
        return current
