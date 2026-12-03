"""Tests für OpenMeteoWeatherClient, ML-Feature-Relevanz & EMHASS-PV-Vektor."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import respx

from hems.config import AppConfig
from hems.forecast_ml.config import ForecastDeviceClass
from hems.forecast_ml.features import _WEATHER_RELEVANT
from hems.io.emhass_client import build_runtimeparams
from hems.io.weather_client import OpenMeteoWeatherClient
from hems.models import SystemInputs


def test_weather_relevant_features_include_physical_covariates() -> None:
    assert "irradiance_w_m2" in _WEATHER_RELEVANT[ForecastDeviceClass.PV_GENERATION]
    assert "solar_elevation" in _WEATHER_RELEVANT[ForecastDeviceClass.HEAT_PUMP]
    assert "solar_elevation" in _WEATHER_RELEVANT[ForecastDeviceClass.BASELOAD]


@respx.mock
async def test_open_meteo_archive_and_forecast_parsing() -> None:
    respx.get("https://archive-api.open-meteo.com/v1/archive").mock(
        return_value=httpx.Response(
            200,
            json={
                "hourly": {
                    "time": ["2026-11-15T11:00", "2026-11-15T12:00"],
                    "temperature_2m": [8.5, 9.2],
                    "cloud_cover": [35, 20],
                    "shortwave_radiation": [310.0, 420.0],
                }
            },
        )
    )
    client = OpenMeteoWeatherClient(latitude=52.52, longitude=13.41)
    pts = await client.fetch_archive(
        datetime(2026, 11, 15, 0, 0, tzinfo=UTC),
        datetime(2026, 11, 15, 23, 0, tzinfo=UTC),
    )
    assert len(pts) == 2
    assert pts[0].temperature_c == 8.5
    assert pts[1].irradiance_w_m2 == 420.0
    assert pts[1].cloud_coverage_pct == 20.0


def test_build_runtimeparams_uses_pv_forecast_vector_when_provided() -> None:
    cfg = AppConfig()
    inputs = SystemInputs(
        p_grid_before_w=0.0,
        p_pv_w=1200.0,
        p_house_base_w=600.0,
        soc_battery_pct=50.0,
        soc_ev_pct=40.0,
        ev_connected=False,
        t_buffer_c=50.0,
        tariff_ct_kwh=30.0,
        co2_intensity_g_kwh=200.0,
        dso_14a_active=False,
        dso_14a_limit_w=4200.0,
        eeg_feedin_limit_pct=60.0,
    )
    default_params = build_runtimeparams(inputs, cfg)
    assert default_params["pv_power_forecast"] == [1200.0] * 24

    vec = [float(i * 100) for i in range(1, 25)]
    with_pv = build_runtimeparams(inputs, cfg, pv_forecast_w=vec)
    assert with_pv["pv_power_forecast"] == vec
