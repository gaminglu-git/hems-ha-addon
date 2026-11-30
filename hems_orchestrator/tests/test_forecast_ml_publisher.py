"""Phase-3-Gate (ML): MQTT-Publisher (FA-06).

Prüft:
- Discovery, State und Attributes werden mit retain=True publiziert.
- Alle Sensoren unter einem gemeinsamen HA-Device, deterministische unique_ids.
- publish_format=compact: gerundete Werte, kurze Keys, kompakte Payload.
- Fehlerisolation: ein fehlgeschlagener Publish bricht die übrigen Sensoren nicht ab.
"""

from __future__ import annotations

import json

from hems.config import AppConfig
from hems.forecast_ml.aggregator import (
    AggregatePoint,
    AggregateSeries,
    AggregationReport,
)
from hems.forecast_ml.config import ForecastDeviceClass, ForecastMlConfig
from hems.forecast_ml.modeling import ForecastResult, QuantilePoint
from hems.forecast_ml.publisher import ForecastPublisher

TS = "2024-01-01T00:00:00.000Z"


class _FakeMqtt:
    def __init__(self, fail_topic_contains: str | None = None) -> None:
        self.published: list[tuple[str, str, bool]] = []
        self.fail_topic_contains = fail_topic_contains

    async def publish(
        self, topic: str, payload: str | float | int, retain: bool = False, qos: int = 0
    ) -> None:
        if self.fail_topic_contains and self.fail_topic_contains in topic:
            raise RuntimeError("boom")
        self.published.append((topic, str(payload), retain))


def _config(compact: bool = True, disable_publish_format: bool = False) -> AppConfig:
    fc = ForecastMlConfig(
        enabled=True,
        publish_format="compact" if compact else "full",
    )
    return AppConfig(forecast_ml=fc, mqtt_topic_prefix="hems")


def _result() -> ForecastResult:
    return ForecastResult(
        entity_id="sensor.pv_power",
        device_class=ForecastDeviceClass.PV_GENERATION,
        model_type="ml",
        points=[
            QuantilePoint(timestamp_utc=TS, p10=10.12345, p50=20.98765, p90=30.5),
            QuantilePoint(
                timestamp_utc="2024-01-01T01:00:00.000Z", p10=11.0, p50=21.0, p90=31.0
            ),
        ],
        last_trained="2024-01-01T00:00:00.000Z",
        mae=5.12345,
        rmse=7.98765,
        history_days=42.0,
    )


def _report() -> AggregationReport:
    def series(name: str) -> AggregateSeries:
        return AggregateSeries(
            name=name,
            points=[AggregatePoint(timestamp_utc=TS, p10=-5.4321, p50=6.7891, p90=7.1234)],
        )

    return AggregationReport(
        generated_at_utc=TS,
        total_consumption_forecast=series("total_consumption_forecast"),
        total_generation_forecast=series("total_generation_forecast"),
        net_grid_forecast=series("net_grid_forecast"),
        flexible_load_forecast=series("flexible_load_forecast"),
    )


async def test_discovery_state_attributes_all_retained() -> None:
    client = _FakeMqtt()
    publisher = ForecastPublisher(_config())
    await publisher.publish_all(client, [_result()], _report())
    assert client.published, "es wurde nichts publiziert"
    assert all(retain for _, _, retain in client.published), "nicht alles mit retain=True"
    topics = [topic for topic, _, _ in client.published]
    assert any(t.startswith("homeassistant/sensor/") and t.endswith("/config") for t in topics)
    assert any("/forecast_ml/state/" in t for t in topics)
    assert any("/forecast_ml/attributes/" in t for t in topics)


async def test_shared_device_and_deterministic_unique_ids() -> None:
    client = _FakeMqtt()
    publisher = ForecastPublisher(_config())
    await publisher.publish_all(client, [_result()], _report())
    configs = [
        json.loads(payload)
        for topic, payload, _ in client.published
        if "/config" in topic
    ]
    assert configs, "keine Discovery-Configs"
    # Alle unter demselben Device.
    identifiers = {tuple(c["device"]["identifiers"]) for c in configs}
    assert len(identifiers) == 1
    unique_ids = [c["unique_id"] for c in configs]
    assert len(unique_ids) == len(set(unique_ids)), "duplicate unique_id"
    # deterministisch: zweiter Lauf liefert identische unique_ids, keine neuen configs.
    client2 = _FakeMqtt()
    publisher2 = ForecastPublisher(_config())
    await publisher2.publish_all(client2, [_result()], _report())
    configs2 = [
        json.loads(p) for t, p, _ in client2.published if "/config" in t
    ]
    assert [c["unique_id"] for c in configs2] == unique_ids
    assert len([t for t, _, _ in client2.published if "/config" in t]) == len(configs)


async def test_compact_payload_rounded_and_short_keys() -> None:
    client = _FakeMqtt()
    publisher = ForecastPublisher(_config(compact=True))
    await publisher.publish_all(client, [_result()], _report())
    attr_payloads = [
        json.loads(p)
        for t, p, _ in client.published
        if "/forecast_ml/attributes/hems_fcst_sensor_pv_power" in t
    ]
    assert attr_payloads, "keine Attribut-Payload gefunden"
    attrs = attr_payloads[0]
    assert "f" in attrs and "forecast" not in attrs, "compact Keys erwartet"
    assert "m" in attrs and "model_type" not in attrs
    assert attrs["f"][0]["p50"] == 21.0  # 20.98765 -> 21.0 gerundet
    state_payloads = [
        float(p)
        for t, p, _ in client.published
        if "/forecast_ml/state/hems_fcst_sensor_pv_power" in t
    ]
    assert state_payloads and state_payloads[0] == 21.0
    # Kompakte Payload ist kürzer als die full-Variante.
    full_client = _FakeMqtt()
    await ForecastPublisher(_config(compact=False)).publish_all(
        full_client, [_result()], _report()
    )
    compact_len = sum(len(p) for _, p, _ in client.published)
    full_len = sum(len(p) for _, p, _ in full_client.published)
    assert compact_len < full_len


async def test_full_format_uses_long_keys() -> None:
    client = _FakeMqtt()
    await ForecastPublisher(_config(compact=False)).publish_all(
        client, [_result()], _report()
    )
    attrs = [
        json.loads(p)
        for t, p, _ in client.published
        if "/forecast_ml/attributes/hems_fcst_sensor_pv_power" in t
    ][0]
    assert "forecast" in attrs and "model_type" in attrs
    assert "last_trained" in attrs


async def test_publish_error_is_isolated_per_sensor() -> None:
    """Ein fehlgeschlagener State-Publish bricht die übrigen Sensoren nicht ab."""
    client = _FakeMqtt(fail_topic_contains="hems_fcst_sensor_pv_power")
    publisher = ForecastPublisher(_config())
    await publisher.publish_all(client, [_result()], _report())
    topics = [t for t, _, _ in client.published]
    # Obwohl ein Sensor scheitert, wurden Aggregate-Sensoren publiziert.
    assert any("net_grid_forecast" in t for t in topics)
