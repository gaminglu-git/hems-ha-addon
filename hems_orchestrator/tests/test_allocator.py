"""Tests für 3-Stufen-Versorgungsmodell & Hysterese (ADR-006 / Phase H)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from hems.control.allocator import HysteresisTracker, allocate_devices
from hems.control.device_registry import (
    ControllableDevice,
    ControlTransport,
    DeviceCategory,
    SupplyTier,
)
from hems.models import SystemInputs


def _dev(
    device_id: str,
    *,
    tier: SupplyTier = SupplyTier.PRIORITIZED,
    prio: int = 50,
    min_w: float = 0.0,
    nom_w: float = 2000.0,
    max_price: float | None = None,
    min_on_s: int = 0,
    deadline_utc: str | None = None,
) -> ControllableDevice:
    return ControllableDevice(
        device_id=device_id,
        name=device_id,
        category=DeviceCategory.DEFERRABLE_LOAD,
        transport=ControlTransport.MQTT,
        mqtt_command_topic=f"hems/cmd/{device_id}",
        supply_tier=tier,
        priority_rank=prio,
        min_power_w=min_w,
        nominal_power_w=nom_w,
        max_power_w=nom_w,
        max_grid_price_ct_kwh=max_price,
        min_on_time_s=min_on_s,
        deadline_utc=deadline_utc,
    )


def _inputs(pv_w: float = 3000.0, house_w: float = 500.0, tariff: float = 28.0) -> SystemInputs:
    return SystemInputs(
        p_grid_before_w=0.0,
        p_pv_w=pv_w,
        p_house_base_w=house_w,
        soc_battery_pct=50.0,
        soc_ev_pct=40.0,
        ev_connected=True,
        t_buffer_c=50.0,
        tariff_ct_kwh=tariff,
        co2_intensity_g_kwh=200.0,
        dso_14a_active=False,
        dso_14a_limit_w=4200.0,
        eeg_feedin_limit_pct=60.0,
    )


def test_three_tier_waterfall_skips_too_large_min_power_load() -> None:
    # Surplus = 2500 W.
    # 1) must_run (1000 W) -> consumes 1000 W, 1500 W left.
    # 2) prioritized rank 10 with min_w=2000 W -> skipped (only 1500 W left).
    # 3) prioritized rank 20 with min_w=500 W, nom_w=1200 W -> gets 1200 W, 300 W left.
    # 4) optional with min_w=200 W, nom_w=500 W -> gets 300 W.
    devices = [
        _dev("must_dev", tier=SupplyTier.MUST_RUN, nom_w=1000.0),
        _dev("big_wb", tier=SupplyTier.PRIORITIZED, prio=10, min_w=2000.0, nom_w=3000.0),
        _dev("hp_aux", tier=SupplyTier.PRIORITIZED, prio=20, min_w=500.0, nom_w=1200.0),
        _dev("pool", tier=SupplyTier.OPTIONAL, prio=30, min_w=200.0, nom_w=500.0),
    ]
    alloc, _ = allocate_devices(devices, _inputs(pv_w=3000.0, house_w=500.0))
    assert alloc["must_dev"] == pytest.approx(1000.0)
    assert alloc["big_wb"] == pytest.approx(0.0)
    assert alloc["hp_aux"] == pytest.approx(1200.0)
    assert alloc["pool"] == pytest.approx(300.0)


def test_optional_device_runs_on_cheap_tariff_and_deadline_escalates() -> None:
    now = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
    soon = (now + timedelta(minutes=30)).isoformat()
    devices = [
        _dev("opt_cheap", tier=SupplyTier.OPTIONAL, nom_w=1500.0, max_price=5.0),
        _dev("deadline_load", tier=SupplyTier.PRIORITIZED, nom_w=1000.0, deadline_utc=soon),
    ]
    # No PV surplus, but tariff is 3.0 ct/kWh <= 5.0 ct/kWh and deadline is 30 min away
    alloc, rules = allocate_devices(
        devices, _inputs(pv_w=0.0, house_w=500.0, tariff=3.0), now_utc=now
    )
    assert alloc["opt_cheap"] == pytest.approx(1500.0)
    assert alloc["deadline_load"] == pytest.approx(1000.0)
    assert "ALLOC_must_run_deadline_load" in rules
    assert "ALLOC_opt_price_opt_cheap" in rules


def test_hysteresis_prevents_short_cycling() -> None:
    tracker = HysteresisTracker()
    dev = _dev("pool", tier=SupplyTier.OPTIONAL, min_w=500.0, nom_w=500.0, min_on_s=120)
    # Turn on at t=0
    assert tracker.apply(dev, 500.0, now_monotonic_s=0.0) == pytest.approx(500.0)
    # Cloud passes at t=30s -> stays on because 30 < 120
    assert tracker.apply(dev, 0.0, now_monotonic_s=30.0) == pytest.approx(500.0)
    # At t=125s -> allowed to turn off
    assert tracker.apply(dev, 0.0, now_monotonic_s=125.0) == pytest.approx(0.0)


def test_compute_baseline_setpoints_respects_user_priority_order() -> None:
    from hems.config import AppConfig
    from hems.control.modes import compute_baseline_setpoints

    cfg = AppConfig()
    wb = ControllableDevice(
        device_id="default_wallbox",
        name="Wallbox",
        category=DeviceCategory.WALLBOX,
        transport=ControlTransport.MQTT,
        mqtt_command_topic="hems/cmd/wallbox_w",
        supply_tier=SupplyTier.PRIORITIZED,
        priority_rank=10,
        min_power_w=1380.0,
        max_power_w=11000.0,
        nominal_power_w=11000.0,
    )
    bat = ControllableDevice(
        device_id="default_battery",
        name="Speicher",
        category=DeviceCategory.BATTERY,
        transport=ControlTransport.MQTT,
        mqtt_command_topic="hems/cmd/battery_w",
        supply_tier=SupplyTier.PRIORITIZED,
        priority_rank=20,
        min_power_w=0.0,
        max_power_w=5000.0,
        nominal_power_w=5000.0,
    )
    # 4000 W PV - 500 W house = 3500 W surplus -> Wallbox (rank 10) takes 3500 W, Battery 0 W
    sp_wb_first = compute_baseline_setpoints(
        _inputs(pv_w=4000.0, house_w=500.0), cfg, devices=[wb, bat]
    )
    assert sp_wb_first.wallbox_w == pytest.approx(3500.0)
    assert sp_wb_first.battery_w == pytest.approx(0.0)

    # Swap ranks: Battery (rank 5) before Wallbox (rank 20) -> Battery takes 3500 W, Wallbox 0 W
    bat_first = bat.model_copy(update={"priority_rank": 5})
    sp_bat_first = compute_baseline_setpoints(
        _inputs(pv_w=4000.0, house_w=500.0), cfg, devices=[wb, bat_first]
    )
    assert sp_bat_first.battery_w == pytest.approx(3500.0)
    assert sp_bat_first.wallbox_w == pytest.approx(0.0)
