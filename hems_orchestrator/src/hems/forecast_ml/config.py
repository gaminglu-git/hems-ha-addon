"""Konfigurationsschema der Bottom-Up-ML-Prognose (Phase 1).

Dieses Modul ist bewusst eigenständig (importiert **nicht** ``hems.config``),
damit ``hems.config.AppConfig`` das Prognose-Schema als verschachteltes Feld
aufnehmen kann, ohne einen Zyklen-Import zu erzeugen.

Alle Modelle sind strikt (``extra="forbid"``). Die semantische Geräteklasse
bestimmt in Phase 2, welche Features (Wetter, Lags) das Modell nutzt.
"""

from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class ForecastDeviceClass(str, Enum):
    """Semantischer Geräteklass-Katalog (FA-02.1)."""

    PV_GENERATION = "pv_generation"
    BASELOAD = "baseload"
    HEAT_PUMP = "heat_pump"
    EV_CHARGER = "ev_charger"
    BATTERY = "battery"
    APPLIANCE_FLEXIBLE = "appliance_flexible"


# Klassen, die als steuerbare/flexible Last in die flexible_load_forecast
# eingehen (FA-05.2). PV/Erzeugung und reine Grundlast zählen nicht dazu.
FLEXIBLE_DEVICE_CLASSES: frozenset[ForecastDeviceClass] = frozenset(
    {
        ForecastDeviceClass.HEAT_PUMP,
        ForecastDeviceClass.EV_CHARGER,
        ForecastDeviceClass.APPLIANCE_FLEXIBLE,
    }
)

# Klassen, die als Erzeugung (total_generation_forecast) summiert werden.
GENERATION_DEVICE_CLASSES: frozenset[ForecastDeviceClass] = frozenset(
    {ForecastDeviceClass.PV_GENERATION}
)


class ForecastEntityConfig(BaseModel):
    """Konfiguration genau einer zu prognostizierenden Entität (FA-02)."""

    model_config = ConfigDict(extra="forbid")

    entity_id: str = Field(min_length=1, pattern=r"^[a-z_]+\.[a-z0-9_]+$")
    device_class: ForecastDeviceClass
    friendly_name: str = Field(default="", max_length=100)
    enabled: bool = True

    @property
    def is_flexible(self) -> bool:
        """True, wenn die Klasse als flexible Last aggregiert wird (FA-05.2)."""
        return self.device_class in FLEXIBLE_DEVICE_CLASSES

    @property
    def is_generation(self) -> bool:
        """True, wenn die Klasse als Erzeugung aggregiert wird."""
        return self.device_class in GENERATION_DEVICE_CLASSES


class ForecastMlConfig(BaseModel):
    """Globale Konfiguration der ML-Prognose (Phase 1).

    ``enabled`` ist standardmäßig ``False``: bestehende Installationen ohne
    diesen Block laufen unverändert weiter (Abwärtskompatibilität).
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    resolution_minutes: Literal[15, 60] = 60

    @field_validator("resolution_minutes", mode="before")
    @classmethod
    def _coerce_resolution_minutes(cls, value: object) -> object:
        # Home Assistant speichert list(...)-Auswahlen in options.json als String
        # (z. B. "60"). Pydantic erwartet hier aber int (Literal[15, 60]).
        # Ohne diese Koerzion schlaegt die Validierung beim Start fehl.
        if isinstance(value, str):
            try:
                value = int(value)
            except ValueError as exc:
                raise ValueError(
                    f"resolution_minutes must be '15' or '60', got {value!r}"
                ) from exc
        return value
    horizon_hours: int = Field(default=48, ge=6, le=168)
    cold_start_days: int = Field(default=14, ge=1, le=90)
    lookback_days: int = Field(default=90, ge=14, le=365)
    train_hour_local: int = Field(default=3, ge=0, le=23)
    forecast_interval_s: int = Field(default=3600, ge=300, le=86400)
    models_dir: str = Field(default="/data/models", min_length=1)
    weather_entity_id: str | None = None
    publish_format: Literal["compact", "full"] = "compact"
    entities: list[ForecastEntityConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_entities(self) -> ForecastMlConfig:
        seen: set[str] = set()
        for entity in self.entities:
            if entity.entity_id in seen:
                raise ValueError(f"duplicate forecast entity_id: {entity.entity_id!r}")
            seen.add(entity.entity_id)
        return self

    def enabled_entities(self) -> list[ForecastEntityConfig]:
        """Nur aktivierte Entitäten in stabiler Reihenfolge."""
        return [entity for entity in self.entities if entity.enabled]