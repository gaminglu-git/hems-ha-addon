"""Tests für HA-Telemetry-Bridge & SmartMeter-Bilanzierung (ADR-005 / Phase F)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from hems.config import AppConfig
from hems.control.device_registry import (
    ControllableDevice,
    DeviceCategory,
    DeviceRegistry,
)
from hems.io.ha_core_client import HaEntityState
from hems.io.ha_telemetry import HaTelemetryBridge, compute_residual_house_base_w
from hems.io.mqtt_client import LiveState


class _FakeHaClient:
    def __init__(self, states: list[HaEntityState]) -> None:
        self._states = states

    async def get_states(self) -> list[HaEntityState]:
        return list(self._states)


def _state(
    entity_id: str,
    val: str,
    unit: str = "W",
    device_class: str | None = "power",
) -> HaEntityState:
    return HaEntityState(
        entity_id=entity_id,
        state=val,
        last_changed="2026-12-03T10:00:00Z",
        friendly_name=entity_id,
        device_class=device_class,
        unit_of_measurement=unit,
        domain=entity_id.split(".", 1)[0],
    )


def test_residual_house_base_avoids_double_counting() -> None:
    # Grid = +1000 W (import), PV = 3000 W, Bat = +500 W (charging), WB = 2000 W, Dryer = 800 W
    # Total load = 1000 + 3000 = 4000 W -> residual = 4000 - 500 - 2000 - 800 = 700 W
    res = compute_residual_house_base_w(
        p_grid_w=1000.0,
        p_pv_w=3000.0,
        p_battery_w=500.0,
        p_wallbox_w=2000.0,
        p_heatpump_w=0.0,
        submeter_powers_w=[800.0],
    )
    assert res == 700.0


async def test_ha_telemetry_bridge_kw_normalization_and_submeters(tmp_path: Path) -> None:
    cfg = AppConfig(
        data_dir=tmp_path / "data",
        tmp_dir=tmp_path / "tmp",
        grid_power_entity_id="sensor.grid_power",
        pv_power_entity_id="sensor.pv_power",
        battery_power_entity_id="sensor.bat_power",
        battery_soc_entity_id="sensor.bat_soc",
    )
    registry = DeviceRegistry(cfg)
    await registry.initialize()
    await registry.upsert_device(
        ControllableDevice(
            device_id="dryer_submeter",
            name="Trockner",
            category=DeviceCategory.MONITORED_LOAD,
            is_controllable=False,
            max_power_w=2000.0,
            nominal_power_w=800.0,
            power_sensor_entity_id="sensor.dryer_power",
        )
    )
    ha: Any = _FakeHaClient(
        [
            _state("sensor.grid_power", "-1.5", unit="kW"),  # 1500 W export
            _state("sensor.pv_power", "4.0", unit="kW"),  # 4000 W PV
            _state("sensor.bat_power", "1000", unit="W"),  # 1000 W charging
            _state("sensor.bat_soc", "72.5", unit="%", device_class="battery"),
            _state("sensor.dryer_power", "600", unit="W"),
        ]
    )
    state = LiveState(cfg)
    bridge = HaTelemetryBridge(cfg, state, ha, registry)
    inputs = await bridge.poll_once()
    assert inputs is not None
    assert inputs.p_grid_before_w == -1500.0
    assert inputs.p_pv_w == 4000.0
    assert inputs.soc_battery_pct == 72.5
    # -1500 + 4000 - 1000 - 600 = 900 W ungemessene Grundlast
    assert inputs.p_house_base_w == 900.0


async def test_ha_telemetry_bridge_stale_guard_and_split_import_export(tmp_path: Path) -> None:
    cfg = AppConfig(
        data_dir=tmp_path / "data",
        tmp_dir=tmp_path / "tmp",
        grid_power_entity_id="sensor.grid_import",
        grid_export_power_entity_id="sensor.grid_export",
    )
    registry = DeviceRegistry(cfg)
    await registry.initialize()
    state = LiveState(cfg)

    # First poll: unavailable -> must return None and leave state.inputs as None
    ha_bad: Any = _FakeHaClient(
        [
            _state("sensor.grid_import", "unavailable"),
            _state("sensor.grid_export", "0"),
        ]
    )
    bridge_bad = HaTelemetryBridge(cfg, state, ha_bad, registry)
    assert await bridge_bad.poll_once() is None
    assert state.inputs is None

    # Second poll: split import=0, export=2300 -> p_grid = -2300 W
    ha_ok: Any = _FakeHaClient(
        [
            _state("sensor.grid_import", "0"),
            _state("sensor.grid_export", "2300"),
        ]
    )
    bridge_ok = HaTelemetryBridge(cfg, state, ha_ok, registry)
    res = await bridge_ok.poll_once()
    assert res is not None
    assert res.p_grid_before_w == -2300.0
