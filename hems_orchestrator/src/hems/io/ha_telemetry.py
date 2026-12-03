"""HA-Telemetry-Bridge für SmartMeter, PV & Submeter (ADR-005 / Phase F).

Liest konfigurierte (oder in der DeviceRegistry hinterlegte) Home-Assistant-Sensoren
nicht-blockierend aus, normalisiert Einheiten (W/kW) sowie Vorzeichen und berechnet
die ungemessene Residual-Hauslast ohne Doppelzählung bekannter Verbraucher.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from hems.config import AppConfig
from hems.control.device_registry import ControllableDevice, DeviceCategory, DeviceRegistry
from hems.io.ha_core_client import HaCoreClient, HaEntityState
from hems.models import SystemInputs

if TYPE_CHECKING:
    from hems.io.mqtt_client import LiveState

logger = logging.getLogger(__name__)

_INVALID_STATES = frozenset({"", "unknown", "unavailable", "none", "null"})


def parse_power_w(state: HaEntityState | None) -> float | None:
    """Konvertiert einen HA-Power-Sensor nach Watt (unterstützt W, kW, MW)."""
    if state is None:
        return None
    raw = state.state.strip().lower()
    if raw in _INVALID_STATES:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    unit = (state.unit_of_measurement or "W").strip().lower()
    if unit == "kw":
        return value * 1000.0
    if unit == "mw":
        return value * 1_000_000.0
    return value


def parse_percent(state: HaEntityState | None) -> float | None:
    """Liest einen Prozentwert (0..100) aus einem HA-Sensor."""
    if state is None:
        return None
    raw = state.state.strip().lower()
    if raw in _INVALID_STATES:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return max(0.0, min(100.0, value))


def compute_residual_house_base_w(
    p_grid_w: float,
    p_pv_w: float,
    p_battery_w: float = 0.0,
    p_wallbox_w: float = 0.0,
    p_heatpump_w: float = 0.0,
    submeter_powers_w: list[float] | None = None,
) -> float:
    """Berechnet die ungemessene Hausgrundlast ohne Doppelzählung.

    Vorzeichenkonvention:
      - p_grid_w: Bezug > 0, Einspeisung < 0
      - p_pv_w >= 0
      - p_battery_w: Ladung > 0, Entladung < 0
      - p_wallbox_w, p_heatpump_w, submeter >= 0
    """
    sub_sum = sum(max(0.0, p) for p in (submeter_powers_w or []))
    residual = (
        p_grid_w
        + max(0.0, p_pv_w)
        - p_battery_w
        - max(0.0, p_wallbox_w)
        - max(0.0, p_heatpump_w)
        - sub_sum
    )
    return max(0.0, round(residual, 1))


def _first_device_sensor(
    devices: list[ControllableDevice],
    category: DeviceCategory,
    attr: str = "power_sensor_entity_id",
) -> str | None:
    for dev in devices:
        if dev.enabled and dev.category is category:
            val = getattr(dev, attr, None)
            if val:
                return str(val)
    return None


class HaTelemetryBridge:
    """Synchronisiert SmartMeter-/PV-/Batterie-Sensoren aus HA in LiveState."""

    def __init__(
        self,
        config: AppConfig,
        state: LiveState,
        ha_client: HaCoreClient,
        device_registry: DeviceRegistry,
    ) -> None:
        self._config = config
        self._state = state
        self._ha_client = ha_client
        self._registry = device_registry

    async def poll_once(self) -> SystemInputs | None:
        """Liest einmalig HA-Entitäten und aktualisiert LiveState bei gültigem SmartMeter."""
        if self._config.telemetry_source == "mqtt":
            return None

        devices = await self._registry.list_devices()
        grid_eid = self._config.grid_power_entity_id or _first_device_sensor(
            devices, DeviceCategory.GRID_METER
        )
        if not grid_eid:
            return None

        states = await self._ha_client.get_states()
        if not states:
            return None
        by_id = {st.entity_id: st for st in states}

        p_grid_raw = parse_power_w(by_id.get(grid_eid))
        if p_grid_raw is None:
            # Stale-Guard: kein Überschreiben mit 0.0 bei Sensor-Ausfall.
            logger.debug("SmartMeter entity %s unavailable or invalid; skipping update", grid_eid)
            return None

        export_eid = self._config.grid_export_power_entity_id
        if export_eid:
            p_export = parse_power_w(by_id.get(export_eid))
            if p_export is None:
                logger.debug("Grid export entity %s unavailable; skipping update", export_eid)
                return None
            p_grid_w = max(0.0, p_grid_raw) - max(0.0, p_export)
        else:
            p_grid_w = -p_grid_raw if self._config.grid_power_invert else p_grid_raw

        pv_eid = self._config.pv_power_entity_id or _first_device_sensor(
            devices, DeviceCategory.PV_INVERTER
        )
        prev = self._state.inputs
        p_pv_parsed = parse_power_w(by_id.get(pv_eid)) if pv_eid else None
        p_pv_w = max(0.0, p_pv_parsed) if p_pv_parsed is not None else (
            prev.p_pv_w if prev is not None else 0.0
        )

        bat_eid = self._config.battery_power_entity_id or _first_device_sensor(
            devices, DeviceCategory.BATTERY
        )
        p_bat_parsed = parse_power_w(by_id.get(bat_eid)) if bat_eid else None
        if p_bat_parsed is not None and self._config.battery_power_invert:
            p_bat_parsed = -p_bat_parsed
        p_battery_w = p_bat_parsed if p_bat_parsed is not None else 0.0

        soc_eid = self._config.battery_soc_entity_id or _first_device_sensor(
            devices, DeviceCategory.BATTERY, attr="soc_sensor_entity_id"
        )
        soc_parsed = parse_percent(by_id.get(soc_eid)) if soc_eid else None
        soc_battery_pct = (
            soc_parsed
            if soc_parsed is not None
            else (prev.soc_battery_pct if prev is not None else 50.0)
        )

        # Gemessene Verbraucherleistungen einsammeln (Doppelzählung vermeiden).
        consumed_eids = {eid for eid in (grid_eid, export_eid, pv_eid, bat_eid) if eid}
        p_wb_w = 0.0
        p_hp_w = 0.0
        submeter_powers: list[float] = []
        for dev in devices:
            if not dev.enabled or not dev.power_sensor_entity_id:
                continue
            if dev.power_sensor_entity_id in consumed_eids:
                continue
            val = parse_power_w(by_id.get(dev.power_sensor_entity_id))
            if val is None:
                continue
            consumed_eids.add(dev.power_sensor_entity_id)
            if dev.category is DeviceCategory.WALLBOX:
                p_wb_w += max(0.0, val)
            elif dev.category is DeviceCategory.HEATPUMP:
                p_hp_w += max(0.0, val)
            elif dev.category in {
                DeviceCategory.DEFERRABLE_LOAD,
                DeviceCategory.APPLIANCE_CYCLE,
                DeviceCategory.MONITORED_LOAD,
            }:
                submeter_powers.append(max(0.0, val))

        p_house_base_w = compute_residual_house_base_w(
            p_grid_w=p_grid_w,
            p_pv_w=p_pv_w,
            p_battery_w=p_battery_w,
            p_wallbox_w=p_wb_w,
            p_heatpump_w=p_hp_w,
            submeter_powers_w=submeter_powers,
        )

        updated = SystemInputs(
            p_grid_before_w=round(p_grid_w, 1),
            p_pv_w=round(p_pv_w, 1),
            p_house_base_w=p_house_base_w,
            soc_battery_pct=round(soc_battery_pct, 1),
            soc_ev_pct=prev.soc_ev_pct if prev is not None else 50.0,
            ev_connected=prev.ev_connected if prev is not None else False,
            ev_departure_in_min=prev.ev_departure_in_min if prev is not None else None,
            t_buffer_c=prev.t_buffer_c if prev is not None else 50.0,
            tariff_ct_kwh=prev.tariff_ct_kwh if prev is not None else 30.0,
            co2_intensity_g_kwh=prev.co2_intensity_g_kwh if prev is not None else 250.0,
            dso_14a_active=prev.dso_14a_active if prev is not None else False,
            dso_14a_limit_w=prev.dso_14a_limit_w if prev is not None else 4200.0,
            eeg_feedin_limit_pct=(
                prev.eeg_feedin_limit_pct if prev is not None else self._config.eeg_feedin_limit_pct
            ),
            pv_forecast_next_1h_w=prev.pv_forecast_next_1h_w if prev is not None else 0.0,
        )
        self._state.set_inputs(updated)
        return updated

    async def run(self) -> None:
        """Periodischer Telemetrie-Loop (nicht-blockierend)."""
        while True:
            try:
                await self.poll_once()
            except Exception as exc:  # noqa: BLE001 - Telemetriefehler dürfen Loop nicht beenden
                logger.error("HA telemetry poll failed: %s", exc)
            await asyncio.sleep(self._config.control_loop_interval_s)
