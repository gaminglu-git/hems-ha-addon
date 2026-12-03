"""ForecastMLManager – Lifecycle & Scheduling (Phase 3).

Verantwortlichkeiten:
- Feature-Flag: Bei ``forecast_ml=None`` oder ``enabled=False`` werden **keine**
  Tasks gestartet und **keine** WebSocket-Verbindung geöffnet.
- Beim Start: gespeicherte Modelle laden (sonst Cold-Start) und sofort einen
  initialen Forecast-Zyklus ausführen (Sensoren direkt befüllt).
- Trainingszyklus (täglich nachts um ``train_hour_local``) und
  Prognosezyklus (alle ``forecast_interval_s``) als getrennte asyncio-Tasks.
- Sauberes Herunterfahren: ``CancelledError`` behandeln, WebSocket schließen.
- Strikte Fehlerisolation pro Entität: ein fehlerhafter Sensor darf das
  Training/Prognose anderer Entitäten nicht abbrechen.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import aiomqtt

from hems.config import AppConfig
from hems.forecast_ml.aggregator import AggregationReport, aggregate
from hems.forecast_ml.config import ForecastDeviceClass, ForecastMlConfig
from hems.forecast_ml.data_loader import (
    DataLoader,
    HaWebSocketClient,
    SeriesKind,
    WeatherForecastPoint,
)
from hems.forecast_ml.modeling import ForecastResult, QuantileModeler
from hems.forecast_ml.preprocessing import energy_to_power
from hems.forecast_ml.publisher import ForecastPublisher
from hems.io.ha_core_client import HaCoreClient
from hems.io.weather_client import OpenMeteoWeatherClient

logger = logging.getLogger(__name__)

_ENERGY_UNITS = frozenset({"Wh", "kWh", "MWh"})
_POWER_UNITS = frozenset({"W", "kW", "MW"})


def infer_series_kind(
    entity_id: str,
    device_class: ForecastDeviceClass,
    unit_of_measurement: str | None = None,
) -> tuple[SeriesKind, str]:
    """Bestimmt SeriesKind + Energie-Einheit anhand HA-Unit, Suffix oder Geräteklasse."""
    unit = (unit_of_measurement or "").strip()
    if unit in _ENERGY_UNITS:
        return SeriesKind.ENERGY, unit
    if unit in _POWER_UNITS:
        return SeriesKind.POWER, unit
    lower_id = entity_id.lower()
    if lower_id.endswith(("_energy", "_energie")):
        return SeriesKind.ENERGY, "kWh"
    if device_class.value in {"baseload", "pv_generation"}:
        return SeriesKind.ENERGY, "kWh"
    return SeriesKind.POWER, "W"


class ForecastMLManager:
    """Orchestriert Extraktion → Vorverarbeitung → Modell → Aggregation → MQTT."""

    def __init__(
        self,
        config: AppConfig,
        mqtt_client: aiomqtt.Client | None = None,
        ws_client: HaWebSocketClient | None = None,
        ha_client: HaCoreClient | None = None,
        weather_client: OpenMeteoWeatherClient | None = None,
    ) -> None:
        self._config = config
        self._fc: ForecastMlConfig | None = config.forecast_ml
        self._enabled: bool = self._fc is not None and self._fc.enabled
        self._mqtt = mqtt_client
        self._ha_client = ha_client
        self._weather_client = weather_client
        self._tz = ZoneInfo(config.timezone)
        self._ws_client = ws_client or (
            HaWebSocketClient(config) if self._enabled else None
        )
        self._loader = DataLoader(self._ws_client) if self._ws_client is not None else None
        self._modeler = QuantileModeler(config)
        self._store = self._modeler._store
        self._publisher = ForecastPublisher(config)
        self._last_report: AggregationReport | None = None
        self._last_results: list[ForecastResult] = []
        self._train_task: asyncio.Task[None] | None = None
        self._forecast_task: asyncio.Task[None] | None = None

    @property
    def enabled(self) -> bool:
        return self._enabled

    def attach_mqtt(self, client: aiomqtt.Client) -> None:
        self._mqtt = client

    def get_report(self) -> AggregationReport | None:
        return self._last_report

    def get_results(self) -> list[ForecastResult]:
        return list(self._last_results)

    def get_pv_forecast_vector(self, limit: int = 24) -> list[float] | None:
        """Liefert den P50-PV-Vektor (W) für EMHASS ``pv_power_forecast``."""
        if self._last_report is None:
            return None
        pts = self._last_report.total_generation_forecast.points[:limit]
        if not pts:
            return None
        return [max(0.0, float(pt.p50)) for pt in pts]

    def _future_timestamps(self) -> list[datetime]:
        assert self._fc is not None
        base = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        step = self._fc.resolution_minutes
        return [
            base + timedelta(minutes=step * i)
            for i in range(1, self._fc.horizon_hours * (60 // step) + 1)
        ]

    async def _load_history(
        self, entity_id: str, kind: SeriesKind, energy_unit: str = "kWh"
    ) -> list:
        """Lädt und normalisiert die Historie einer Entität (FA-01/03)."""
        assert self._fc is not None and self._loader is not None
        from hems.forecast_ml.config import ForecastEntityConfig

        cfg = ForecastEntityConfig(entity_id=entity_id, device_class="baseload")
        start = datetime.now(UTC) - timedelta(days=self._fc.lookback_days)
        series = await self._loader.load_series(cfg, kind, start)
        if not series.points:
            series = await self._loader.load_history(cfg, start)
        if not series.points:
            return []
        if kind is SeriesKind.ENERGY:
            # total_increasing: Zählerstände -> Leistung (kWh/Wh aus HA-Statistik).
            return await asyncio.to_thread(
                energy_to_power, series.points, input_unit=energy_unit
            )
        return series.points

    async def _load_weather(self, start: datetime, end: datetime) -> list[WeatherForecastPoint]:
        assert self._fc is not None and self._loader is not None
        if not self._fc.weather_entity_id:
            return []
        return await self._loader.load_weather_forecast(
            self._fc.weather_entity_id, start, end
        )

    async def forecast_cycle(self, *, train: bool = False) -> AggregationReport | None:
        """Führt einen Prognosezyklus aus (optional mit vorherigem Training)."""
        if not self._enabled or self._fc is None or self._loader is None:
            return None
        results: list[ForecastResult] = []
        future = self._future_timestamps()
        weather = await self._load_weather(future[0], future[-1])
        now = datetime.now(UTC)
        if train and self._weather_client is not None:
            hist_start = now - timedelta(days=self._fc.history_days)
            hist_weather = await self._weather_client.fetch_archive(hist_start, now)
            if not weather:
                weather = await self._weather_client.fetch_forecast()
            if hist_weather:
                weather = hist_weather + weather
        unit_by_entity: dict[str, str] = {}
        if self._ha_client is not None:
            try:
                states = await self._ha_client.get_states()
                unit_by_entity = {
                    s.entity_id: s.unit_of_measurement
                    for s in states
                    if s.unit_of_measurement
                }
            except Exception as exc:  # noqa: BLE001 - Fallback auf Namens-/Klassen-Heuristik
                logger.warning("Could not fetch HA units for forecast_ml: %s", exc)

        for entity in self._fc.enabled_entities():
            try:
                kind, unit = infer_series_kind(
                    entity.entity_id,
                    entity.device_class,
                    unit_by_entity.get(entity.entity_id),
                )
                history = await self._load_history(entity.entity_id, kind, energy_unit=unit)
                if train or await self._store.load(entity.entity_id) is None:
                    if history:
                        await self._modeler.train(
                            entity.entity_id, entity.device_class, history, weather
                        )
                result = await self._modeler.predict(
                    entity.entity_id,
                    future,
                    history,
                    weather,
                    device_class=entity.device_class,
                )
                results.append(result)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - Fehlerisolation pro Entität
                logger.error("Forecast failed for %s: %s", entity.entity_id, exc)

        self._last_results = results
        report = aggregate(results)
        self._last_report = report
        if self._mqtt is not None:
            await self._publisher.publish_all(self._mqtt, results, report)
        logger.info(
            "Forecast cycle complete (%d entities, %d slots, %.1fs)",
            len(results),
            len(future),
            (datetime.now(UTC) - now).total_seconds(),
        )
        return report

    async def startup(self) -> None:
        """Initialer Forecast sofort beim Start (aus Modellen oder Cold-Start)."""
        if not self._enabled:
            logger.info("forecast_ml disabled; no tasks and no WebSocket opened")
            return
        logger.info("forecast_ml enabled; running initial forecast cycle")
        try:
            await self.forecast_cycle(train=False)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - Start darf nicht crashen
            logger.error("Initial forecast cycle failed: %s", exc)

    async def _forecast_loop(self) -> None:
        assert self._fc is not None
        try:
            while True:
                await asyncio.sleep(self._fc.forecast_interval_s)
                await self.forecast_cycle(train=False)
        except asyncio.CancelledError:
            logger.info("Forecast loop cancelled")
            raise

    async def _train_loop(self) -> None:
        assert self._fc is not None
        try:
            while True:
                # Nächsten lokalen train_hour_local berechnen (zeitgesteuert, nachts).
                now_local = datetime.now(self._tz)
                target = now_local.replace(
                    hour=self._fc.train_hour_local, minute=0, second=0, microsecond=0
                )
                if target <= now_local:
                    target += timedelta(days=1)
                wait_s = (target - now_local).total_seconds()
                await asyncio.sleep(wait_s)
                await self.forecast_cycle(train=True)
        except asyncio.CancelledError:
            logger.info("Training loop cancelled")
            raise

    async def run(self) -> None:
        """Startet die Hintergrund-Tasks (nur wenn aktiv)."""
        if not self._enabled:
            return
        self._train_task = asyncio.create_task(self._train_loop())
        self._forecast_task = asyncio.create_task(self._forecast_loop())

    async def shutdown(self) -> None:
        """Sauberes Herunterfahren: Tasks cancellen, WebSocket schließen."""
        for task in (self._train_task, self._forecast_task):
            if task is not None and not task.done():
                task.cancel()
        for task in (self._train_task, self._forecast_task):
            if task is not None:
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        if self._ws_client is not None:
            await self._ws_client.close()
        logger.info("ForecastML manager shut down cleanly")
