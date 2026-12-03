"""Phase-1-Gate (ML): WebSocket-Daten-Extraktion (FA-01).

Nutzt einen injizierten Fake-Connector (kein echtes Netzwerk). Prüft:
- Authentifizierungs-Handshake.
- statistics_during_period (power/energy).
- history/history_during_period.
- weather.get_forecasts (FA-01.4, nicht das entfernte forecast-Attribut).
- Fehlerisolation: leere/ungültige Antworten liefern leere Serien.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from hems.config import AppConfig
from hems.forecast_ml.config import ForecastEntityConfig
from hems.forecast_ml.data_loader import (
    DataLoader,
    HaWebSocketClient,
    SeriesKind,
    WsConnection,
    _ws_url_from_http,
)


class _FakeWs:
    """Simuliert eine HA-WebSocket-Sitzung mit vorab definierten Antworten."""

    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self._inbox: list[str] = []
        # Erste Nachricht: auth_required, danach auth_ok.
        self._inbox.append(json.dumps({"type": "auth_required"}))
        self._inbox.append(json.dumps({"type": "auth_ok"}))
        for response in responses:
            self._inbox.append(json.dumps(response))
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    async def send(self, data: str) -> None:
        self.sent.append(json.loads(data))

    async def recv(self) -> str:
        if not self._inbox:
            raise ConnectionError("no more messages")
        return self._inbox.pop(0)

    async def close(self) -> None:
        self.closed = True


def _make_connector(ws: _FakeWs):
    @asynccontextmanager
    async def _cm(url: str) -> AsyncIterator[WsConnection]:
        yield ws

    return _cm


def _config() -> AppConfig:
    return AppConfig(ha_token="test-token")


def test_ws_url_conversion() -> None:
    assert _ws_url_from_http("http://supervisor/core/api") == "ws://supervisor/core/api/websocket"
    assert _ws_url_from_http("https://host/api/") == "wss://host/api/websocket"


async def test_authentication_handshake() -> None:
    ws = _FakeWs([])
    client = HaWebSocketClient(_config(), connector=_make_connector(ws))
    await client.command({"type": "ping"})
    # Nach Handshake wurde das Kommando gesendet.
    assert any(msg.get("type") == "ping" for msg in ws.sent)
    assert ws.sent[0]["type"] == "auth"
    assert ws.sent[0]["access_token"] == "test-token"


async def test_load_power_series_from_statistics() -> None:
    start = "2024-01-01T00:00:00+00:00"
    ws = _FakeWs(
        [
            {
                "id": 1,
                "success": True,
                "result": {
                    "sensor.pv_power": [
                        {"start": start, "mean": 500.0},
                        {"start": "2024-01-01T01:00:00+00:00", "mean": 750.0},
                    ]
                },
            }
        ]
    )
    client = HaWebSocketClient(_config(), connector=_make_connector(ws))
    loader = DataLoader(client)
    entity = ForecastEntityConfig(entity_id="sensor.pv_power", device_class="pv_generation")
    series = await loader.load_series(
        entity, SeriesKind.POWER, datetime(2024, 1, 1, tzinfo=UTC)
    )
    assert series.kind is SeriesKind.POWER
    assert len(series.points) == 2
    assert series.points[0].value == 500.0
    assert series.points[1].timestamp_utc == datetime(2024, 1, 1, 1, tzinfo=UTC)


async def test_load_energy_series_uses_sum() -> None:
    ws = _FakeWs(
        [
            {
                "id": 1,
                "success": True,
                "result": {
                    "sensor.energy": [
                        {"start": "2024-01-01T00:00:00+00:00", "sum": 12.5},
                    ]
                },
            }
        ]
    )
    client = HaWebSocketClient(_config(), connector=_make_connector(ws))
    loader = DataLoader(client)
    entity = ForecastEntityConfig(entity_id="sensor.energy", device_class="baseload")
    series = await loader.load_series(
        entity, SeriesKind.ENERGY, datetime(2024, 1, 1, tzinfo=UTC)
    )
    assert series.points[0].value == 12.5
    # Das Kommando nutzte "sum" als Statistik-Key (implizit über Ergebnis geprüft).


async def test_load_weather_forecast_service() -> None:
    ws = _FakeWs(
        [
            {
                "id": 1,
                "success": True,
                "result": {
                    "service_response": {
                        "weather.forecast": {
                            "forecast": [
                                {
                                    "datetime": "2024-01-01T12:00:00+00:00",
                                    "temperature": 21.5,
                                    "cloud_coverage": 40,
                                    "irradiance": 300,
                                },
                                {
                                    "datetime": "2024-01-01T13:00:00+00:00",
                                    "temperature": 22.0,
                                },
                            ]
                        }
                    }
                },
            }
        ]
    )
    client = HaWebSocketClient(_config(), connector=_make_connector(ws))
    loader = DataLoader(client)
    points = await loader.load_weather_forecast(
        "weather.forecast",
        datetime(2024, 1, 1, tzinfo=UTC),
        datetime(2024, 1, 2, tzinfo=UTC),
    )
    assert len(points) == 2
    assert points[0].temperature_c == 21.5
    assert points[0].cloud_coverage_pct == 40.0
    assert points[0].irradiance_w_m2 == 300.0
    assert points[1].cloud_coverage_pct is None
    # Prüft, dass der weather.get_forecasts-Service verwendet wurde.
    call = next(msg for msg in ws.sent if msg.get("type") == "call_service")
    assert call["domain"] == "weather"
    assert call["service"] == "get_forecasts"


async def test_missing_token_returns_empty() -> None:
    config = AppConfig(ha_token="")
    client = HaWebSocketClient(config, connector=_make_connector(_FakeWs([])))
    loader = DataLoader(client)
    entity = ForecastEntityConfig(entity_id="sensor.x", device_class="baseload")
    series = await loader.load_series(entity, SeriesKind.POWER, datetime(2024, 1, 1, tzinfo=UTC))
    assert series.points == []


async def test_failed_command_returns_empty_series() -> None:
    ws = _FakeWs([{"id": 1, "success": False, "error": {"code": "boom"}}])
    client = HaWebSocketClient(_config(), connector=_make_connector(ws))
    loader = DataLoader(client)
    entity = ForecastEntityConfig(entity_id="sensor.x", device_class="baseload")
    series = await loader.load_series(entity, SeriesKind.POWER, datetime(2024, 1, 1, tzinfo=UTC))
    assert series.points == []


async def test_history_during_period() -> None:
    ws = _FakeWs(
        [
            {
                "id": 1,
                "success": True,
                "result": [
                    [
                        {"state": "100.0", "last_changed": "2024-01-01T00:00:00+00:00"},
                        {"state": "unavailable", "last_changed": "2024-01-01T00:05:00+00:00"},
                        {"state": "200.0", "last_changed": "2024-01-01T00:10:00+00:00"},
                    ]
                ],
            }
        ]
    )
    client = HaWebSocketClient(_config(), connector=_make_connector(ws))
    loader = DataLoader(client)
    entity = ForecastEntityConfig(entity_id="sensor.x", device_class="baseload")
    series = await loader.load_history(entity, datetime(2024, 1, 1, tzinfo=UTC))
    # "unavailable" wird übersprungen.
    assert len(series.points) == 2
    assert series.source == "history"
    assert series.points[1].value == 200.0


def test_extra_fields_forbidden_on_series_point() -> None:
    import pytest
    from pydantic import ValidationError

    from hems.forecast_ml.data_loader import SeriesPoint

    with pytest.raises(ValidationError):
        SeriesPoint(timestamp_utc=datetime(2024, 1, 1, tzinfo=UTC), value=1.0, extra=2)


async def test_history_during_period_dict_compact_format() -> None:
    """HA WebSocket liefert history/history_during_period als Dict mit s/lu."""
    ws = _FakeWs(
        responses=[
            {
                "id": 1,
                "success": True,
                "result": {
                    "sensor.pv": [
                        {"s": "1234.5", "lu": 1733219000.0},
                        {"s": "unknown", "lu": 1733219060.0},
                        {"s": "1500.0", "lu": 1733219120.0},
                    ]
                },
            }
        ]
    )
    client = HaWebSocketClient(_config(), connector=_make_connector(ws))
    loader = DataLoader(client)
    entity = ForecastEntityConfig(entity_id="sensor.pv", device_class="pv_generation")
    series = await loader.load_history(entity, datetime(2024, 1, 1, tzinfo=UTC))
    assert len(series.points) == 2
    assert series.points[0].value == 1234.5
    assert series.points[1].value == 1500.0