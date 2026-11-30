"""Phase-1-Gate (ML): Konfigurationsschema ``forecast_ml`` (FA-02, NFA-04)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from hems.config import AppConfig
from hems.forecast_ml.config import (
    FLEXIBLE_DEVICE_CLASSES,
    ForecastDeviceClass,
    ForecastEntityConfig,
    ForecastMlConfig,
)


def test_forecast_ml_defaults_disabled_and_backward_compatible() -> None:
    """Alt-Installationen ohne forecast_ml-Block bleiben gültig (enabled=False)."""
    config = AppConfig()
    assert config.forecast_ml is None or config.forecast_ml.enabled is False
    # Ein explizit leerer Block ist ebenfalls gültig und deaktiviert.
    empty = ForecastMlConfig()
    assert empty.enabled is False
    assert empty.entities == []
    assert empty.resolution_minutes == 60
    assert empty.horizon_hours == 48


def test_appconfig_parses_nested_forecast_ml_block() -> None:
    payload = {
        "forecast_ml": {
            "enabled": True,
            "resolution_minutes": 15,
            "horizon_hours": 24,
            "entities": [
                {
                    "entity_id": "sensor.pv_power",
                    "device_class": "pv_generation",
                    "friendly_name": "PV",
                },
                {
                    "entity_id": "sensor.wallbox_power",
                    "device_class": "ev_charger",
                },
            ],
        }
    }
    config = AppConfig.model_validate(payload)
    assert config.forecast_ml is not None
    assert config.forecast_ml.enabled is True
    assert config.forecast_ml.resolution_minutes == 15
    enabled = config.forecast_ml.enabled_entities()
    assert [e.entity_id for e in enabled] == ["sensor.pv_power", "sensor.wallbox_power"]


def test_device_class_semantics_flexible_and_generation() -> None:
    pv = ForecastEntityConfig(entity_id="sensor.pv", device_class=ForecastDeviceClass.PV_GENERATION)
    wallbox = ForecastEntityConfig(
        entity_id="sensor.wallbox", device_class=ForecastDeviceClass.EV_CHARGER
    )
    base = ForecastEntityConfig(
        entity_id="sensor.base", device_class=ForecastDeviceClass.BASELOAD
    )
    assert pv.is_generation is True
    assert pv.is_flexible is False
    assert wallbox.is_flexible is True
    assert wallbox.is_generation is False
    assert base.is_flexible is False
    assert ForecastDeviceClass.HEAT_PUMP in FLEXIBLE_DEVICE_CLASSES
    assert ForecastDeviceClass.APPLIANCE_FLEXIBLE in FLEXIBLE_DEVICE_CLASSES


def test_invalid_resolution_and_horizon_rejected() -> None:
    with pytest.raises(ValidationError):
        ForecastMlConfig(resolution_minutes=30)
    with pytest.raises(ValidationError):
        ForecastMlConfig(horizon_hours=2)


def test_resolution_minutes_accepts_ha_string() -> None:
    """HA speichert list(...)-Auswahlen als String in options.json (z. B. '60')."""
    config = ForecastMlConfig(resolution_minutes="60")  # type: ignore[arg-type]
    assert config.resolution_minutes == 60
    assert isinstance(config.resolution_minutes, int)
    config15 = ForecastMlConfig(resolution_minutes="15")  # type: ignore[arg-type]
    assert config15.resolution_minutes == 15
    with pytest.raises(ValidationError):
        ForecastMlConfig(resolution_minutes="30")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        ForecastMlConfig(resolution_minutes="abc")  # type: ignore[arg-type]


def test_duplicate_entity_ids_rejected() -> None:
    with pytest.raises(ValidationError):
        ForecastMlConfig(
            entities=[
                {"entity_id": "sensor.x", "device_class": "baseload"},
                {"entity_id": "sensor.x", "device_class": "pv_generation"},
            ]
        )


def test_invalid_entity_id_format_rejected() -> None:
    with pytest.raises(ValidationError):
        ForecastEntityConfig(entity_id="not-an-entity", device_class="baseload")


def test_unknown_device_class_rejected() -> None:
    with pytest.raises(ValidationError):
        ForecastEntityConfig(entity_id="sensor.x", device_class="toaster")


def test_extra_fields_forbidden_in_entity() -> None:
    with pytest.raises(ValidationError):
        ForecastEntityConfig(
            entity_id="sensor.x", device_class="baseload", unknown="field"
        )