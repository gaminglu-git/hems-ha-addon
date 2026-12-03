"""Asynchroner Wetter-Client (Open-Meteo Archive & Forecast, ML_GAPS.local.md).

Liefert stündliche Wetter- & Solarstrahlungsdaten (``temperature_2m``,
``cloud_cover``, ``shortwave_radiation``) als ``WeatherForecastPoint``-Liste
für ``forecast_ml`` ohne HACS-Abhängigkeit und ohne API-Key.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

import httpx

from hems.forecast_ml.data_loader import WeatherForecastPoint

logger = logging.getLogger(__name__)

_OPEN_METEO_ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
_OPEN_METEO_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
_HOURLY_VARS = "temperature_2m,cloud_cover,shortwave_radiation"


def _parse_open_meteo_hourly(payload: Any) -> list[WeatherForecastPoint]:
    if not isinstance(payload, dict):
        return []
    hourly = payload.get("hourly")
    if not isinstance(hourly, dict):
        return []
    times = hourly.get("time")
    if not isinstance(times, list):
        return []
    temps = hourly.get("temperature_2m") or []
    clouds = hourly.get("cloud_cover") or []
    rads = hourly.get("shortwave_radiation") or []
    points: list[WeatherForecastPoint] = []
    for idx, raw_ts in enumerate(times):
        try:
            dt = datetime.fromisoformat(str(raw_ts))
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        else:
            dt = dt.astimezone(UTC)
        temp = float(temps[idx]) if idx < len(temps) and temps[idx] is not None else None
        cloud = float(clouds[idx]) if idx < len(clouds) and clouds[idx] is not None else None
        rad = float(rads[idx]) if idx < len(rads) and rads[idx] is not None else None
        points.append(
            WeatherForecastPoint(
                timestamp_utc=dt,
                temperature_c=temp,
                cloud_coverage_pct=cloud,
                irradiance_w_m2=rad,
            )
        )
    return points


class OpenMeteoWeatherClient:
    """Nicht-blockierender Open-Meteo-Client für Historie (Training) & Vorhersage."""

    def __init__(self, latitude: float = 52.52, longitude: float = 13.41) -> None:
        self._lat = latitude
        self._lon = longitude

    async def fetch_archive(self, start: datetime, end: datetime) -> list[WeatherForecastPoint]:
        """Lädt historische Stundenwerte (ERA5/Archive) für das ML-Training."""
        params = {
            "latitude": self._lat,
            "longitude": self._lon,
            "start_date": start.astimezone(UTC).strftime("%Y-%m-%d"),
            "end_date": end.astimezone(UTC).strftime("%Y-%m-%d"),
            "hourly": _HOURLY_VARS,
            "timezone": "UTC",
        }
        return await self._get_points(_OPEN_METEO_ARCHIVE_URL, params)

    async def fetch_forecast(self, forecast_days: int = 2) -> list[WeatherForecastPoint]:
        """Lädt stündliche Solar-/Wetterprognose."""
        params = {
            "latitude": self._lat,
            "longitude": self._lon,
            "hourly": _HOURLY_VARS,
            "forecast_days": max(1, min(7, forecast_days)),
            "timezone": "UTC",
        }
        return await self._get_points(_OPEN_METEO_FORECAST_URL, params)

    async def _get_points(self, url: str, params: dict[str, Any]) -> list[WeatherForecastPoint]:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(url, params=params)
                response.raise_for_status()
                return _parse_open_meteo_hourly(response.json())
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Open-Meteo request to %s failed: %s", url, exc)
            return []
