"""Vorverarbeitung & Feature-Engineering (Phase 1, FA-03).

Reine, deterministische Kernfunktionen (sync, gut testbar). Die öffentliche
``PreprocessPipeline`` kapselt sie in ``asyncio.to_thread``-Wrapper, damit die
CPU-lastige Verarbeitung **niemals** den Event-Loop (und damit den §14a-Regelkern
oder MQTT) blockiert.

Behandelt:
- ``total_increasing``-Zähler → Intervall-Differenzen (FA-03.1)
- Zähler-Resets, negative Ausreißer, Spike-Despiking (FA-03.1/03.3)
- Resampling auf ein einheitliches Raster (15/60 min, FA-03.2)
- Lücken-Imputation (FA-03.3)
- Zeit-Features inkl. zyklischer sin/cos-Kodierung (FA-03.4)
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from hems.forecast_ml.data_loader import SeriesPoint

# Energievergleich: Einheitenfaktoren auf Wh.
_ENERGY_TO_WH: dict[str, float] = {"Wh": 1.0, "kWh": 1000.0, "MWh": 1_000_000.0}

# Robustes Spike-Threshold (MAD-basiert); Werte darüber gelten als Ausreißer.
_SPIKE_MAD_FACTOR = 12.0
_SPIKE_MIN_ABS = 1.0


@dataclass(frozen=True)
class GridSeries:
    """Auf ein Raster gezogene Reihe; ``values`` kann ``None`` für Lücken enthalten."""

    timestamps: list[datetime]
    values: list[float | None]


def _to_wh(value: float, unit: str) -> float:
    factor = _ENERGY_TO_WH.get(unit)
    if factor is None:
        raise ValueError(f"unsupported energy unit: {unit!r}")
    return value * factor


def _median(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return ordered[mid]
    return 0.5 * (ordered[mid - 1] + ordered[mid])


def _mad(values: list[float], center: float) -> float:
    if not values:
        return 0.0
    return _median([abs(value - center) for value in values])


def despike(values: list[float]) -> tuple[list[float], int]:
    """Entfernt isolierte Extremausreißer (MAD-basiert); gibt (Werte, Anzahl) zurück."""
    if len(values) < 3:
        return list(values), 0
    center = _median(values)
    spread = _mad(values, center)
    # Floor verhindert Division-/Nullschwellen bei fast-konstanten Reihen.
    threshold = max(_SPIKE_MIN_ABS, _SPIKE_MAD_FACTOR * spread)
    cleaned: list[float] = []
    removed = 0
    for value in values:
        if abs(value - center) > threshold:
            cleaned.append(center)
            removed += 1
        else:
            cleaned.append(value)
    return cleaned, removed


def energy_to_power(
    points: list[SeriesPoint],
    *,
    input_unit: str = "Wh",
    max_gap_seconds: float = 7200.0,
) -> list[SeriesPoint]:
    """Wandelt kumulative Energie in durchschnittliche Leistung (W) je Intervall.

    - Differenzbildung aufeinanderfolgender Zählerstände (FA-03.1).
    - Zähler-Reset / negativer Sprung: Intervall wird verworfen (FA-03.1).
    - Zu große Zeitlücke (> ``max_gap_seconds``): Intervall verworfen, da der
      Mittelwert sonst massiv verfälscht würde (fehlende Zeitstempel, FA-03.3).
    - ``input_unit`` in {Wh, kWh, MWh}; Ergebnis in Watt (W).
    """
    ordered = sorted(points, key=lambda item: item.timestamp_utc)
    power_points: list[SeriesPoint] = []
    for previous, current in zip(ordered, ordered[1:], strict=False):
        delta_wh = _to_wh(current.value, input_unit) - _to_wh(previous.value, input_unit)
        gap_s = (current.timestamp_utc - previous.timestamp_utc).total_seconds()
        if gap_s <= 0.0 or gap_s > max_gap_seconds:
            continue
        if delta_wh < 0.0:  # Zähler-Reset oder negativer Ausreißer
            continue
        avg_power_w = delta_wh / (gap_s / 3600.0)
        power_points.append(
            SeriesPoint(timestamp_utc=current.timestamp_utc, value=avg_power_w)
        )
    return power_points


def _floor_to_grid(ts: datetime, grid_minutes: int) -> datetime:
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    seconds = int((ts - epoch).total_seconds())
    step = grid_minutes * 60
    floored = (seconds // step) * step
    return epoch.fromtimestamp(floored, tz=UTC)


def resample(
    points: list[SeriesPoint],
    *,
    grid_minutes: int,
    start_utc: datetime,
    end_utc: datetime,
    aggregation: str = "mean",
) -> GridSeries:
    """Resampelt eine Reihe auf ein gleichmäßiges Raster (FA-03.2)."""
    if grid_minutes not in (15, 60):
        raise ValueError("grid_minutes must be 15 or 60")
    step_seconds = grid_minutes * 60
    start = _floor_to_grid(start_utc, grid_minutes)
    end = _floor_to_grid(end_utc, grid_minutes)
    buckets: dict[datetime, list[float]] = {}
    for point in points:
        key = _floor_to_grid(point.timestamp_utc, grid_minutes)
        if key < start or key > end:
            continue
        buckets.setdefault(key, []).append(point.value)

    timestamps: list[datetime] = []
    cursor = start
    while cursor <= end:
        timestamps.append(cursor)
        cursor = cursor.fromtimestamp(cursor.timestamp() + step_seconds, tz=UTC)

    values: list[float | None] = []
    for ts in timestamps:
        bucket = buckets.get(ts)
        if not bucket:
            values.append(None)
        elif aggregation == "mean":
            values.append(sum(bucket) / len(bucket))
        elif aggregation == "sum":
            values.append(sum(bucket))
        elif aggregation == "max":
            values.append(max(bucket))
        else:
            raise ValueError(f"unsupported aggregation: {aggregation!r}")
    return GridSeries(timestamps=timestamps, values=values)


def impute_gaps(
    grid: GridSeries, *, max_consecutive: int = 4
) -> tuple[list[float], int]:
    """Füllt Lücken: lineare Interpolation, sonst Vorwärts-/Rückwärtsfüllung.

    ``max_consecutive`` begrenzt die Zahl aufeinanderfolgender interpolierter
    Slots; längere Lücken werden mit dem letzten gültigen Wert
    (Vorwärtsfüllung) bzw. dem ersten Wert gefüllt. Gibt (Werte, Anzahl gefüllt).
    """
    values = grid.values
    n = len(values)
    filled: list[float | None] = list(values)
    imputed = 0

    # Lineare Interpolation für kurze Lücken.
    i = 0
    while i < n:
        if filled[i] is not None:
            i += 1
            continue
        gap_start = i
        while i < n and filled[i] is None:
            i += 1
        gap_end = i  # exklusiv
        gap_len = gap_end - gap_start
        left = filled[gap_start - 1] if gap_start > 0 else None
        right = filled[gap_end] if gap_end < n else None
        if left is not None and right is not None and gap_len <= max_consecutive:
            for offset in range(gap_len):
                frac = (offset + 1) / (gap_len + 1)
                filled[gap_start + offset] = left + (right - left) * frac
                imputed += 1
        # Längere Lücken bleiben vorerst None (spätere Füllung).

    # Vorwärts-/Rückwärtsfüllung für verbleibende Lücken.
    last: float | None = None
    for idx in range(n):
        if filled[idx] is None:
            if last is not None:
                filled[idx] = last
                imputed += 1
        else:
            last = filled[idx]
    first_valid = next((v for v in filled if v is not None), 0.0)
    for idx in range(n):
        if filled[idx] is None:
            filled[idx] = first_valid
            imputed += 1

    return [float(v) for v in filled], imputed


def time_features(timestamps: list[datetime], tz: ZoneInfo) -> dict[str, list[float]]:
    """Zeit-Features inkl. zyklischer sin/cos-Kodierung (FA-03.4)."""
    hour_sin: list[float] = []
    hour_cos: list[float] = []
    dow_sin: list[float] = []
    dow_cos: list[float] = []
    hour: list[float] = []
    weekday: list[float] = []
    is_weekend: list[float] = []
    for ts in timestamps:
        local = ts.astimezone(tz)
        h = local.hour + local.minute / 60.0
        hour.append(h)
        wd = float(local.weekday())
        weekday.append(wd)
        is_weekend.append(1.0 if local.weekday() >= 5 else 0.0)
        hour_sin.append(math.sin(2.0 * math.pi * h / 24.0))
        hour_cos.append(math.cos(2.0 * math.pi * h / 24.0))
        dow_sin.append(math.sin(2.0 * math.pi * wd / 7.0))
        dow_cos.append(math.cos(2.0 * math.pi * wd / 7.0))
    return {
        "hour": hour,
        "weekday": weekday,
        "is_weekend": is_weekend,
        "hour_sin": hour_sin,
        "hour_cos": hour_cos,
        "dow_sin": dow_sin,
        "dow_cos": dow_cos,
    }


class PreprocessPipeline:
    """Async-Kapselung der CPU-lastigen Vorverarbeitung via ``asyncio.to_thread``."""

    async def energy_to_power(
        self, points: list[SeriesPoint], *, input_unit: str = "Wh"
    ) -> list[SeriesPoint]:
        return await asyncio.to_thread(energy_to_power, points, input_unit=input_unit)

    async def resample(
        self,
        points: list[SeriesPoint],
        *,
        grid_minutes: int,
        start_utc: datetime,
        end_utc: datetime,
    ) -> GridSeries:
        return await asyncio.to_thread(
            resample,
            points,
            grid_minutes=grid_minutes,
            start_utc=start_utc,
            end_utc=end_utc,
        )

    async def impute(self, grid: GridSeries) -> tuple[list[float], int]:
        return await asyncio.to_thread(impute_gaps, grid)

    async def time_features(
        self, timestamps: list[datetime], tz: ZoneInfo
    ) -> dict[str, list[float]]:
        return await asyncio.to_thread(time_features, timestamps, tz)