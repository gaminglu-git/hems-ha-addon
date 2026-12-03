"""Feature-Engineering pro Geräteklasse (Phase 2, FA-02.2/FA-03.4).

Zentrale Regel (Khaki-Anforderung): **horizontsichere Lags**. Für einen
Prognosehorizont von ``H`` Stunden darf ein Feature zum Zielzeitpunkt ``t``
ausschließlich Werte aus ``t - lag`` mit ``lag >= H`` verwenden. Dann ist der
Value für jeden ``t`` im Horizont (``t <= now + H``) zum Prognosezeitpunkt
``now`` bereits real verfügbar – Training und 48h-Inferenz nutzen exakt
dieselbe Feature-Matrix (kein Leakage, kein Train/Serve-Mismatch).

Wetter-Kovariaten werden klassenspezifisch beigemischt (PV: Bewölkung +
Strahlung; heat_pump: Temperatur; baseload/ev/battery: moderat).
"""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

from hems.forecast_ml.config import ForecastDeviceClass
from hems.forecast_ml.data_loader import SeriesPoint, WeatherForecastPoint

# Klassen-spezifische Wetter-Gewichtung (nur Auswahl, Werte kommen aus HA).
_WEATHER_RELEVANT: dict[ForecastDeviceClass, frozenset[str]] = {
    ForecastDeviceClass.PV_GENERATION: frozenset({"irradiance_w_m2", "cloud_coverage_pct"}),
    ForecastDeviceClass.HEAT_PUMP: frozenset({"temperature_c", "solar_elevation"}),
    ForecastDeviceClass.BASELOAD: frozenset({"temperature_c", "solar_elevation"}),
    ForecastDeviceClass.EV_CHARGER: frozenset(),
    ForecastDeviceClass.BATTERY: frozenset(),
    ForecastDeviceClass.APPLIANCE_FLEXIBLE: frozenset({"temperature_c"}),
}


def horizon_safe_lag_hours(horizon_hours: int) -> list[int]:
    """Liefert die erlaubten Lag-Stunden für einen gegebenen Horizont.

    Für H=48: [48, 72, 168] (2 Tage, 3 Tage, Vorwoche). Für H=24: [24, 48, 168].
    Alle Lags sind >= H, also für den gesamten Horizont verfügbar.
    """
    return sorted({horizon_hours, horizon_hours + 24, 168})


def _lookup_by_ts(points: list[SeriesPoint]) -> dict[datetime, float]:
    """Baut eine Index-Map auf Minuten-Auflösung (UTC) für O(1)-Lag-Lookups."""
    return {point.timestamp_utc.replace(second=0, microsecond=0): point.value for point in points}


def _nearest(values: dict[datetime, float], ts: datetime, window_hours: int = 1) -> float | None:
    """Sucht den nächsten Wert innerhalb von ``window_hours`` um ``ts``."""
    key = ts.replace(second=0, microsecond=0)
    for offset in range(0, window_hours * 60 + 1, 15):
        for candidate in (key - timedelta(minutes=offset), key + timedelta(minutes=offset)):
            if candidate in values:
                return values[candidate]
    return None


def _roll_mean(values: dict[datetime, float], ts: datetime, window_hours: int) -> float | None:
    """Gleitender Mittelwert über [ts-lag-window, ts-lag], lag=window (horizontsicher)."""
    collected: list[float] = []
    for step in range(window_hours):
        point_ts = ts - timedelta(hours=step + 1)
        value = _nearest(values, point_ts)
        if value is not None:
            collected.append(value)
    return sum(collected) / len(collected) if collected else None


