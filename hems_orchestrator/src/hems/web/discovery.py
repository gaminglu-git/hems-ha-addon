"""Smarte HA-Entitäts-Erkennung für Onboarding und 1-Klick-Geräteeinrichtung."""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict

from hems.control.device_registry import ControllableDevice, DeviceCategory
from hems.forecast.washdata_adapter import discover_washdata_appliances
from hems.io.ha_core_client import HaEntityState

_CATEGORY_KEYWORDS: tuple[tuple[DeviceCategory, tuple[str, ...]], ...] = (
    (
        DeviceCategory.WALLBOX,
        ("wallbox", "evse", "charger", "ladestation", "openwb", "easee", "go_e", "keba", "zappi"),
    ),
    (
        DeviceCategory.BATTERY,
        ("battery", "speicher", "bms", "byd", "senec", "sonnen", "luna2000", "house_battery"),
    ),
    (
        DeviceCategory.HEATPUMP,
        (
            "heatpump",
            "heat_pump",
            "waermepumpe",
            "wärmepumpe",
            "sg_ready",
            "nibe",
            "vaillant",
            "viessmann",
            "stiebel",
        ),
    ),
    (
        DeviceCategory.GRID_METER,
        (
            "smart_meter",
            "smartmeter",
            "grid_power",
            "netzbezug",
            "netzeinspeisung",
            "stromzaehler",
            "stromzähler",
            "tibber_pulse",
            "shelly_em",
            "shelly_3em",
            "shellypro3em",
            "power_meter",
            "imsys",
        ),
    ),
    (
        DeviceCategory.PV_INVERTER,
        (
            "pv_power",
            "solar_power",
            "wechselrichter",
            "inverter",
            "photovoltaik",
            "pv_erzeugung",
            "fronius",
            "sunny_boy",
            "sun2000",
        ),
    ),
)

_POWER_DOMAINS = frozenset({"sensor"})
_SWITCH_DOMAINS = frozenset({"switch", "climate", "number"})
_INTERNAL_ENTITY_PREFIXES = (
    "hems_bottom_up_forecast",
    "hems_anlagensimulator",
    "hems_orchestrator",
)


def _is_internal_hems_entity(state: HaEntityState) -> bool:
    """Filtert HEMS-eigene Prognose-, MAE- und Simulator-Sensoren aus Vorschlägen."""
    eid_name = state.entity_id.split(".", 1)[-1].lower()
    fname = state.friendly_name.lower()
    if any(
        eid_name.startswith(p) or p.replace("_", " ") in fname
        for p in _INTERNAL_ENTITY_PREFIXES
    ):
        return True
    return "_mae_" in eid_name or " mae " in fname or fname.startswith("hems bottom-up")


class SuggestedDevice(BaseModel):
    """Vorschlag für ein erkanntes Home-Assistant-Gerät."""

    model_config = ConfigDict(extra="forbid")

    suggested_id: str
    friendly_name: str
    category: DeviceCategory
    power_entity_id: str | None = None
    soc_entity_id: str | None = None
    state_entity_id: str | None = None
    current_value: str = ""
    unit: str | None = None
    already_configured: bool = False


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9_]+", "_", value.lower()).strip("_")
    return slug[:48] or "device"


def _is_power_sensor(state: HaEntityState) -> bool:
    if state.domain not in _POWER_DOMAINS:
        return False
    if state.device_class == "power":
        return True
    return state.unit_of_measurement in {"W", "kW"}


def _is_soc_sensor(state: HaEntityState) -> bool:
    if state.domain != "sensor":
        return False
    if state.device_class == "battery":
        return True
    return "soc" in state.entity_id.lower() and state.unit_of_measurement == "%"


def _match_category(state: HaEntityState) -> DeviceCategory | None:
    haystack = f"{state.entity_id} {state.friendly_name}".lower()
    for category, keywords in _CATEGORY_KEYWORDS:
        if any(kw in haystack for kw in keywords):
            return category
    return None


def suggest_ha_devices(
    states: list[HaEntityState],
    configured_devices: list[ControllableDevice],
) -> list[SuggestedDevice]:
    """Leitet verständliche Gerätevorschläge aus HA-Entitäten ab."""
    configured_entities: set[str] = set()
    configured_ids: set[str] = set()
    configured_washdata: set[str] = set()
    for dev in configured_devices:
        configured_ids.add(dev.device_id)
        if dev.washdata_prefix:
            configured_washdata.add(dev.washdata_prefix)
        for eid in (
            dev.power_sensor_entity_id,
            dev.soc_sensor_entity_id,
            dev.state_entity_id,
            dev.ha_binding.entity_id if dev.ha_binding is not None else None,
        ):
            if eid:
                configured_entities.add(eid)

    suggestions: list[SuggestedDevice] = []
    seen_ids: set[str] = set()

    # 1. WashData-Geräte zuerst (bereits gruppiert nach Slug)
    for wd in discover_washdata_appliances(states):
        sid = _slugify(f"washdata_{wd.slug}")
        if sid in seen_ids:
            continue
        seen_ids.add(sid)
        state_eid = f"sensor.{wd.slug}_state"
        suggestions.append(
            SuggestedDevice(
                suggested_id=sid,
                friendly_name=wd.friendly_name,
                category=DeviceCategory.APPLIANCE_CYCLE,
                state_entity_id=state_eid,
                current_value=wd.state,
                already_configured=(
                    wd.slug in configured_washdata
                    or state_eid in configured_entities
                    or sid in configured_ids
                ),
            )
        )

    # 2. Heuristische Suche nach Wallbox / Batterie / Wärmepumpe
    soc_by_category: dict[DeviceCategory, HaEntityState] = {}
    for st in states:
        if _is_internal_hems_entity(st):
            continue
        cat = _match_category(st)
        if cat == DeviceCategory.BATTERY and _is_soc_sensor(st) and cat not in soc_by_category:
            soc_by_category[cat] = st

    for st in states:
        if _is_internal_hems_entity(st):
            continue
        cat = _match_category(st)
        if cat is None:
            continue
        if cat in {DeviceCategory.GRID_METER, DeviceCategory.PV_INVERTER}:
            if not _is_power_sensor(st):
                continue
        elif not (_is_power_sensor(st) or st.domain in _SWITCH_DOMAINS):
            continue

        sid = _slugify(st.entity_id.split(".", 1)[-1])
        if sid in seen_ids:
            continue
        seen_ids.add(sid)

        power_eid = st.entity_id if _is_power_sensor(st) else None
        state_eid = st.entity_id if st.domain in _SWITCH_DOMAINS else None
        soc_eid = soc_by_category[cat].entity_id if cat in soc_by_category else None

        already = (
            sid in configured_ids
            or (power_eid is not None and power_eid in configured_entities)
            or (state_eid is not None and state_eid in configured_entities)
        )

        suggestions.append(
            SuggestedDevice(
                suggested_id=sid,
                friendly_name=st.friendly_name,
                category=cat,
                power_entity_id=power_eid,
                soc_entity_id=soc_eid,
                state_entity_id=state_eid,
                current_value=st.state,
                unit=st.unit_of_measurement,
                already_configured=already,
            )
        )

    return suggestions
