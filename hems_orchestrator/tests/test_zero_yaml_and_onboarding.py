"""Tests für Phase A: Zero-YAML-Laufzeitkonfiguration & Smart-Onboarding-API."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from hems.config import (
    AppConfig,
    BatteryControlMode,
    HeatpumpControlMode,
    OperatingMode,
    WallboxChargeMode,
    load_config,
    runtime_options_path,
    save_runtime_options,
)
from hems.control.device_registry import DeviceRegistry
from hems.control.scheduler import ControlScheduler
from hems.forecast.appliance_forecaster import ForecastManager
from hems.io.emhass_client import EmhassClient
from hems.io.ha_core_client import HaEntityState, HaHistoryPoint
from hems.io.mqtt_client import LiveState, build_ha_discovery_configs, handle_message
from hems.logging.jsonl_logger import JsonlLogger
from hems.logging.sqlite_store import SqliteAuditStore
from hems.logging.verification import VerificationTracker
from hems.models import SystemInputs
from hems.web.app import create_app


class _FakeDiscoveryHaClient:
    def __init__(self) -> None:
        self.states = [
            HaEntityState(
                entity_id="sensor.openwb_wallbox_power",
                state="3680.0",
                last_changed="2026-01-01T10:00:00.000Z",
                friendly_name="Wallbox Carport Leistung",
                device_class="power",
                unit_of_measurement="W",
                domain="sensor",
            ),
            HaEntityState(
                entity_id="sensor.byd_battery_power",
                state="-1200.0",
                last_changed="2026-01-01T10:00:00.000Z",
                friendly_name="BYD Speicher Leistung",
                device_class="power",
                unit_of_measurement="W",
                domain="sensor",
            ),
            HaEntityState(
                entity_id="sensor.byd_battery_soc",
                state="65",
                last_changed="2026-01-01T10:00:00.000Z",
                friendly_name="BYD Speicher SoC",
                device_class="battery",
                unit_of_measurement="%",
                domain="sensor",
            ),
            HaEntityState(
                entity_id="sensor.nibe_heatpump_power",
                state="1800.0",
                last_changed="2026-01-01T10:00:00.000Z",
                friendly_name="Wärmepumpe Leistung",
                device_class="power",
                unit_of_measurement="W",
                domain="sensor",
            ),
            HaEntityState(
                entity_id="sensor.waschmaschine_state",
                state="running",
                last_changed="2026-01-01T10:00:00.000Z",
                friendly_name="Waschmaschine",
                domain="sensor",
            ),
            HaEntityState(
                entity_id="sensor.waschmaschine_time_remaining",
                state="45",
                last_changed="2026-01-01T10:00:00.000Z",
                friendly_name="Waschmaschine Restzeit",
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


@pytest.fixture
async def api_client(
    tmp_path: Path,
) -> AsyncIterator[tuple[AppConfig, ControlScheduler, AsyncClient]]:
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
    jsonl = JsonlLogger.from_config(config)
    tracker = VerificationTracker(config, store, jsonl)
    state = LiveState(config)
    scheduler = ControlScheduler(
        config,
        state,
        jsonl,
        store,
        tracker,
        EmhassClient(config),
    )
    ha_client = _FakeDiscoveryHaClient()
    forecast_manager = ForecastManager(config, registry, cast(Any, ha_client), store)
    app = create_app(
        config,
        scheduler,
        registry,
        cast(Any, ha_client),
        store,
        forecast_manager,
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testclient") as client:
        yield config, scheduler, client
    await store.close()


def test_runtime_overlay_persists_and_loads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    options_file = tmp_path / "options.json"
    options_file.write_text(
        json.dumps({"pv_peak_w": 8000.0, "data_dir": str(data_dir)}),
        encoding="utf-8",
    )

    cfg = load_config(options_file)
    assert cfg.pv_peak_w == 8000.0

    save_runtime_options(cfg, {"pv_peak_w": 12500.0, "battery_capacity_wh": 15000.0})
    assert runtime_options_path(data_dir).exists()

    # Unknown keys in runtime_options.json must not crash load_config
    raw = json.loads(runtime_options_path(data_dir).read_text(encoding="utf-8"))
    raw["legacy_unknown_field"] = 123
    runtime_options_path(data_dir).write_text(json.dumps(raw), encoding="utf-8")

    reloaded = load_config(options_file)
    assert reloaded.pv_peak_w == 12500.0
    assert reloaded.battery_capacity_wh == 15000.0

    # Env override still wins over runtime_options.json
    monkeypatch.setenv("HEMS_PV_PEAK_W", "9900.0")
    reloaded_env = load_config(options_file)
    assert reloaded_env.pv_peak_w == 9900.0


def test_save_runtime_options_rejects_forbidden_and_invalid(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data", tmp_dir=tmp_path / "tmp")

    with pytest.raises(ValueError, match="Non-editable"):
        save_runtime_options(cfg, {"ha_token": "secret"})

    with pytest.raises(ValidationError):
        save_runtime_options(cfg, {"dso_14a_min_power_w": 2000.0})

    with pytest.raises(ValidationError):
        save_runtime_options(cfg, {"heatpump_temp_min_c": 60.0, "heatpump_temp_max_c": 50.0})


async def test_settings_api_get_and_patch(
    api_client: tuple[AppConfig, ControlScheduler, AsyncClient],
) -> None:
    config, scheduler, client = api_client

    resp = await client.get("/api/settings")
    assert resp.status_code == 200
    data = resp.json()
    assert data["pv_peak_w"] == 10000.0
    assert "ha_token" not in data

    patch_resp = await client.patch(
        "/api/settings",
        json={
            "pv_peak_w": 14000.0,
            "operating_mode": "B_MARKET_ORIENTED",
            "dry_run": False,
        },
    )
    assert patch_resp.status_code == 200
    updated = patch_resp.json()
    assert updated["pv_peak_w"] == 14000.0
    assert updated["operating_mode"] == "B_MARKET_ORIENTED"
    assert updated["dry_run"] is False
    assert scheduler.live_state.operating_mode == OperatingMode.B_MARKET_ORIENTED
    assert scheduler.live_state.dry_run is False

    # Rejected non-editable field
    bad_resp = await client.patch("/api/settings", json={"ingress_only": False})
    assert bad_resp.status_code == 422

    # Rejected invalid cross-field constraint
    bad_val = await client.patch("/api/settings", json={"dso_14a_min_power_w": 1000.0})
    assert bad_val.status_code == 422
    assert config.dso_14a_min_power_w == 4200.0


async def test_onboarding_status_suggestions_and_complete(
    api_client: tuple[AppConfig, ControlScheduler, AsyncClient],
) -> None:
    _, _, client = api_client

    status_resp = await client.get("/api/onboarding/status")
    assert status_resp.status_code == 200
    status = status_resp.json()
    assert status["onboarding_completed"] is False
    assert status["needs_onboarding"] is True
    assert status["ha_connected"] is True
    assert status["ha_entity_count"] == 6

    suggestions = status["suggested_devices"]
    cats = {s["category"] for s in suggestions}
    assert {"wallbox", "battery", "heatpump", "appliance_cycle"}.issubset(cats)

    bat = next(s for s in suggestions if s["category"] == "battery")
    assert bat["power_entity_id"] == "sensor.byd_battery_power"
    assert bat["soc_entity_id"] == "sensor.byd_battery_soc"

    done_resp = await client.post("/api/onboarding/complete")
    assert done_resp.status_code == 200
    assert done_resp.json()["onboarding_completed"] is True

    status_after = await client.get("/api/onboarding/status")
    assert status_after.json()["onboarding_completed"] is True
    assert status_after.json()["needs_onboarding"] is False


def test_ha_mqtt_discovery_and_bidirectional_handlers(tmp_path: Path) -> None:
    cfg = AppConfig(data_dir=tmp_path / "data", tmp_dir=tmp_path / "tmp")
    state = LiveState(cfg)

    configs = build_ha_discovery_configs(cfg.mqtt_topic_prefix)
    topics = [t for t, _ in configs]
    assert "homeassistant/select/hems_orchestrator/operating_mode/config" in topics
    assert "homeassistant/switch/hems_orchestrator/dry_run/config" in topics
    assert "homeassistant/select/hems_orchestrator/wallbox_mode/config" in topics
    assert "homeassistant/select/hems_orchestrator/battery_mode/config" in topics
    assert "homeassistant/select/hems_orchestrator/heatpump_mode/config" in topics
    assert "homeassistant/number/hems_orchestrator/ev_target_soc/config" in topics

    handle_message("hems/control/wallbox_mode", b"pv_only", state, cfg)
    assert state.wallbox_mode == WallboxChargeMode.PV_ONLY
    handle_message("hems/control/battery_mode", b"hold", state, cfg)
    assert state.battery_mode == BatteryControlMode.HOLD
    handle_message("hems/control/heatpump_mode", b"boost", state, cfg)
    assert state.heatpump_mode == HeatpumpControlMode.BOOST

    handle_message("hems/control/ev_target_soc_pct", b"90", state, cfg)
    assert state.ev_target_soc_pct == 90.0

    # Invalid values must be rejected without crashing or mutating state
    handle_message("hems/control/wallbox_mode", b"invalid_mode", state, cfg)
    assert state.wallbox_mode == WallboxChargeMode.PV_ONLY
    handle_message("hems/control/ev_target_soc_pct", b"150", state, cfg)
    assert state.ev_target_soc_pct == 90.0


async def test_wallbox_mode_overrides_and_api(
    api_client: tuple[AppConfig, ControlScheduler, AsyncClient],
) -> None:
    _, scheduler, client = api_client
    scheduler.live_state.set_inputs(
        SystemInputs(
            p_pv_w=4000.0,
            p_house_base_w=1000.0,
            p_grid_before_w=-2000.0,
            soc_battery_pct=50.0,
            ev_connected=True,
            soc_ev_pct=40.0,
            ev_departure_in_min=720.0,
            t_buffer_c=50.0,
            tariff_ct_kwh=30.0,
            co2_intensity_g_kwh=200.0,
            dso_14a_active=False,
            dso_14a_limit_w=4200.0,
            eeg_feedin_limit_pct=60.0,
        )
    )

    # PAUSE forces 0 W
    resp = await client.post("/api/control/wallbox_mode", json={"wallbox_mode": "pause"})
    assert resp.status_code == 200
    rec_pause = await scheduler.control_cycle()
    assert rec_pause is not None
    assert rec_pause.outputs.cmd_wallbox_w == 0.0

    # PV_ONLY caps to PV surplus (4000 - 1000 = 3000 W)
    await client.post("/api/control/wallbox_mode", json={"wallbox_mode": "pv_only"})
    rec_pv = await scheduler.control_cycle()
    assert rec_pv is not None
    assert rec_pv.outputs.cmd_wallbox_w <= 3000.0

    # NOW requests fast charge, but § 14a still caps grid draw of SteuVE to 4200 W
    # (7200 W total = 3000 W PV surplus + 4200 W grid draw under § 14a EMS netting)
    scheduler.live_state.apply_dso_signal(active=True, limit_w=4200.0)
    await client.post("/api/control/wallbox_mode", json={"wallbox_mode": "now"})
    rec_now = await scheduler.control_cycle()
    assert rec_now is not None
    assert rec_now.outputs.cmd_wallbox_w > 0.0
    steuve_grid_w = max(0.0, rec_now.outputs.cmd_wallbox_w - (4000.0 - 1000.0))
    assert steuve_grid_w <= 4200.0

    dash = (await client.get("/api/dashboard")).json()
    assert dash["wallbox_mode"] == "now"


async def test_battery_and_heatpump_mode_overrides_and_api(
    api_client: tuple[AppConfig, ControlScheduler, AsyncClient],
) -> None:
    _, scheduler, client = api_client
    scheduler.live_state.set_inputs(
        SystemInputs(
            p_pv_w=200.0,
            p_house_base_w=1500.0,
            p_grid_before_w=1300.0,
            soc_battery_pct=50.0,
            ev_connected=False,
            soc_ev_pct=50.0,
            t_buffer_c=52.0,
            tariff_ct_kwh=30.0,
            co2_intensity_g_kwh=200.0,
            dso_14a_active=False,
            dso_14a_limit_w=4200.0,
            eeg_feedin_limit_pct=60.0,
        )
    )

    # Battery HOLD prevents discharge
    r_hold = await client.post("/api/control/battery_mode", json={"battery_mode": "hold"})
    assert r_hold.status_code == 200
    rec_hold = await scheduler.control_cycle()
    assert rec_hold is not None
    assert rec_hold.outputs.cmd_battery_w >= 0.0

    # Battery CHARGE requests charge, but § 14a still caps SteuVE grid draw
    scheduler.live_state.apply_dso_signal(active=True, limit_w=4200.0)
    await client.post("/api/control/battery_mode", json={"battery_mode": "charge"})
    rec_chg = await scheduler.control_cycle()
    assert rec_chg is not None
    assert rec_chg.outputs.cmd_battery_w >= 0.0
    assert rec_chg.outputs.cmd_battery_w <= 4200.0

    # Heatpump BOOST / ECO via API
    scheduler.live_state.apply_dso_signal(active=False, limit_w=4200.0)
    r_hp = await client.post("/api/control/heatpump_mode", json={"heatpump_mode": "boost"})
    assert r_hp.status_code == 200
    rec_hp = await scheduler.control_cycle()
    assert rec_hp is not None
    assert rec_hp.outputs.cmd_heatpump_sg_ready.value in {"recommended", "forced"}

    dash = (await client.get("/api/dashboard")).json()
    assert dash["battery_mode"] == "charge"
    assert dash["heatpump_mode"] == "boost"


def test_suggest_ha_devices_smartmeter_and_pv_inverter() -> None:
    from hems.control.device_registry import DeviceCategory
    from hems.io.ha_core_client import HaEntityState
    from hems.web.discovery import suggest_ha_devices

    states = [
        HaEntityState(
            entity_id="sensor.tibber_pulse_grid_power",
            state="1250",
            last_changed="2026-12-03T10:00:00Z",
            friendly_name="Tibber Pulse Netzleistung",
            device_class="power",
            unit_of_measurement="W",
            domain="sensor",
        ),
        HaEntityState(
            entity_id="sensor.fronius_pv_power",
            state="4300",
            last_changed="2026-12-03T10:00:00Z",
            friendly_name="Fronius PV Erzeugung",
            device_class="power",
            unit_of_measurement="W",
            domain="sensor",
        ),
        HaEntityState(
            entity_id="switch.smart_meter_reboot",
            state="off",
            last_changed="2026-12-03T10:00:00Z",
            friendly_name="Smart Meter Reboot",
            domain="switch",
        ),
    ]
    suggestions = suggest_ha_devices(states, [])
    by_id = {s.suggested_id: s for s in suggestions}
    assert "tibber_pulse_grid_power" in by_id
    assert by_id["tibber_pulse_grid_power"].category is DeviceCategory.GRID_METER
    assert "fronius_pv_power" in by_id
    assert by_id["fronius_pv_power"].category is DeviceCategory.PV_INVERTER
    assert "smart_meter_reboot" not in by_id


def test_discovery_excludes_internal_hems_forecast_and_simulator_entities() -> None:
    from hems.io.ha_core_client import HaEntityState
    from hems.web.discovery import suggest_ha_devices

    states = [
        HaEntityState(
            entity_id="sensor.hems_anlagensimulator_sim_wallbox_leistung",
            state="0",
            last_changed="2026-12-03T10:00:00Z",
            friendly_name="HEMS Anlagensimulator Sim Wallbox Leistung",
            device_class="power",
            unit_of_measurement="W",
            domain="sensor",
        ),
        HaEntityState(
            entity_id="sensor.hems_bottom_up_forecast_mae_wallbox",
            state="12",
            last_changed="2026-12-03T10:00:00Z",
            friendly_name="HEMS Bottom-Up Forecast MAE sensor.wallbox",
            device_class="power",
            unit_of_measurement="W",
            domain="sensor",
        ),
    ]
    assert suggest_ha_devices(states, []) == []


def test_wallbox_min_power_not_counted_as_24h_idle_baseload(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    from hems.control.device_registry import ControllableDevice, ControlTransport, DeviceCategory
    from hems.forecast.appliance_forecaster import ApplianceForecaster

    cfg = AppConfig(data_dir=tmp_path / "data", tmp_dir=tmp_path / "tmp")
    wb = ControllableDevice(
        device_id="default_wallbox",
        name="Wallbox",
        category=DeviceCategory.WALLBOX,
        transport=ControlTransport.MQTT,
        mqtt_command_topic="hems/cmd/wallbox_w",
        min_power_w=1380.0,
        max_power_w=11000.0,
        nominal_power_w=11000.0,
    )
    report = ApplianceForecaster(cfg).build_forecast(
        devices=[wb],
        washdata_statuses=[],
        patterns=[],
        start_utc=datetime(2026, 12, 3, 12, 0, tzinfo=UTC),
        emhass_result=None,
    )
    assert report.consumers[0].total_predicted_kwh_24h == 0.0

    report_with_base = ApplianceForecaster(cfg).build_forecast(
        devices=[wb],
        washdata_statuses=[],
        patterns=[],
        start_utc=datetime(2026, 12, 3, 12, 0, tzinfo=UTC),
        emhass_result=None,
        house_base_w=500.0,
    )
    by_id = {c.consumer_id: c for c in report_with_base.consumers}
    assert "house_baseload" in by_id
    assert by_id["house_baseload"].category == "baseload"
    assert by_id["house_baseload"].total_predicted_kwh_24h == 12.0
