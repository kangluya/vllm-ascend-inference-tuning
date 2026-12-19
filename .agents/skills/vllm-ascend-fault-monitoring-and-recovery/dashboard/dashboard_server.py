#!/usr/bin/env python3
"""Serve a read-only health dashboard for fault-monitoring deployments.

The dashboard intentionally consumes the existing deployment artifacts instead
of becoming another monitor or recovery controller. It reads monitor-state.json
and incident files, and exposes only health/probe/recovery evidence. It does
not collect real business traffic, gateway metrics, or execute recovery.
"""

from __future__ import annotations

import argparse
import json
import logging
import mimetypes
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import unquote, urlparse

LOGGER = logging.getLogger("fault_monitor_dashboard")
RESOLVED_STATES = {"recovered", "recovered_degraded", "recovered_observed"}
UNKNOWN_SIGNALS = {"probe_execution_error"}
STATIC_ROOT = Path(__file__).with_name("web")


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


def _status_label(status: str) -> str:
    return {
        "healthy": "正常",
        "fault": "故障",
        "unknown": "未知",
        "attention": "需关注",
        "no_data": "无数据",
    }.get(status, status or "未知")


def _incident_status(item: Mapping[str, Any]) -> str:
    if _text(item.get("status")) == "recovered_observed":
        return "recovered_observed"
    signals = {str(signal) for signal in _as_list(item.get("signals"))}
    if signals and signals.issubset(UNKNOWN_SIGNALS):
        return "unknown"
    return "fault"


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
        recorded_results = {}
        for result in _as_list(probe_round.get("service_results")):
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
        rows: list[dict[str, Any]] = []
        for configured in _as_list(manifest.get("services")):
            if not isinstance(configured, Mapping):
                continue
            service = dict(configured)
            service_id = self._service_id(service)
            result = recorded_results.get(service_id, {})
            signals = [str(signal) for signal in _as_list(result.get("signals"))]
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
            if has_fault_incident or any(signals) and not set(signals).issubset(
                UNKNOWN_SIGNALS
            ):
                status = "fault"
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
                    "status": status,
                    "status_label": _status_label(status),
                    "signals": signals,
                    "inconclusive_probes": inconclusive,
                    "observation": observation,
                    "probe_results": probe_results,
                    "incidents": related_incidents,
                    "has_recorded_probe": bool(result),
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
        age = _age_seconds(state.get("updated_at"))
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
        elif monitor_stale:
            status = "attention"
        elif _text(state.get("status")) in {"running", "starting"}:
            status = "healthy"
        else:
            status = "attention"

        heartbeat_age = _age_seconds(state.get("updated_at"))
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
            "monitor_updated_at": state.get("updated_at"),
            "heartbeat_age_seconds": heartbeat_age,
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

    def dashboard(self) -> dict[str, Any]:
        deployments = self.snapshots()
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


def _json_bytes(payload: Any) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def make_handler(repository: DashboardRepository) -> type[BaseHTTPRequestHandler]:
    class DashboardHandler(BaseHTTPRequestHandler):
        server_version = "FaultMonitorDashboard/1.0"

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
                self._send_json(200, repository.dashboard())
                return
            if path.startswith("/api/deployments/"):
                key = path.removeprefix("/api/deployments/")
                deployment = repository.deployment(key)
                if deployment is None:
                    self._send_json(404, {"error": "deployment_not_found"})
                else:
                    self._send_json(200, deployment)
                return
            if path == "/" or path == "/index.html":
                self._serve_static("index.html")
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
    source = parser.add_mutually_exclusive_group()
    source.add_argument(
        "--root",
        type=Path,
        default=Path("/data/boom/deployment"),
        help="root containing deployment directories (default: /data/boom/deployment)",
    )
    source.add_argument(
        "--manifest",
        type=Path,
        help="read one explicit monitor-manifest.json instead of scanning --root",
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
    repository = DashboardRepository(root=None if args.manifest else args.root, manifest=args.manifest)
    server = ThreadingHTTPServer((args.bind, args.port), make_handler(repository))
    LOGGER.info("fault monitor dashboard listening on http://%s:%s", args.bind, args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        LOGGER.info("dashboard stopped")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
