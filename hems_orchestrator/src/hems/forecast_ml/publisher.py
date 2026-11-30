"""MQTT-Discovery-Publisher für Forecast-Sensoren (Phase 3, FA-06).

- Discovery-Configs (``homeassistant/sensor/<device>/<key>/config``), States
  und Attribute werden **alle mit retain=True** publiziert, damit die Sensoren
  nach einem HA-Neustart sofort wieder befüllt sind.
- Alle Sensoren hängen unter einem gemeinsamen HA-Device (deterministische
  ``unique_id``s → keine Duplikate bei Neustart).
- ``publish_format: compact`` (Default) rundet Werte und nutzt kurze Keys,
  um den HA-Recorder klein zu halten.

Fehler werden pro Sensor isoliert: ein fehlgeschlagener Publish unterbricht
nicht die übrigen Sensoren.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import aiomqtt

from hems.config import AppConfig
from hems.forecast_ml.aggregator import AggregateSeries, AggregationReport
from hems.forecast_ml.config import ForecastMlConfig
from hems.forecast_ml.modeling import ForecastResult

logger = logging.getLogger(__name__)

_DEVICE_ID = "hems_forecast_ml"
_DEVICE_NAME = "HEMS Bottom-Up Forecast"
_COMPACT_DIGITS = 1


def _safe_key(entity_id: str) -> str:
    return re.sub(r"[^a-z0-9_-]", "_", entity_id.lower()) or "entity"


def _round(value: float, compact: bool) -> float:
    return round(float(value), _COMPACT_DIGITS) if compact else float(value)


class ForecastPublisher:
    """Publiziert Forecast- und Diagnose-Sensoren via MQTT Discovery."""

    def __init__(self, config: AppConfig, topic_prefix: str | None = None) -> None:
        fc: ForecastMlConfig = config.forecast_ml or ForecastMlConfig()
        self._compact = fc.publish_format == "compact"
        self._prefix = topic_prefix or config.mqtt_topic_prefix
        self._state_topic = f"{self._prefix}/forecast_ml/state"
        self._attr_topic = f"{self._prefix}/forecast_ml/attributes"
        self._announced: set[str] = set()  # verhindert doppelte Discovery pro Lauf

    async def publish_all(
        self,
        client: aiomqtt.Client,
        results: list[ForecastResult],
        report: AggregationReport,
    ) -> None:
        """Publiziert alle Entity- und Aggregations-Sensoren (inkl. MAE-Diagnose)."""
        for result in results:
            key = _safe_key(result.entity_id)
            points_payload = [
                {
                    ("t" if self._compact else "timestamp"): p.timestamp_utc,
                    ("p10"): _round(p.p10, self._compact),
                    ("p50"): _round(p.p50, self._compact),
                    ("p90"): _round(p.p90, self._compact),
                }
                for p in result.points
            ]
            attributes: dict[str, Any] = {
                ("f" if self._compact else "forecast"): points_payload,
                ("m" if self._compact else "model_type"): result.model_type,
                ("lt" if self._compact else "last_trained"): result.last_trained,
                ("d" if self._compact else "device_class"): result.device_class.value,
                ("h" if self._compact else "history_days"): _round(
                    result.history_days, self._compact
                ),
            }
            state = _round(result.points[0].p50, self._compact) if result.points else 0.0
            await self._publish_sensor(
                client,
                unique_id=f"hems_fcst_{key}",
                name=f"Forecast {result.entity_id}",
                state=state,
                attributes=attributes,
                unit="W",
            )
            # MAE-Diagnose-Sensor (FA-06.3).
            await self._publish_sensor(
                client,
                unique_id=f"hems_fcst_mae_{key}",
                name=f"MAE {result.entity_id}",
                state=_round(result.mae, self._compact),
                attributes={"rmse": _round(result.rmse, self._compact)},
                unit="W",
            )

        for series in (
            report.total_consumption_forecast,
            report.total_generation_forecast,
            report.net_grid_forecast,
            report.flexible_load_forecast,
        ):
            await self._publish_aggregate(client, series)

    async def _publish_aggregate(self, client: aiomqtt.Client, series: AggregateSeries) -> None:
        points_payload = [
            {
                ("t" if self._compact else "timestamp"): p.timestamp_utc,
                "p10": _round(p.p10, self._compact),
                "p50": _round(p.p50, self._compact),
                "p90": _round(p.p90, self._compact),
            }
            for p in series.points
        ]
        attributes: dict[str, Any] = {
            ("f" if self._compact else "forecast"): points_payload,
            ("m" if self._compact else "model_type"): "aggregate",
            ("n" if self._compact else "net_convention"): (
                "positive=grid_import, negative=export"
                if series.name == "net_grid_forecast"
                else "W"
            ),
        }
        state = _round(series.points[0].p50, self._compact) if series.points else 0.0
        await self._publish_sensor(
            client,
            unique_id=f"hems_fcst_{series.name}",
            name=f"Forecast {series.name}",
            state=state,
            attributes=attributes,
            unit="W",
        )

    async def _publish_sensor(
        self,
        client: aiomqtt.Client,
        *,
        unique_id: str,
        name: str,
        state: float,
        attributes: dict[str, Any],
        unit: str,
    ) -> None:
        """Ein Sensor: Discovery (retain) + State + Attributes (retain)."""
        try:
            if unique_id not in self._announced:
                discovery = {
                    "name": name,
                    "unique_id": unique_id,
                    "state_topic": f"{self._state_topic}/{unique_id}",
                    "json_attributes_topic": f"{self._attr_topic}/{unique_id}",
                    "unit_of_measurement": unit,
                    "device_class": "power",
                    "state_class": "measurement",
                    "device": {
                        "identifiers": [_DEVICE_ID],
                        "name": _DEVICE_NAME,
                        "manufacturer": "HEMS",
                    },
                }
                topic = f"homeassistant/sensor/{_DEVICE_ID}/{unique_id}/config"
                await client.publish(topic, json.dumps(discovery), retain=True)
                self._announced.add(unique_id)
            await client.publish(
                f"{self._state_topic}/{unique_id}", str(state), retain=True
            )
            await client.publish(
                f"{self._attr_topic}/{unique_id}", json.dumps(attributes), retain=True
            )
        except Exception as exc:  # noqa: BLE001 - Fehlerisolation pro Sensor
            logger.error("Failed to publish forecast sensor %s: %s", unique_id, exc)
