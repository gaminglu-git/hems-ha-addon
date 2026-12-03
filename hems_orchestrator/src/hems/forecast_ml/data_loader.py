"""Daten-Extraktion aus Home Assistant (Phase 1, FA-01).

Primärweg ist die **WebSocket-API** (``recorder/statistics_during_period`` für
Langzeitstatistiken, ``history/history_during_period`` für hochaufgelöste
Kurzzeitdaten). ``httpx`` kann kein WebSocket, daher wird ``websockets`` genutzt.

Der Client hält genau eine Verbindung (lazy, mit Lock) und authentifiziert sich
über das ``SUPERVISOR_TOKEN``. Für Tests ist der ``connector`` injizierbar, so
dass keine echte Netzwerkverbindung nötig ist.

Wetter-Vorhersagen kommen aus dem HA-Service ``weather.get_forecasts`` (das alte
``forecast``-Attribut wurde entfernt).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime
from enum import Enum
from typing import Any, Protocol, cast

from pydantic import BaseModel, ConfigDict, Field

from hems.config import AppConfig
from hems.forecast_ml.config import ForecastEntityConfig

logger = logging.getLogger(__name__)


class SeriesKind(str, Enum):
    """Art der Rohreihe – bestimmt Vorverarbeitung (Differenz vs. Direktwert)."""

    POWER = "power"
    ENERGY = "energy"


class WsConnection(Protocol):
    """Minimale WebSocket-Repräsentation (kompatibel mit ``websockets``)."""

    async def send(self, data: str) -> None: ...

    async def recv(self) -> str: ...

    async def close(self) -> None: ...


class WsConnector(Protocol):
    """Fabrikmethode: liefert einen Async-Context-Manager auf eine WsConnection."""

    def __call__(self, url: str) -> AbstractAsyncContextManager[WsConnection]: ...


class SeriesPoint(BaseModel):
    """Ein normalisierter Zeitreihenpunkt (UTC, numerischer Wert)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    timestamp_utc: datetime
    value: float


class LoadedSeries(BaseModel):
    """Rohreihe einer Entität inkl. Herkunftsinformation (Phase 1)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    entity_id: str
    kind: SeriesKind
    points: list[SeriesPoint] = Field(default_factory=list)
    source: str = "statistics"


class WeatherForecastPoint(BaseModel):
    """Ein Vorhersagepunkt aus ``weather.get_forecasts`` (nur benötigte Felder)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    timestamp_utc: datetime
    temperature_c: float | None = None
    cloud_coverage_pct: float | None = None
    irradiance_w_m2: float | None = None


def _default_connector(url: str) -> AbstractAsyncContextManager[WsConnection]:
    """Echte ``websockets``-Verbindung (lazy import, damit Tests sie nicht brauchen)."""
    import websockets

    return cast(
        AbstractAsyncContextManager[WsConnection],
        websockets.connect(url, max_size=32 * 1024 * 1024),
    )


def _ws_url_from_http(base_url: str) -> str:
    """Wandelt ``http(s)://supervisor/core/api`` in die WS-URL um."""
    url = base_url.strip().rstrip("/")
    if url.startswith("https://"):
        url = "wss://" + url[len("https://") :]
    elif url.startswith("http://"):
        url = "ws://" + url[len("http://") :]
    return f"{url}/websocket"


class HaWebSocketClient:
    """Persistenter, nicht-blockierender HA-WebSocket-Client (FA-01.1)."""

    def __init__(self, config: AppConfig, connector: WsConnector | None = None) -> None:
        self._url = _ws_url_from_http(config.ha_api_url)
        self._token = (config.ha_token or "").strip() or os.environ.get(
            "SUPERVISOR_TOKEN", ""
        ).strip()
        self._connector: WsConnector = connector or _default_connector
        self._conn: WsConnection | None = None
        self._lock = asyncio.Lock()
        self._next_id = 1
        self._warned_no_token = False

    def _missing_token(self) -> bool:
        if self._token:
            return False
        if not self._warned_no_token:
            logger.warning(
                "No Home Assistant token configured; WebSocket calls return empty results"
            )
            self._warned_no_token = True
        return True

    @asynccontextmanager
    async def _connection(self) -> AsyncIterator[WsConnection]:
        """Stellt eine authentifizierte Verbindung bereit ( idempotent, gelockt)."""
        async with self._lock:
            if self._conn is None:
                cm = self._connector(self._url)
                conn = await cm.__aenter__()
                self._conn = conn
                self._cm = cm
                await self._authenticate(conn)
            yield self._conn

    async def _authenticate(self, conn: WsConnection) -> None:
        raw = json.loads(await conn.recv())
        if raw.get("type") != "auth_required":
            raise ValueError(f"unexpected first WS message: {raw.get('type')!r}")
        await conn.send(json.dumps({"type": "auth", "access_token": self._token}))
        result = json.loads(await conn.recv())
        if result.get("type") != "auth_ok":
            raise ValueError(f"HA WebSocket authentication failed: {result.get('type')!r}")

    async def command(self, payload: dict[str, Any]) -> Any:
        """Sendet ein WS-Kommando und liefert das ``result``-Feld der Antwort."""
        if self._missing_token():
            return None
        msg = dict(payload)
        msg["id"] = self._next_id
        self._next_id += 1
        try:
            async with self._connection() as conn:
                await conn.send(json.dumps(msg))
                # Antworten mit passender id lesen (Events zwischendrin überspringen).
                while True:
                    answer = json.loads(await conn.recv())
                    if answer.get("id") != msg["id"]:
                        continue
                    if not answer.get("success", False):
                        logger.error(
                            "HA WS command %s failed: %s",
                            payload.get("type"),
                            answer.get("error"),
                        )
                        return None
                    return answer.get("result")
        except (OSError, ValueError, TypeError) as exc:
            logger.error("HA WebSocket command %s failed: %s", payload.get("type"), exc)
            await self.close()
            return None

    async def close(self) -> None:
        async with self._lock:
            if self._conn is not None:
                try:
                    await self._conn.close()
                except OSError as exc:  # noqa: PERF203 - Aufräumen darf nicht werfen
                    logger.debug("Error closing WS connection: %s", exc)
                self._conn = None


