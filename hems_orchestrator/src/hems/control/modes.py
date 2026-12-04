"""Betriebsmodi: Baseline-Sollwerte (Modus A / Prio-4-Fallback) und SG-Ready-Mapping.

docs/03 §3. Das SG-Ready-Mapping wird verbindlich in Schritt 1.5 der Kaskade
aufgerufen (Vorab-Quantisierung vor Prio 1, Fix K1).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from hems.config import AppConfig
from hems.models import HeatpumpSGReadyMode, ProposedSetpoints, SystemInputs

if TYPE_CHECKING:
    from hems.control.device_registry import ControllableDevice


def compute_baseline_setpoints(
    inputs: SystemInputs,
    config: AppConfig,
    devices: list[ControllableDevice] | None = None,
) -> ProposedSetpoints:
    """Klassischer Eigenverbrauch (Modus A) mit optionaler Nutzer-Priorisierung."""
    p_surplus_w = inputs.p_pv_w - inputs.p_house_base_w

    if not devices:
        if p_surplus_w > 0.0 and inputs.soc_battery_pct < 99.0:
            battery_w = min(p_surplus_w, config.battery_max_charge_w)
        elif p_surplus_w < 0.0 and inputs.soc_battery_pct > 10.0:
            battery_w = -min(abs(p_surplus_w), config.battery_max_discharge_w)
        else:
            battery_w = 0.0

        if inputs.ev_connected and inputs.soc_ev_pct < config.ev_target_soc_pct:
            wallbox_w = config.wallbox_max_power_w
        else:
            wallbox_w = 0.0

        if inputs.t_buffer_c < config.heatpump_temp_min_c:
            heatpump_w = config.heatpump_nominal_power_w
        else:
            heatpump_w = 0.0

        return ProposedSetpoints(wallbox_w=wallbox_w, battery_w=battery_w, heatpump_w=heatpump_w)

    from hems.control.device_registry import DeviceCategory, SupplyTier

    tier_weight = {
        SupplyTier.MUST_RUN: 0,
        SupplyTier.PRIORITIZED: 1,
        SupplyTier.OPTIONAL: 2,
    }
    by_cat: dict[DeviceCategory, ControllableDevice] = {}
    for d in devices:
        if d.enabled and d.is_controllable and d.category in {
            DeviceCategory.WALLBOX,
            DeviceCategory.BATTERY,
            DeviceCategory.HEATPUMP,
        }:
            by_cat.setdefault(d.category, d)

    def _order_key(cat: DeviceCategory, default_rank: int) -> tuple[int, int]:
        dev = by_cat.get(cat)
        if dev is None:
            return (1, default_rank)
        return (tier_weight[dev.supply_tier], dev.priority_rank)

    def _tier(cat: DeviceCategory) -> SupplyTier:
        dev = by_cat.get(cat)
        return dev.supply_tier if dev is not None else SupplyTier.PRIORITIZED

    wallbox_w = 0.0
    battery_w = 0.0
    heatpump_w = 0.0
    rem_surplus_w = max(0.0, p_surplus_w)

    cats = sorted(
        [
            (DeviceCategory.BATTERY, 20),
            (DeviceCategory.WALLBOX, 10),
            (DeviceCategory.HEATPUMP, 30),
        ],
        key=lambda item: _order_key(item[0], item[1]),
    )

    for cat, _ in cats:
        tier = _tier(cat)
        if cat is DeviceCategory.BATTERY:
            if inputs.soc_battery_pct < 99.0 and (
                tier is SupplyTier.MUST_RUN or rem_surplus_w > 0.0
            ):
                amt = (
                    config.battery_max_charge_w
                    if tier is SupplyTier.MUST_RUN
                    else min(rem_surplus_w, config.battery_max_charge_w)
                )
                battery_w = amt
                rem_surplus_w = max(0.0, rem_surplus_w - amt)
            elif p_surplus_w < 0.0 and inputs.soc_battery_pct > 10.0:
                battery_w = -min(abs(p_surplus_w), config.battery_max_discharge_w)
        elif cat is DeviceCategory.WALLBOX:
            if inputs.ev_connected and inputs.soc_ev_pct < config.ev_target_soc_pct:
                if tier is SupplyTier.MUST_RUN:
                    wallbox_w = config.wallbox_max_power_w
                    rem_surplus_w = max(0.0, rem_surplus_w - wallbox_w)
                elif rem_surplus_w >= config.wallbox_min_power_w:
                    wallbox_w = min(rem_surplus_w, config.wallbox_max_power_w)
                    rem_surplus_w = max(0.0, rem_surplus_w - wallbox_w)
        elif cat is DeviceCategory.HEATPUMP:
            if inputs.t_buffer_c < config.heatpump_temp_min_c:
                heatpump_w = config.heatpump_nominal_power_w
                rem_surplus_w = max(0.0, rem_surplus_w - heatpump_w)
            elif (
                inputs.t_buffer_c < config.heatpump_temp_max_c
                and rem_surplus_w >= 0.5 * config.heatpump_nominal_power_w
            ):
                heatpump_w = (
                    config.heatpump_nominal_power_w
                    if rem_surplus_w >= config.heatpump_nominal_power_w
                    else 0.5 * config.heatpump_nominal_power_w
                )
                rem_surplus_w = max(0.0, rem_surplus_w - heatpump_w)

    return ProposedSetpoints(wallbox_w=wallbox_w, battery_w=battery_w, heatpump_w=heatpump_w)


def map_heatpump_power_to_sg_ready(
    heatpump_w: float,
    config: AppConfig,
    force_blocked: bool = False,
    force_boost: bool = False,
) -> tuple[HeatpumpSGReadyMode, float]:
    """Verbindliche Mapping-Tabelle (docs/03 §3, Fix B1) in Auswertungsreihenfolge.

    Rückgabe: (cmd_heatpump_sg_ready, cmd_heatpump_w_est). BLOCKED (Zustand 1)
    ist der EVU-/P1-Sperre vorbehalten; Komfortabschaltungen nutzen NORMAL.
    """
    if force_blocked:
        return HeatpumpSGReadyMode.BLOCKED, 0.0
    if force_boost:
        return HeatpumpSGReadyMode.FORCED, config.heatpump_nominal_power_w
    if heatpump_w <= 0.0:
        return HeatpumpSGReadyMode.NORMAL, 0.0
    if heatpump_w < 0.8 * config.heatpump_nominal_power_w:
        return HeatpumpSGReadyMode.RECOMMENDED, 0.5 * config.heatpump_nominal_power_w
    return HeatpumpSGReadyMode.FORCED, config.heatpump_nominal_power_w
