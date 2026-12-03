"""3-Stufen-Versorgungsallokator & Anti-Takten-Hysterese (ADR-006 / Phase H).

Verteilt verfügbare Erzeugung (PV-Überschuss) sowie optionale Netz-/Batteriefreigaben
entlang der drei Nutzerklassen:
  1. ``must_run`` (Immer voll versorgt, außer bei P1-Abwurf)
  2. ``prioritized`` (Rangliste ``priority_rank`` aufsteigend: 1 = höchste Prio)
  3. ``optional`` (Nur Rest-PV-Überschuss oder günstiger Börsenstrompreis)
"""

from __future__ import annotations

from datetime import UTC, datetime

from hems.control.device_registry import ControllableDevice, SupplyTier
from hems.models import SystemInputs


class HysteresisTracker:
    """Verhindert 1-Hz-Relais-Flattern durch ``min_on_time_s`` / ``min_off_time_s``."""

    def __init__(self) -> None:
        self._last_active: dict[str, bool] = {}
        self._last_switch_s: dict[str, float] = {}

    def apply(
        self,
        device: ControllableDevice,
        desired_w: float,
        now_monotonic_s: float,
        *,
        force_shed: bool = False,
    ) -> float:
        """Hält den aktuellen Schaltzustand innerhalb der Mindesthaltezeit."""
        if force_shed:
            self._last_active[device.device_id] = False
            self._last_switch_s[device.device_id] = now_monotonic_s
            return 0.0

        want_on = desired_w > 0.0
        prev_on = self._last_active.get(device.device_id)
        if prev_on is None:
            self._last_active[device.device_id] = want_on
            self._last_switch_s[device.device_id] = now_monotonic_s
            return desired_w

        elapsed = max(0.0, now_monotonic_s - self._last_switch_s.get(device.device_id, 0.0))
        if prev_on and not want_on and elapsed < device.min_on_time_s:
            return max(desired_w, device.min_power_w or device.nominal_power_w)
        if not prev_on and want_on and elapsed < device.min_off_time_s:
            return 0.0

        if want_on != prev_on:
            self._last_active[device.device_id] = want_on
            self._last_switch_s[device.device_id] = now_monotonic_s
        return desired_w


def _effective_tier(device: ControllableDevice, now_utc: datetime | None) -> SupplyTier:
    """Eskaliert ``prioritized`` temporär auf ``must_run``, wenn eine Deadline naht."""
    if device.supply_tier is not SupplyTier.PRIORITIZED or not device.deadline_utc:
        return device.supply_tier
    try:
        deadline = datetime.fromisoformat(device.deadline_utc.replace("Z", "+00:00"))
    except ValueError:
        return device.supply_tier
    ref = now_utc if now_utc is not None else datetime.now(UTC)
    if (deadline - ref).total_seconds() <= 3600.0:
        return SupplyTier.MUST_RUN
    return device.supply_tier


def allocate_devices(
    devices: list[ControllableDevice],
    inputs: SystemInputs,
    *,
    available_surplus_w: float | None = None,
    now_utc: datetime | None = None,
    hysteresis: HysteresisTracker | None = None,
    now_monotonic_s: float = 0.0,
) -> tuple[dict[str, float], list[str]]:
    """Berechnet Sollwerte je ``device_id`` nach dem 3-Stufen-Versorgungsmodell."""
    controllable = [d for d in devices if d.enabled and d.is_controllable]
    surplus_w = (
        max(0.0, available_surplus_w)
        if available_surplus_w is not None
        else max(0.0, inputs.p_pv_w - inputs.p_house_base_w)
    )
    allocations: dict[str, float] = {}
    rules: list[str] = []

    tiers: dict[str, SupplyTier] = {d.device_id: _effective_tier(d, now_utc) for d in controllable}

    # Stufe 1: Immer voll versorgt (must_run)
    for dev in controllable:
        if tiers[dev.device_id] is not SupplyTier.MUST_RUN:
            continue
        target = min(dev.nominal_power_w, dev.max_power_w)
        surplus_w = max(0.0, surplus_w - target)
        allocations[dev.device_id] = target
        rules.append(f"ALLOC_must_run_{dev.device_id}")

    # Stufe 2: Priorisierte Rangliste (priority_rank aufsteigend: 1 = höchste Prio)
    prioritized = sorted(
        (d for d in controllable if tiers[d.device_id] is SupplyTier.PRIORITIZED),
        key=lambda d: (d.priority_rank, d.device_id),
    )
    for dev in prioritized:
        price_ok = (
            dev.max_grid_price_ct_kwh is not None
            and inputs.tariff_ct_kwh <= dev.max_grid_price_ct_kwh
        )
        desired_max = min(dev.nominal_power_w, dev.max_power_w)
        if price_ok:
            target = desired_max
            surplus_w = max(0.0, surplus_w - target)
            rules.append(f"ALLOC_prio_price_{dev.device_id}")
        elif surplus_w >= dev.min_power_w and surplus_w > 0.0:
            target = min(desired_max, surplus_w)
            if dev.min_power_w > 0.0 and target < dev.min_power_w:
                target = 0.0
            surplus_w = max(0.0, surplus_w - target)
            if target > 0.0:
                rules.append(f"ALLOC_prio_pv_{dev.device_id}")
        else:
            target = 0.0
        allocations[dev.device_id] = target

    # Stufe 3: Optional (nur Rest-Überschuss oder günstiger Börsenpreis)
    optional = sorted(
        (d for d in controllable if tiers[d.device_id] is SupplyTier.OPTIONAL),
        key=lambda d: (d.priority_rank, d.device_id),
    )
    for dev in optional:
        price_ok = (
            dev.max_grid_price_ct_kwh is not None
            and inputs.tariff_ct_kwh <= dev.max_grid_price_ct_kwh
        )
        desired_max = min(dev.nominal_power_w, dev.max_power_w)
        if price_ok:
            target = desired_max
            surplus_w = max(0.0, surplus_w - target)
            rules.append(f"ALLOC_opt_price_{dev.device_id}")
        elif surplus_w >= max(dev.min_power_w, 1.0):
            target = min(desired_max, surplus_w)
            surplus_w = max(0.0, surplus_w - target)
            rules.append(f"ALLOC_opt_pv_{dev.device_id}")
        else:
            target = 0.0
        allocations[dev.device_id] = target

    if hysteresis is not None:
        for dev in controllable:
            allocations[dev.device_id] = hysteresis.apply(
                dev, allocations[dev.device_id], now_monotonic_s
            )

    return allocations, rules
