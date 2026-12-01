"""Phase-2-Gate (ML): Features – horizontsichere Lags, kein Leakage.

Prüft:
- horizon_safe_lag_hours liefert nur Lags >= H.
- Trainings- und Inferenz-Feature-Matrix sind identisch (gleiche Spalten).
- Kein lag_1h im 48h-Horizont.
- Wetter-Features sind klassenspezifisch.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from hems.forecast_ml.config import ForecastDeviceClass
from hems.forecast_ml.data_loader import SeriesPoint, WeatherForecastPoint
from hems.forecast_ml.features import (
    build_feature_rows,
    feature_names,
    horizon_safe_lag_hours,
)

TZ = ZoneInfo("Europe/Berlin")


def test_horizon_safe_lags_never_below_horizon() -> None:
    for horizon in (24, 48):
        lags = horizon_safe_lag_hours(horizon)
        assert all(lag >= horizon for lag in lags)
        assert horizon in lags
        assert 168 in lags  # Vorwoche


def test_no_lag_1h_in_48h_horizon() -> None:
    names = feature_names(48, ForecastDeviceClass.PV_GENERATION)
    assert "lag_48h" in names
    assert "lag_1h" not in names


def test_feature_matrix_train_and_inference_identical() -> None:
    """Training und 48h-Inferenz nutzen exakt dieselben Feature-Spalten."""
    base = datetime(2024, 2, 1, tzinfo=UTC)
    history = [
        SeriesPoint(timestamp_utc=base + timedelta(days=offset), value=1000.0 + offset)
        for offset in range(10)
    ]
    weather = [
        WeatherForecastPoint(
            timestamp_utc=base + timedelta(days=8),
            temperature_c=20.0,
            cloud_coverage_pct=10.0,
            irradiance_w_m2=500.0,
        )
    ]
    # Trainings-Zielzeitpunkt (Tag 9) und Inferenz-Zielzeitpunkt (Tag 9).
    target = [base + timedelta(days=9)]
    train_rows = build_feature_rows(
        history=history,
        target_timestamps=target,
        horizon_hours=48,
        device_class=ForecastDeviceClass.PV_GENERATION,
        tz=TZ,
        weather=weather,
    )
    infer_rows = build_feature_rows(
        history=history,
        target_timestamps=target,
        horizon_hours=48,
        device_class=ForecastDeviceClass.PV_GENERATION,
        tz=TZ,
        weather=weather,
    )
    assert train_rows == infer_rows
    assert sorted(train_rows[0].keys()) == feature_names(48, ForecastDeviceClass.PV_GENERATION)


def test_weather_features_are_device_specific() -> None:
    base = datetime(2024, 2, 1, tzinfo=UTC)
    weather = [
        WeatherForecastPoint(
            timestamp_utc=base, temperature_c=18.0, cloud_coverage_pct=80.0, irradiance_w_m2=50.0
        )
    ]
    pv = build_feature_rows(
        history=[],
        target_timestamps=[base],
        horizon_hours=48,
        device_class=ForecastDeviceClass.PV_GENERATION,
        tz=TZ,
        weather=weather,
    )[0]
    heat = build_feature_rows(
        history=[],
        target_timestamps=[base],
        horizon_hours=48,
        device_class=ForecastDeviceClass.HEAT_PUMP,
        tz=TZ,
        weather=weather,
    )[0]
    assert "irradiance_w_m2" in pv and "cloud_coverage_pct" in pv
    assert "temperature_c" not in pv
    assert "temperature_c" in heat
    assert "irradiance_w_m2" not in heat
    assert pv["irradiance_w_m2"] == 50.0


def test_lag_values_come_from_past() -> None:
    """lag_48h eines Ziels entspricht dem Wert 48h davor."""
    base = datetime(2024, 2, 1, tzinfo=UTC)
    history = [
        SeriesPoint(timestamp_utc=base + timedelta(hours=h), value=float(h)) for h in range(200)
    ]
    target = base + timedelta(hours=100)
    row = build_feature_rows(
        history=history,
        target_timestamps=[target],
        horizon_hours=48,
        device_class=ForecastDeviceClass.BASELOAD,
        tz=TZ,
    )[0]
    assert row["lag_48h"] == 52.0  # 100 - 48
    assert row["lag_168h"] == 0.0  # 100 - 168 < 0 -> nicht verfügbar


def test_seasonal_and_holiday_features() -> None:
    """Jahreszeit (doy_sin/cos) und bundeseinheitliche Feiertage (is_holiday) werden kodiert."""
    summer = datetime(2026, 6, 21, 12, 0, tzinfo=UTC)
    christmas = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    good_friday_2026 = datetime(2026, 4, 3, 12, 0, tzinfo=UTC)  # Karfreitag 2026 (Ostern 5.4.)
    regular_day = datetime(2026, 4, 2, 12, 0, tzinfo=UTC)

    rows = build_feature_rows(
        history=[],
        target_timestamps=[summer, christmas, good_friday_2026, regular_day],
        horizon_hours=48,
        device_class=ForecastDeviceClass.PV_GENERATION,
        tz=TZ,
    )
    assert "doy_sin" in rows[0] and "doy_cos" in rows[0]
    # Sommer vs. Winter haben entgegengesetzte doy_cos-Vorzeichen
    assert rows[0]["doy_cos"] < 0.0
    assert rows[1]["doy_cos"] > 0.0
    assert rows[0]["is_holiday"] == 0.0
    assert rows[1]["is_holiday"] == 1.0  # 1. Weihnachtstag
    assert rows[2]["is_holiday"] == 1.0  # Karfreitag 2026
    assert rows[3]["is_holiday"] == 0.0  # Gründonnerstag (kein Feiertag)
    assert rows[0]["solar_elevation"] > rows[1]["solar_elevation"] > 0.0


def test_heating_degree_feature_for_heat_pump() -> None:
    base = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
    weather = [WeatherForecastPoint(timestamp_utc=base, temperature_c=2.0)]
    row = build_feature_rows(
        history=[],
        target_timestamps=[base],
        horizon_hours=48,
        device_class=ForecastDeviceClass.HEAT_PUMP,
        tz=TZ,
        weather=weather,
    )[0]
    assert row["heating_degree"] == 14.0  # 16.0 - 2.0