def _parse_stat_point(raw: dict[str, Any], key: str) -> SeriesPoint | None:
    start = raw.get("start")
    value = raw.get(key)
    if start is None or value is None:
        return None
    try:
        ts = datetime.fromisoformat(str(start).replace("Z", "+00:00"))
        number = float(value)
    except (ValueError, TypeError):
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return SeriesPoint(timestamp_utc=ts.astimezone(UTC), value=number)


class DataLoader:
    """Lädt Serien und Wetterkovariaten pro Entität (FA-01, Fehlerisolation)."""

    def __init__(self, client: HaWebSocketClient) -> None:
        self._client = client

    async def load_series(
        self,
        entity: ForecastEntityConfig,
        kind: SeriesKind,
        start_utc: datetime,
        end_utc: datetime | None = None,
    ) -> LoadedSeries:
        """Lädt eine Statistikreihe via ``recorder/statistics_during_period``."""
        stat_key = "mean" if kind is SeriesKind.POWER else "sum"
        result = await self._client.command(
            {
                "type": "recorder/statistics_during_period",
                "start_time": start_utc.isoformat(),
                "end_time": (end_utc or datetime.now(UTC)).isoformat(),
                "statistic_ids": [entity.entity_id],
                "period": "hour",
            }
        )
        points: list[SeriesPoint] = []
        rows = (result or {}).get(entity.entity_id, []) if isinstance(result, dict) else []
        for raw in rows:
            if not isinstance(raw, dict):
                continue
            point = _parse_stat_point(raw, stat_key)
            if point is not None:
                points.append(point)
        points.sort(key=lambda item: item.timestamp_utc)
        return LoadedSeries(
            entity_id=entity.entity_id, kind=kind, points=points, source="statistics"
        )

    async def load_history(
        self,
        entity: ForecastEntityConfig,
        start_utc: datetime,
        end_utc: datetime | None = None,
    ) -> LoadedSeries:
        """Lädt hochaufgelöste Rohzustände via ``history/history_during_period``."""
        result = await self._client.command(
            {
                "type": "history/history_during_period",
                "start_time": start_utc.isoformat(),
                "end_time": (end_utc or datetime.now(UTC)).isoformat(),
                "entity_ids": [entity.entity_id],
                "no_attributes": True,
            }
        )
        points: list[SeriesPoint] = []
        if isinstance(result, dict):
            raw_list = result.get(entity.entity_id, [])
            groups: list[Any] = [raw_list] if isinstance(raw_list, list) else []
        elif isinstance(result, list):
            groups = result
        else:
            groups = []
        for group in groups:
            for raw in group if isinstance(group, list) else []:
                if not isinstance(raw, dict):
                    continue
                value = raw.get("state") if "state" in raw else raw.get("s")
                start = raw.get("last_changed") or raw.get("last_updated") or raw.get("lu")
                if start is None or value in (None, "unknown", "unavailable"):
                    continue
                try:
                    if isinstance(start, (int, float)):
                        ts = datetime.fromtimestamp(float(start), tz=UTC)
                    else:
                        ts = datetime.fromisoformat(str(start).replace("Z", "+00:00"))
                    number = float(value)
                except (ValueError, TypeError):
                    continue
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=UTC)
                points.append(SeriesPoint(timestamp_utc=ts.astimezone(UTC), value=number))
        points.sort(key=lambda item: item.timestamp_utc)
        return LoadedSeries(
            entity_id=entity.entity_id, kind=SeriesKind.POWER, points=points, source="history"
        )

    async def load_weather_forecast(
        self, entity_id: str, start_utc: datetime, end_utc: datetime
    ) -> list[WeatherForecastPoint]:
        """Lädt Wetter-Vorhersage via ``weather.get_forecasts`` (FA-01.4)."""
        result = await self._client.command(
            {
                "type": "call_service",
                "domain": "weather",
                "service": "get_forecasts",
                "service_data": {"type": "hourly"},
                "target": {"entity_id": entity_id},
                "return_response": True,
            }
        )
        points: list[WeatherForecastPoint] = []
        service = result.get("service_response", {}) if isinstance(result, dict) else {}
        entity_block = service.get(entity_id, {}) if isinstance(service, dict) else {}
        forecast = entity_block.get("forecast", []) if isinstance(entity_block, dict) else []
        for raw in forecast:
            if not isinstance(raw, dict):
                continue
            ts_raw = raw.get("datetime")
            if ts_raw is None:
                continue
            try:
                ts = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
            except ValueError:
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
            ts = ts.astimezone(UTC)
            if ts < start_utc or ts > end_utc:
                continue
            points.append(
                WeatherForecastPoint(
                    timestamp_utc=ts,
                    temperature_c=_optional_float(raw.get("temperature")),
                    cloud_coverage_pct=_optional_float(raw.get("cloud_coverage")),
                    irradiance_w_m2=_optional_float(raw.get("irradiance")),
                )
            )
        points.sort(key=lambda item: item.timestamp_utc)
        return points


def _optional_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None