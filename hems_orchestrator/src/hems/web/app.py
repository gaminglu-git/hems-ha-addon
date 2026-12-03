"""FastAPI App-Factory: Ingress-UI und REST-API (docs/08, Patch-Spec §4).

WICHTIG: Serverseitig werden alle Routen mit führendem Slash deklariert.
Das Verbot absoluter Pfade gilt ausschließlich für das Frontend (index.html),
damit relative fetches sowohl lokal als auch hinter
``/api/hassio_ingress/<token>/`` funktionieren. Bitte nicht "korrigieren".
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict
from starlette.background import BackgroundTask

from hems.config import AppConfig, OperatingMode
from hems.control.device_registry import ControllableDevice, DeviceRegistry
from hems.control.scheduler import ControlScheduler
from hems.forecast.appliance_forecaster import ForecastManager, SystemForecastReport
from hems.forecast.pattern_learner import LearnedPattern
from hems.forecast.washdata_adapter import discover_washdata_appliances
from hems.forecast_ml.manager import ForecastMLManager
from hems.io.ha_core_client import HaCoreClient
from hems.logging.sqlite_store import SqliteAuditStore

logger = logging.getLogger(__name__)

_STATIC_DIR = Path(__file__).resolve().parent / "static"
_ALLOWED_INGRESS_HOSTS = frozenset({"172.30.32.2", "127.0.0.1", "::1", "testclient"})

# Wird im Dashboard angezeigt, damit sofort erkennbar ist, welche Add-on-Version
# wirklich läuft (diagnostisch bei Update-/Cache-Problemen).
ADDON_VERSION = "0.2.5"


class ModeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: OperatingMode


class DryRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dry_run: bool


class EnabledRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


def create_app(
    config: AppConfig,
    scheduler: ControlScheduler,
    device_registry: DeviceRegistry,
    ha_client: HaCoreClient,
    sqlite_store: SqliteAuditStore,
    forecast_manager: ForecastManager,
    forecast_ml: ForecastMLManager | None = None,
) -> FastAPI:
    """Erzeugt die testbare FastAPI-App (Uvicorn startet ausschließlich in main.py)."""
    app = FastAPI(title="HEMS Orchestrator", docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def ingress_only_guard(request: Request, call_next: Any) -> Any:
        if config.ingress_only:
            host = request.client.host if request.client is not None else ""
            if host not in _ALLOWED_INGRESS_HOSTS:
                logger.warning("Rejecting web request from host %s", host)
                return JSONResponse(status_code=403, content={"detail": "Forbidden"})
        return await call_next(request)

    @app.get("/")
    async def index() -> FileResponse:
        # Kein Browser-/Ingress-Cache: nach einem Add-on-Update soll der Client
        # immer die neue index.html laden statt eine veraltete Version zu zeigen.
        return FileResponse(
            _STATIC_DIR / "index.html",
            media_type="text/html",
            headers={"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache"},
        )

    @app.get("/api/dashboard")
    async def dashboard() -> dict[str, Any]:
        state = scheduler.live_state
        devices = await device_registry.list_devices()
        states = await ha_client.get_states()
        patterns = await sqlite_store.list_patterns()
        washdata = discover_washdata_appliances(states)
        last = scheduler.last_decision
        return {
            "version": ADDON_VERSION,
            "operating_mode": state.operating_mode.value,
            "dry_run": state.dry_run,
            "live_state": state.inputs.model_dump(mode="json") if state.inputs else None,
            "last_decision": last.model_dump(mode="json") if last is not None else None,
            "active_devices": sum(1 for device in devices if device.enabled),
            "washdata_devices": [status.model_dump(mode="json") for status in washdata],
            "learned_pattern_count": len(patterns),
        }

    @app.post("/api/control/mode")
    async def set_mode(request: ModeRequest) -> dict[str, str]:
        scheduler.set_operating_mode(request.mode)
        logger.info("Operating mode switched to %s via API", request.mode.value)
        return {"status": "ok", "mode": request.mode.value}

    @app.post("/api/control/dry_run")
    async def set_dry_run(request: DryRunRequest) -> dict[str, Any]:
        scheduler.set_dry_run(request.dry_run)
        if request.dry_run:
            logger.info("Shadow-Mode (dry_run=True) activated via API")
        else:
            logger.warning("Shadow-Mode DEACTIVATED via API - real actuators may be commanded")
        return {"status": "ok", "dry_run": request.dry_run}

    @app.get("/api/devices")
    async def list_devices() -> list[ControllableDevice]:
        return await device_registry.list_devices()

    @app.post("/api/devices", status_code=201)
    async def create_device(device: ControllableDevice) -> ControllableDevice:
        return await device_registry.upsert_device(device)

    @app.put("/api/devices/{device_id}")
    async def update_device(device_id: str, device: ControllableDevice) -> ControllableDevice:
        if device.device_id != device_id:
            return JSONResponse(  # type: ignore[return-value]
                status_code=400,
                content={"detail": "device_id in body does not match path"},
            )
        return await device_registry.upsert_device(device)

    @app.patch("/api/devices/{device_id}/enabled")
    async def set_device_enabled(device_id: str, request: EnabledRequest) -> ControllableDevice:
        try:
            return await device_registry.set_enabled(device_id, request.enabled)
        except KeyError:
            return JSONResponse(  # type: ignore[return-value]
                status_code=404, content={"detail": "device not found"}
            )

    @app.delete("/api/devices/{device_id}")
    async def delete_device(device_id: str) -> dict[str, str]:
        if not await device_registry.delete_device(device_id):
            return JSONResponse(  # type: ignore[return-value]
                status_code=404, content={"detail": "device not found"}
            )
        return {"status": "ok"}

    @app.get("/api/ha/status")
    async def ha_status() -> dict[str, Any]:
        if hasattr(ha_client, "get_connection_status"):
            status = await ha_client.get_connection_status()
            return status.model_dump(mode="json")
        states = await ha_client.get_states()
        counts: dict[str, int] = {}
        for s in states:
            counts[s.domain] = counts.get(s.domain, 0) + 1
        return {
            "connected": True,
            "auth_ok": True,
            "token_source": "ha_token",
            "entity_count": len(states),
            "domain_counts": counts,
            "last_error": None,
        }

    @app.get("/api/ha/entities")
    async def ha_entities(domain: str | None = None) -> list[dict[str, Any]]:
        states = await ha_client.get_states()
        if domain:
            domains = {item.strip() for item in domain.split(",") if item.strip()}
            states = [state for state in states if state.domain in domains]
        return [state.model_dump(mode="json") for state in states]

    @app.get("/api/integrations/washdata")
    async def washdata_devices() -> list[dict[str, Any]]:
        statuses = discover_washdata_appliances(await ha_client.get_states())
        return [status.model_dump(mode="json") for status in statuses]

    @app.post("/api/integrations/washdata/sync")
    async def sync_washdata() -> dict[str, Any]:
        imported = await device_registry.sync_washdata_devices(await ha_client.get_states())
        return {"status": "ok", "imported_count": len(imported)}

    @app.get("/api/patterns")
    async def list_patterns() -> list[LearnedPattern]:
        return await sqlite_store.list_patterns()

    @app.post("/api/patterns/retrain")
    async def retrain_patterns() -> dict[str, Any]:
        count = await forecast_manager.retrain_patterns()
        return {"status": "ok", "patterns_found": count}

    @app.get("/api/forecasts")
    async def forecasts() -> SystemForecastReport:
        report = forecast_manager.get_report()
        if report is None:
            report = await forecast_manager.refresh()
        return report

    @app.get("/api/ml/status")
    async def ml_status() -> dict[str, Any]:
        if forecast_ml is None or not forecast_ml.enabled:
            return {"enabled": False, "entities": []}
        results = forecast_ml.get_results()
        return {
            "enabled": True,
            "entities": [
                {
                    "entity_id": res.entity_id,
                    "device_class": res.device_class.value,
                    "model_type": res.model_type,
                    "mae": round(res.mae, 2),
                    "rmse": round(res.rmse, 2),
                    "history_days": round(res.history_days, 1),
                    "last_trained": res.last_trained,
                    "slot_count": len(res.points),
                }
                for res in results
            ],
        }

    @app.get("/api/ml/export")
    async def ml_export() -> JSONResponse:
        if forecast_ml is None or not forecast_ml.enabled:
            return JSONResponse(
                status_code=404,
                content={"detail": "forecast_ml is disabled"},
            )
        report = forecast_ml.get_report()
        payload = {
            "enabled": True,
            "results": [res.model_dump(mode="json") for res in forecast_ml.get_results()],
            "aggregation": report.model_dump(mode="json") if report is not None else None,
        }
        return JSONResponse(
            content=payload,
            headers={"Content-Disposition": 'attachment; filename="hems_ml_report.json"'},
        )

    @app.post("/api/ml/retrain")
    async def ml_retrain() -> dict[str, Any]:
        if forecast_ml is None or not forecast_ml.enabled:
            return JSONResponse(  # type: ignore[return-value]
                status_code=404,
                content={"detail": "forecast_ml is disabled"},
            )
        report = await forecast_ml.forecast_cycle(train=True)
        results = forecast_ml.get_results()
        slot_count = (
            len(report.total_consumption_forecast.points)
            if report is not None
            else (len(results[0].points) if results else 0)
        )
        return {
            "status": "ok",
            "trained_entities": len(results),
            "slot_count": slot_count,
        }

    @app.get("/api/audit")
    async def list_audit(
        limit: int = Query(default=25, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        only_14a: bool = Query(default=False),
    ) -> dict[str, Any]:
        items, total = await sqlite_store.list_decisions(
            limit=limit, offset=offset, only_14a=only_14a
        )
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    @app.get("/api/audit/export/jsonl")
    async def export_audit_jsonl() -> FileResponse:
        jsonl_path = config.data_dir / "logs" / "decision_trace.jsonl"
        if not jsonl_path.exists():
            return JSONResponse(  # type: ignore[return-value]
                status_code=404,
                content={"detail": "decision_trace.jsonl not found"},
            )
        return FileResponse(
            jsonl_path,
            media_type="application/x-ndjson",
            filename="decision_trace.jsonl",
        )

    @app.get("/api/audit/export/db")
    async def export_audit_db() -> FileResponse:
        db_path = sqlite_store.db_path
        if not db_path.exists():
            return JSONResponse(  # type: ignore[return-value]
                status_code=404,
                content={"detail": "hems_audit.db not found"},
            )
        tmp_path = await asyncio.to_thread(_snapshot_sqlite_to_tmp, db_path)
        return FileResponse(
            tmp_path,
            media_type="application/vnd.sqlite3",
            filename="hems_audit.db",
            background=BackgroundTask(_safe_unlink, tmp_path),
        )

    return app


def _snapshot_sqlite_to_tmp(src_path: Path) -> Path:
    """Erstellt einen konsistenten WAL-Snapshot unter /tmp für den Download."""
    fd, raw_name = tempfile.mkstemp(prefix="hems_audit_", suffix=".db", dir="/tmp")
    os.close(fd)
    dst_path = Path(raw_name)
    with sqlite3.connect(src_path) as src_conn, sqlite3.connect(dst_path) as dst_conn:
        src_conn.backup(dst_conn)
    return dst_path


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Failed to remove temporary audit export %s: %s", path, exc)