def build_feature_rows(
    *,
    history: list[SeriesPoint],
    target_timestamps: list[datetime],
    horizon_hours: int,
    device_class: ForecastDeviceClass,
    tz: ZoneInfo,
    weather: list[WeatherForecastPoint] | None = None,
) -> list[dict[str, float]]:
    """Baut die Feature-Matrix für gegebene Zielzeitpunkte.

    ``target_timestamps`` sind entweder historische Zielpunkte (Training) oder
    zukünftige Slots (Inferenz). Die Features sind für beide Fälle identisch,
    weil alle Lags ``>= horizon_hours`` sind.
    """
    values = _lookup_by_ts(history)
    lags = horizon_safe_lag_hours(horizon_hours)
    weather_map = {
        point.timestamp_utc.replace(second=0, microsecond=0): point for point in (weather or [])
    }
    relevant_weather = _WEATHER_RELEVANT.get(device_class, frozenset())

    rows: list[dict[str, float]] = []
    for ts in target_timestamps:
        local = ts.astimezone(tz)
        yday = float(local.timetuple().tm_yday)
        row: dict[str, float] = {
            "hour_sin": _sin(local.hour + local.minute / 60.0, 24.0),
            "hour_cos": _cos(local.hour + local.minute / 60.0, 24.0),
            "dow_sin": _sin(float(local.weekday()), 7.0),
            "dow_cos": _cos(float(local.weekday()), 7.0),
            "doy_sin": _sin(yday, 365.25),
            "doy_cos": _cos(yday, 365.25),
            "is_weekend": 1.0 if local.weekday() >= 5 else 0.0,
            "is_holiday": 1.0 if _is_de_holiday(local.date()) else 0.0,
        }
        # Horizontsichere Lags (kein lag_1h im 48h-Horizont).
        for lag in lags:
            value = _nearest(values, ts - timedelta(hours=lag))
            row[f"lag_{lag}h"] = value if value is not None else 0.0
        # Horizontsicherer gleitender Durchschnitt über 24h, verschoben um H.
        roll = _roll_mean(values, ts - timedelta(hours=horizon_hours), 24)
        row["roll24_shifted"] = roll if roll is not None else 0.0

        # Wetter (nur relevante Kanäle, 0.0 wenn nicht verfügbar).
        wp = weather_map.get(ts.replace(second=0, microsecond=0))
        for channel in ("temperature_c", "cloud_coverage_pct", "irradiance_w_m2"):
            if channel in relevant_weather:
                raw = getattr(wp, channel) if wp is not None else None
                row[channel] = float(raw) if raw is not None else 0.0
        if device_class is ForecastDeviceClass.PV_GENERATION:
            row["solar_elevation"] = _solar_elevation_proxy(local)
        if device_class in (ForecastDeviceClass.HEAT_PUMP, ForecastDeviceClass.BASELOAD):
            temp = row.get("temperature_c")
            has_temp = wp is not None and wp.temperature_c is not None and temp is not None
            row["heating_degree"] = max(0.0, 16.0 - temp) if has_temp else 0.0
        rows.append(row)
    return rows


def _sin(value: float, period: float) -> float:
    return math.sin(2.0 * math.pi * value / period)


def _cos(value: float, period: float) -> float:
    return math.cos(2.0 * math.pi * value / period)


def _solar_elevation_proxy(local_dt: datetime) -> float:
    """Deterministische Sonnenstands-Approximation [0..1] für Mitteleuropa (~50°N)."""
    doy = local_dt.timetuple().tm_yday
    lat_rad = math.radians(50.0)
    decl_rad = math.radians(23.44) * math.sin(2.0 * math.pi * (doy - 81) / 365.25)
    hour_f = local_dt.hour + local_dt.minute / 60.0
    solar_noon = 13.0 if local_dt.dst() else 12.2
    hour_angle = math.radians(15.0 * (hour_f - solar_noon))
    sin_alt = (
        math.sin(lat_rad) * math.sin(decl_rad)
        + math.cos(lat_rad) * math.cos(decl_rad) * math.cos(hour_angle)
    )
    return max(0.0, sin_alt)


@lru_cache(maxsize=32)
def _de_holidays_for_year(year: int) -> frozenset[date]:
    """Berechnet bundeseinheitliche deutsche Feiertage (ohne externe Pakete)."""
    # Anonymer gregorianischer Osteralgorithmus (Meeus/Jones/Butcher).
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    el = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * el) // 451
    month = (h + el - 7 * m + 114) // 31
    day = ((h + el - 7 * m + 114) % 31) + 1
    easter = date(year, month, day)
    return frozenset(
        {
            date(year, 1, 1),  # Neujahr
            easter - timedelta(days=2),  # Karfreitag
            easter + timedelta(days=1),  # Ostermontag
            date(year, 5, 1),  # Tag der Arbeit
            easter + timedelta(days=39),  # Christi Himmelfahrt
            easter + timedelta(days=50),  # Pfingstmontag
            date(year, 10, 3),  # Tag der Deutschen Einheit
            date(year, 12, 25),  # 1. Weihnachtstag
            date(year, 12, 26),  # 2. Weihnachtstag
        }
    )


def _is_de_holiday(d: date) -> bool:
    return d in _de_holidays_for_year(d.year)


def feature_names(
    horizon_hours: int, device_class: ForecastDeviceClass
) -> list[str]:
    """Stabile, sortierte Feature-Namen (für Training/Inferenz-Konsistenz)."""
    rows = build_feature_rows(
        history=[],
        target_timestamps=[datetime(2024, 1, 1, tzinfo=UTC)],
        horizon_hours=horizon_hours,
        device_class=device_class,
        tz=ZoneInfo("UTC"),
    )
    return sorted(rows[0].keys())
