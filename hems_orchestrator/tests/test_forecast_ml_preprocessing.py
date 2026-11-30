"""Phase-1-Gate (ML): Vorverarbeitung (FA-03).

Fokus laut Anforderung:
- total_increasing-Differenzbildung inkl. Zähler-Reset und fehlenden Zeitstempeln.
- Resampling auf 15/60-min-Raster.
- Lücken-Imputation.
- Zeit-Features (zyklisch).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from hems.forecast_ml.data_loader import SeriesKind, SeriesPoint
from hems.forecast_ml.preprocessing import (
    PreprocessPipeline,
    despike,
    energy_to_power,
    impute_gaps,
    resample,
    time_features,
)

TZ = ZoneInfo("Europe/Berlin")


def _p(minute_offset: float, value: float, base: datetime) -> SeriesPoint:
    return SeriesPoint(timestamp_utc=base + timedelta(minutes=minute_offset), value=value)


# --- FA-03.1: Differenzbildung --------------------------------------------------


def test_energy_to_power_basic_differences() -> None:
    """Zwei kWh-Schritte pro Stunde ergeben 2000 W mittlere Leistung."""
    base = datetime(2024, 1, 1, tzinfo=UTC)
    points = [_p(0, 0.0, base), _p(60, 2.0, base), _p(120, 4.0, base)]
    power = energy_to_power(points, input_unit="kWh")
    assert len(power) == 2
    assert all(abs(point.value - 2000.0) < 1e-6 for point in power)
    assert power[0].timestamp_utc == base + timedelta(minutes=60)


def test_energy_to_power_handles_counter_reset() -> None:
    """Negativer Sprung (Zähler-Reset) verwirft das betroffene Intervall."""
    base = datetime(2024, 1, 1, tzinfo=UTC)
    # 0 -> 5 -> 1 (Reset) -> 3 : Intervall 5->1 wird verworfen.
    points = [_p(0, 0.0, base), _p(60, 5.0, base), _p(120, 1.0, base), _p(180, 3.0, base)]
    power = energy_to_power(points, input_unit="kWh")
    # Erwartet: 0->5 (5000 W) und 1->3 (2000 W); Reset 5->1 entfällt.
    assert len(power) == 2
    assert abs(power[0].value - 5000.0) < 1e-6
    assert abs(power[1].value - 2000.0) < 1e-6


def test_energy_to_power_skips_missing_timestamp_gap() -> None:
    """Zu große Zeitlücke (fehlender Zeitstempel) wird nicht als Mittel gewertet."""
    base = datetime(2024, 1, 1, tzinfo=UTC)
    # 0->600 (10h) verworfen (gap zu gross); 600->660 (1h, 2kWh) = 2000 W.
    points = [_p(0, 0.0, base), _p(600, 10.0, base), _p(660, 12.0, base)]
    power = energy_to_power(points, input_unit="kWh", max_gap_seconds=7200.0)
    # 0->600 (10h) verworfen (gap zu gross); 600->660 (1h, 2kWh) = 2000 W.
    assert len(power) == 1
    assert abs(power[0].value - 2000.0) < 1e-6


def test_energy_to_power_unit_conversion_wh() -> None:
    base = datetime(2024, 1, 1, tzinfo=UTC)
    points = [_p(0, 0.0, base), _p(60, 1000.0, base)]  # 1000 Wh in 1 h
    power = energy_to_power(points, input_unit="Wh")
    assert abs(power[0].value - 1000.0) < 1e-6


def test_energy_to_power_rejects_unknown_unit() -> None:
    base = datetime(2024, 1, 1, tzinfo=UTC)
    with pytest.raises(ValueError):
        energy_to_power([_p(0, 0.0, base), _p(60, 1.0, base)], input_unit="joules")


# --- FA-03.2: Resampling --------------------------------------------------------


def test_resample_to_60min_grid_with_gaps() -> None:
    base = datetime(2024, 1, 1, 0, 0, tzinfo=UTC)
    points = [_p(0, 100.0, base), _p(30, 200.0, base)]  # beide in Stunde 0
    grid = resample(
        points,
        grid_minutes=60,
        start_utc=base,
        end_utc=base + timedelta(hours=2),
    )
    assert grid.timestamps == [base, base + timedelta(hours=1), base + timedelta(hours=2)]
    assert grid.values[0] == 150.0  # Mittel aus 100 & 200
    assert grid.values[1] is None
    assert grid.values[2] is None


def test_resample_to_15min_grid() -> None:
    base = datetime(2024, 1, 1, 0, 0, tzinfo=UTC)
    points = [_p(0, 60.0, base), _p(15, 120.0, base), _p(45, 180.0, base)]
    grid = resample(points, grid_minutes=15, start_utc=base, end_utc=base + timedelta(minutes=45))
    assert len(grid.timestamps) == 4
    assert grid.values[0] == 60.0
    assert grid.values[1] == 120.0
    assert grid.values[2] is None
    assert grid.values[3] == 180.0


def test_resample_rejects_invalid_grid() -> None:
    base = datetime(2024, 1, 1, tzinfo=UTC)
    with pytest.raises(ValueError):
        resample([], grid_minutes=30, start_utc=base, end_utc=base)


# --- FA-03.3: Imputation --------------------------------------------------------


def test_impute_short_gap_linear() -> None:
    base = datetime(2024, 1, 1, tzinfo=UTC)
    grid = resample(
        [],
        grid_minutes=60,
        start_utc=base,
        end_utc=base + timedelta(hours=3),
    )
    # Werte manuell setzen: 0, None, None, 300 -> lineare Interpolation.
    grid.values[0] = 0.0
    grid.values[3] = 300.0
    filled, imputed = impute_gaps(grid, max_consecutive=4)
    assert imputed == 2
    assert filled == [0.0, 100.0, 200.0, 300.0]


def test_impute_long_gap_uses_forward_fill() -> None:
    base = datetime(2024, 1, 1, tzinfo=UTC)
    grid = resample([], grid_minutes=60, start_utc=base, end_utc=base + timedelta(hours=4))
    grid.values[0] = 50.0
    # 5er-Lücke > max_consecutive -> Vorwärtsfüllung mit 50.0.
    filled, imputed = impute_gaps(grid, max_consecutive=2)
    assert imputed == 4
    assert filled == [50.0, 50.0, 50.0, 50.0, 50.0]


# --- FA-03.4: Zeit-Features -----------------------------------------------------


def test_time_features_weekend_and_cyclic() -> None:
    # 2024-01-06 ist ein Samstag; 11:00 UTC = 12:00 Ortszeit (Berlin, UTC+1).
    sat = datetime(2024, 1, 6, 11, 0, tzinfo=UTC)
    features = time_features([sat], TZ)
    assert features["is_weekend"] == [1.0]
    assert features["weekday"] == [5.0]
    # sin/cos bei 12:00 (Mittag) -> hour_sin ~ 0, hour_cos ~ -1.
    assert abs(features["hour_sin"][0]) < 1e-9
    assert abs(features["hour_cos"][0] + 1.0) < 1e-9


# --- despike --------------------------------------------------------------------


def test_despike_removes_isolated_outlier() -> None:
    values = [100.0, 101.0, 99.0, 5000.0, 100.0, 102.0]
    cleaned, removed = despike(values)
    assert removed == 1
    assert max(cleaned) < 200.0


# --- Async-Wrapper (to_thread) --------------------------------------------------


async def test_pipeline_wrappers_run_without_blocking() -> None:
    base = datetime(2024, 1, 1, tzinfo=UTC)
    pipeline = PreprocessPipeline()
    points = [_p(0, 0.0, base), _p(60, 1.0, base)]
    power = await pipeline.energy_to_power(points, input_unit="kWh")
    assert abs(power[0].value - 1000.0) < 1e-6
    grid = await pipeline.resample(
        power, grid_minutes=60, start_utc=base, end_utc=base + timedelta(hours=1)
    )
    filled, _ = await pipeline.impute(grid)
    assert filled[0] == 1000.0
    feats = await pipeline.time_features([base], TZ)
    assert "hour_sin" in feats


def test_series_kind_enum() -> None:
    assert SeriesKind.POWER.value == "power"
    assert SeriesKind.ENERGY.value == "energy"