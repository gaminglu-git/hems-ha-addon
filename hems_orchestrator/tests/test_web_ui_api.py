"""Phase-7-Gate: Ingress-Web-UI & REST-API (docs/08)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from hems.config import AppConfig, OperatingMode
from hems.control.device_registry import ControllableDevice, DeviceRegistry
from hems.control.scheduler import ControlScheduler
from hems.forecast.appliance_forecaster import ForecastManager
from hems.forecast.pattern_learner import DayType, LearnedPattern
from hems.io.emhass_client import EmhassClient
from hems.io.ha_core_client import HaCoreClient, HaEntityState, HaHistoryPoint
from hems.io.mqtt_client import LiveState
from hems.logging.sqlite_store import SqliteAuditStore
from hems.web.app import create_app


class _FakeHaClient:
    def __init__(self) -> None:
        self.states = [
            HaEntityState(
                entity_id="sensor.waschmaschine_state",
                state="running",
                last_changed="2024-01-01T10:00:00.000Z",
                friendly_name="Waschmaschine",
                domain="sensor",
            ),
            HaEntityState(
                entity_id="sensor.waschmaschine_time_remaining",
                state="45",
                last_changed="2024-01-01T10:00:00.000Z",
                friendly_name="Restzeit",
                domain="sensor",
            ),
            HaEntityState(
                entity_id="sensor.waschmaschine_program",
                state="Baumwolle 40°C",
                last_changed="2024-01-01T10:00:00.000Z",
                friendly_name="Programm",
                domain="sensor",
                attributes={"power_profile": [800.0] * 8},
            ),
            HaEntityState(
                entity_id="light.wohnzimmer",
                state="on",
                last_changed="2024-01-01T10:00:00.000Z",
                friendly_name="Wohnzimmerlicht",
                domain="light",
            ),
            HaEntityState(
                entity_id="sensor.fridge_power",
                state="150.0",
                last_changed="2024-01-01T10:00:00.000Z",
                friendly_name="Kühlschrank Leistung",
                device_class="power",
                unit_of_measurement="W",
                domain="sensor",
            ),
        ]

    async def get_states(self) -> list[HaEntityState]:
        return self.states

    async def get_history(
        self,
        entity_ids: list[str],
        start_utc: datetime,
        end_utc: datetime | None = None,
    ) -> dict[str, list[HaHistoryPoint]]:
        return {}


class _Env:
    def __init__(
        self,
        config: AppConfig,
        registry: DeviceRegistry,
        store: SqliteAuditStore,
        scheduler: ControlScheduler,
        manager: ForecastManager,
        app: Any,
        client: AsyncClient,
    ) -> None:
        self.config = config
        self.registry = registry
        self.store = store
        self.scheduler = scheduler
        self.manager = manager
        self.app = app
        self.client = client


@pytest.fixture
async def env(tmp_path: Path) -> AsyncIterator[_Env]:
    config = AppConfig(
        data_dir=tmp_path / "data",
        tmp_dir=tmp_path / "tmp",
        dry_run=True,
        ingress_only=True,
    )
    registry = DeviceRegistry(config)
    await registry.initialize()
    store = SqliteAuditStore.from_config(config)
    await store.initialize()
    state = LiveState(config)
    scheduler = ControlScheduler(
        config,
        state,
        cast(Any, None),
        store,
        cast(Any, None),
        EmhassClient(config),
    )
    manager = ForecastManager(config, registry, cast(HaCoreClient, _FakeHaClient()), store)
    registry.set_change_callback(manager.refresh)
    await manager.refresh()
    app = create_app(
        config, scheduler, registry, cast(HaCoreClient, _FakeHaClient()), store, manager
    )
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    try:
        yield _Env(config, registry, store, scheduler, manager, app, client)
    finally:
        await client.aclose()
        await store.close()


# --- C1 & C6: Ingress-Pfadsicherheit & lokale Assets -----------------------------


async def test_index_uses_relative_paths_and_no_external_assets(env: _Env) -> None:
    response = await env.client.get("/")

    assert response.status_code == 200
    assert "<html" in response.text.lower()
    for forbidden in (
        'fetch("/api',
        "fetch('/api",
        '<base href="/">',
        "url(/",
        "http://",
        "https://",
    ):
        assert forbidden not in response.text, forbidden
    assert 'fetch("api/dashboard")' in response.text
    assert "<svg" in response.text


async def test_ingress_only_middleware_rejects_foreign_host(env: _Env) -> None:
    client = AsyncClient(
        transport=ASGITransport(app=env.app, client=("8.8.8.8", 1234)),
        base_url="http://test",
    )
    try:
        response = await client.get("/api/dashboard")
    finally:
        await client.aclose()
    assert response.status_code == 403


# --- C2: Geräte-CRUD ------------------------------------------------------------


async def test_device_crud_over_api(env: _Env) -> None:
    controllable = {
        "device_id": "boiler",
        "name": "Boiler",
        "category": "deferrable_load",
        "is_controllable": True,
        "transport": "mqtt",
        "mqtt_command_topic": "hems/cmd/boiler",
        "min_power_w": 0.0,
        "max_power_w": 2000.0,
        "nominal_power_w": 2000.0,
    }
    monitored = {
        "device_id": "fridge",
        "name": "Kühlschrank",
        "category": "monitored_load",
        "is_controllable": False,
        "control_mode": "none",
        "transport": "none",
        "power_sensor_entity_id": "sensor.fridge_power",
        "min_power_w": 0.0,
        "max_power_w": 300.0,
        "nominal_power_w": 150.0,
    }
    assert (await env.client.post("/api/devices", json=controllable)).status_code == 201
    assert (await env.client.post("/api/devices", json=monitored)).status_code == 201

    devices = (await env.client.get("/api/devices")).json()
    assert {device["device_id"] for device in devices} >= {"boiler", "fridge", "default_wallbox"}

    mismatch = dict(controllable, device_id="other")
    assert (await env.client.put("/api/devices/boiler", json=mismatch)).status_code == 400

    patched = await env.client.patch(
        "/api/devices/boiler/enabled", json={"enabled": False}
    )
    assert patched.status_code == 200
    assert patched.json()["enabled"] is False

    assert (await env.client.delete("/api/devices/boiler")).status_code == 200
    remaining = (await env.client.get("/api/devices")).json()
    assert "boiler" not in {device["device_id"] for device in remaining}
    assert (await env.client.delete("/api/devices/does_not_exist")).status_code == 404
    assert (await env.client.patch(
        "/api/devices/fridge/enabled", json={"enabled": True}
    )).status_code == 200


# --- C3: WashData-Integration ---------------------------------------------------


async def test_washdata_detection_and_sync_over_api(env: _Env) -> None:
    detected = (await env.client.get("/api/integrations/washdata")).json()
    assert len(detected) == 1
    assert detected[0]["slug"] == "waschmaschine"

    first = await env.client.post("/api/integrations/washdata/sync")
    assert first.status_code == 200
    assert first.json() == {"status": "ok", "imported_count": 1}

    second = await env.client.post("/api/integrations/washdata/sync")
    assert second.json()["imported_count"] == 0
    stored = await env.registry.get_device("washdata_waschmaschine")
    assert stored is not None
    assert stored.is_controllable is False


# --- C4: Muster & Prognosen -----------------------------------------------------


async def test_patterns_and_forecasts_over_api(env: _Env) -> None:
    retrain = await env.client.post("/api/patterns/retrain")
    assert retrain.status_code == 200
    assert "patterns_found" in retrain.json()

    pattern = LearnedPattern(
        pattern_id="light.wohnzimmer_weekday_1170",
        entity_id="light.wohnzimmer",
        friendly_name="Wohnzimmerlicht",
        domain="light",
        day_type=DayType.WEEKDAY,
        typical_on_minute=1170,
        typical_off_minute=1350,
        avg_duration_min=180.0,
        std_dev_min=2.0,
        confidence=0.8,
        sample_count=8,
        estimated_power_w=15.0,
        updated_at_utc="2024-01-15T00:00:00.000Z",
    )
    await env.store.replace_patterns([pattern])
    patterns = (await env.client.get("/api/patterns")).json()
    assert any(item["entity_id"] == "light.wohnzimmer" for item in patterns)

    await env.client.post("/api/integrations/washdata/sync")
    forecast = (await env.client.get("/api/forecasts")).json()
    assert len(forecast["aggregated_uncontrollable_w"]) == 96
    assert len(forecast["total_house_predicted_w"]) == 96
    assert all(len(consumer["slots"]) == 96 for consumer in forecast["consumers"])
    assert any(
        consumer["source_integration"] == "washdata" for consumer in forecast["consumers"]
    )


# --- C5: Laufzeitsteuerung ------------------------------------------------------


async def test_control_mode_and_dry_run_reflected_in_dashboard(env: _Env) -> None:
    mode = await env.client.post(
        "/api/control/mode", json={"mode": OperatingMode.A_BASELINE.value}
    )
    assert mode.json() == {"status": "ok", "mode": "A_BASELINE"}
    assert env.config.operating_mode is OperatingMode.A_BASELINE

    dry = await env.client.post("/api/control/dry_run", json={"dry_run": False})
    assert dry.json() == {"status": "ok", "dry_run": False}
    assert env.config.dry_run is False

    dashboard = (await env.client.get("/api/dashboard")).json()
    assert dashboard["operating_mode"] == "A_BASELINE"
    assert dashboard["dry_run"] is False
    assert dashboard["active_devices"] == 3
    assert dashboard["washdata_devices"]


async def test_ha_entity_filter_and_request_validation(env: _Env) -> None:
    all_entities = (await env.client.get("/api/ha/entities")).json()
    lights = (await env.client.get("/api/ha/entities", params={"domain": "light"})).json()
    assert len(lights) == 1
    assert lights[0]["entity_id"] == "light.wohnzimmer"
    assert len(all_entities) > len(lights)

    invalid = await env.client.post("/api/devices", json={"device_id": "bad", "name": "X"})
    assert invalid.status_code == 422


def test_request_models_forbid_extra_fields() -> None:
    from hems.web.app import ModeRequest

    with pytest.raises(ValidationError):
        ModeRequest.model_validate({"mode": "A_BASELINE", "unexpected": "value"})


def test_controllable_device_model_still_strict() -> None:
    with pytest.raises(ValidationError):
        ControllableDevice.model_validate({"device_id": "x", "name": "X"})


async def test_audit_log_pagination_filter_and_exports(env: _Env, tmp_path: Path) -> None:
    import sqlite3

    from hems.logging.jsonl_logger import JsonlLogger
    from hems.models import (
        ControlOutputs,
        DecisionDerivation,
        DecisionTraceRecord,
        HeatpumpSGReadyMode,
        ProposedSetpoints,
        SystemInputs,
        TriggerReason,
    )

    def _rec(idx: int, dso_14a: bool, prio: int) -> DecisionTraceRecord:
        ts = f"2026-11-30T10:0{idx}:00.000Z"
        return DecisionTraceRecord(
            decision_id=f"2026-11-30T10:0{idx}:00Z_000{idx}",
            timestamp_utc=ts,
            mode=OperatingMode.C_GRID_SUPPORTIVE,
            dry_run=not dso_14a,
            trigger=TriggerReason.PERIODIC_1HZ,
            inputs=SystemInputs(
                p_grid_before_w=2000.0,
                p_pv_w=500.0,
                p_house_base_w=400.0,
                soc_battery_pct=50.0,
                soc_ev_pct=30.0,
                ev_connected=True,
                ev_departure_in_min=120.0,
                t_buffer_c=48.0,
                tariff_ct_kwh=30.0,
                co2_intensity_g_kwh=400.0,
                dso_14a_active=dso_14a,
                dso_14a_limit_w=4200.0,
                eeg_feedin_limit_pct=60.0,
            ),
            derivation=DecisionDerivation(
                emhass_status="ok",
                emhass_solve_ms=10,
                runtimeparams_hash="abc",
                emhass_proposed_setpoints_w=ProposedSetpoints(
                    wallbox_w=1380.0, battery_w=500.0, heatpump_w=0.0
                ),
                cascade_evaluated_rules=["P1_ok"],
                winning_priority=prio,
                override_reason="14a" if dso_14a else None,
            ),
            outputs=ControlOutputs(
                cmd_wallbox_w=1380.0 if not dso_14a else 0.0,
                cmd_battery_w=500.0,
                cmd_heatpump_sg_ready=HeatpumpSGReadyMode.NORMAL,
                cmd_heatpump_w_est=0.0,
            ),
        )

    r1 = _rec(1, dso_14a=False, prio=3)
    r2 = _rec(2, dso_14a=True, prio=1)
    r3 = _rec(3, dso_14a=False, prio=2)

    jsonl = JsonlLogger.from_config(env.config)
    for rec in (r1, r2, r3):
        await env.store.insert_decision(rec)
        await jsonl.append(rec)

    # Paginated query (newest first)
    page1 = (await env.client.get("/api/audit", params={"limit": 2, "offset": 0})).json()
    assert page1["total"] == 3
    assert [item["decision_id"] for item in page1["items"]] == [r3.decision_id, r2.decision_id]

    page2 = (await env.client.get("/api/audit", params={"limit": 2, "offset": 2})).json()
    assert [item["decision_id"] for item in page2["items"]] == [r1.decision_id]

    # Filter only_14a
    only_14a = (await env.client.get("/api/audit", params={"only_14a": True})).json()
    assert only_14a["total"] == 1
    assert only_14a["items"][0]["decision_id"] == r2.decision_id
    assert only_14a["items"][0]["dso_14a_active"] is True

    # Export JSONL
    jsonl_resp = await env.client.get("/api/audit/export/jsonl")
    assert jsonl_resp.status_code == 200
    assert len(jsonl_resp.text.strip().splitlines()) == 3

    # Export SQLite snapshot
    db_resp = await env.client.get("/api/audit/export/db")
    assert db_resp.status_code == 200
    exported_db = tmp_path / "exported_audit.db"
    exported_db.write_bytes(db_resp.content)
    with sqlite3.connect(exported_db) as conn:
        count = conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]
    assert count == 3


async def test_ml_status_and_export_endpoints(env: _Env) -> None:
    # Default env has forecast_ml=None -> disabled
    status = (await env.client.get("/api/ml/status")).json()
    assert status == {"enabled": False, "entities": []}
    export_404 = await env.client.get("/api/ml/export")
    assert export_404.status_code == 404
    retrain_404 = await env.client.post("/api/ml/retrain")
    assert retrain_404.status_code == 404

    # App with active ForecastMLManager stub
    from hems.forecast_ml.config import ForecastDeviceClass
    from hems.forecast_ml.modeling import ForecastResult, QuantilePoint

    class _FakeMlManager:
        enabled = True
        retrain_called = False

        async def forecast_cycle(self, *, train: bool = False) -> Any:
            self.retrain_called = train
            return None

        def get_results(self) -> list[ForecastResult]:
            return [
                ForecastResult(
                    entity_id="sensor.pv",
                    device_class=ForecastDeviceClass.PV_GENERATION,
                    model_type="ml",
                    points=[
                        QuantilePoint(
                            timestamp_utc="2026-12-01T12:00:00Z",
                            p10=100.0,
                            p50=200.0,
                            p90=300.0,
                        )
                    ],
                    last_trained="2026-12-01T03:00:00Z",
                    mae=42.5,
                    rmse=65.0,
                    history_days=14.0,
                )
            ]

        def get_report(self) -> None:
            return None

    ml_app = create_app(
        env.config,
        env.scheduler,
        env.registry,
        cast(HaCoreClient, _FakeHaClient()),
        env.store,
        env.manager,
        forecast_ml=cast(Any, _FakeMlManager()),
    )
    async with AsyncClient(
        transport=ASGITransport(app=ml_app), base_url="http://127.0.0.1"
    ) as client:
        st = (await client.get("/api/ml/status")).json()
        assert st["enabled"] is True
        assert st["entities"][0]["mae"] == 42.5
        assert st["entities"][0]["model_type"] == "ml"
        assert st["entities"][0]["slot_count"] == 1

        exp = await client.get("/api/ml/export")
        assert exp.status_code == 200
        assert exp.json()["results"][0]["entity_id"] == "sensor.pv"

        ret = await client.post("/api/ml/retrain")
        assert ret.status_code == 200
        assert ret.json()["trained_entities"] == 1


async def test_ha_status_endpoint_and_401_fallback(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx
    import respx

    # FakeHaClient fallback
    st = (await env.client.get("/api/ha/status")).json()
    assert st["connected"] is True
    assert st["domain_counts"]["light"] == 1

    # Real HaCoreClient: ha_token returns 401 -> falls back to SUPERVISOR_TOKEN
    monkeypatch.setenv("SUPERVISOR_TOKEN", "valid-sup-token")
    cfg = env.config.model_copy(update={"ha_token": "stale-token"})
    real_client = HaCoreClient(cfg)
    with respx.mock(base_url=cfg.ha_api_url) as mock:
        route = mock.get("/states").mock(
            side_effect=[
                httpx.Response(401),
                httpx.Response(
                    200,
                    json=[
                        {
                            "entity_id": "climate.bad",
                            "state": "heat",
                            "last_changed": "2026-12-01T10:00:00Z",
                            "attributes": {"friendly_name": "Bad"},
                        }
                    ],
                ),
            ]
        )
        conn_st = await real_client.get_connection_status()
        assert route.call_count == 2
        assert conn_st.connected is True
        assert conn_st.auth_ok is True
        assert conn_st.token_source == "supervisor"
        assert conn_st.domain_counts == {"climate": 1}
