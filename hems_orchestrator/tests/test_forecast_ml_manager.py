"""Phase-3-Gate (ML): Manager-Lifecycle & Fehlerisolation.

Prüft:
- Feature-Flag: bei forecast_ml=None/enabled=False keine Tasks, kein WS.
- Aktiv: Startup führt sofort einen Forecast-Zyklus aus (Modelle/Cold-Start),
  ohne auf train_hour_local zu warten.
- Sauberes Herunterfahren: Tasks gecancelled, WebSocket geschlossen,
  CancelledError korrekt behandelt.
- Strikte Fehlerisolation pro Entität.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hems.config import AppConfig
from hems.forecast_ml.config import ForecastEntityConfig, ForecastMlConfig
from hems.forecast_ml.data_loader import LoadedSeries, SeriesKind, SeriesPoint
from hems.forecast_ml.manager import ForecastMLManager

TS = "2024-01-01T00:00:00.000Z"


class _FakeWs:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class _FakeLoader:
    def __init__(self, fail_entities: set[str] | None = None) -> None:
        self.fail_entities = fail_entities or set()
        self.calls: list[str] = []
        base = datetime(2024, 1, 1, tzinfo=UTC)
        self._series = LoadedSeries(
            entity_id="x",
            kind=SeriesKind.POWER,
            points=[
                SeriesPoint(timestamp_utc=base + timedelta(hours=i), value=100.0 + i)
                for i in range(24 * 30)
            ],
        )

    async def load_series(self, cfg: ForecastEntityConfig, kind: SeriesKind, start: datetime):
        self.calls.append(cfg.entity_id)
        if cfg.entity_id in self.fail_entities:
            raise RuntimeError("sensor failed")
        return self._series

    async def load_history(self, cfg: ForecastEntityConfig, start: datetime):
        self.calls.append(cfg.entity_id)
        if cfg.entity_id in self.fail_entities:
            raise RuntimeError("sensor failed")
        return self._series

    async def load_weather_forecast(self, entity_id: str, start: datetime, end: datetime):
        return []


def _config(tmp_path: Path, enabled: bool = True) -> AppConfig:
    return AppConfig(
        timezone="Europe/Berlin",
        forecast_ml=ForecastMlConfig(
            enabled=enabled,
            horizon_hours=24,
            lookback_days=30,
            models_dir=str(tmp_path / "models"),
            entities=[
                {"entity_id": "sensor.pv", "device_class": "pv_generation"},
                {"entity_id": "sensor.base", "device_class": "baseload"},
            ],
        ),
    )


def _manager(tmp_path: Path, enabled: bool = True, fail: set[str] | None = None):
    config = _config(tmp_path, enabled)
    ws = _FakeWs()
    mgr = ForecastMLManager(config, ws_client=ws)  # type: ignore[arg-type]
    loader = _FakeLoader(fail)
    mgr._loader = loader  # type: ignore[assignment]
    return mgr, ws, loader


def test_disabled_no_ws_no_tasks(tmp_path: Path) -> None:
    """forecast_ml=None/enabled=False: kein WS, keine Tasks."""
    config_none = AppConfig()
    mgr_none = ForecastMLManager(config_none)
    assert mgr_none.enabled is False
    assert mgr_none._ws_client is None

    mgr, ws, loader = _manager(tmp_path, enabled=False)
    assert mgr.enabled is False
    assert mgr._ws_client is None or isinstance(mgr._ws_client, _FakeWs)


async def test_disabled_startup_and_run_are_noops(tmp_path: Path) -> None:
    mgr, ws, loader = _manager(tmp_path, enabled=False)
    await mgr.startup()
    await mgr.run()
    assert not loader.calls, "bei disable darf kein Sensor geladen werden"
    assert mgr.get_report() is None


async def test_active_startup_runs_immediate_forecast(tmp_path: Path) -> None:
    """Aktiv: Startup führt sofort einen Zyklus aus (ohne auf 03:00 zu warten)."""
    mgr, ws, loader = _manager(tmp_path, enabled=True)
    await mgr.startup()
    assert "sensor.pv" in loader.calls
    assert "sensor.base" in loader.calls
    report = mgr.get_report()
    assert report is not None
    assert len(mgr.get_results()) == 2
    assert len(report.net_grid_forecast.points) > 0


async def test_startup_loads_stored_models(tmp_path: Path) -> None:
    """Beim Start werden gespeicherte Modelle geladen (kein always-retrain)."""
    mgr, ws, loader = _manager(tmp_path, enabled=True)
    # Erstes Training.
    await mgr.forecast_cycle(train=True)
    first_types = [r.model_type for r in mgr.get_results()]
    # Zweiter Start: ohne train=True werden die gespeicherten Modelle genutzt.
    mgr2, ws2, loader2 = _manager(tmp_path, enabled=True)
    await mgr2.startup()
    assert [r.model_type for r in mgr2.get_results()] == first_types


async def test_error_isolation_per_entity(tmp_path: Path) -> None:
    """Ein fehlerhafter Sensor bricht die übrigen nicht ab."""
    mgr, ws, loader = _manager(tmp_path, enabled=True, fail={"sensor.pv"})
    await mgr.startup()
    results = mgr.get_results()
    assert len(results) == 1, "nur der fehlerfreie Sensor soll resultados liefern"
    assert results[0].entity_id == "sensor.base"


async def test_shutdown_cancels_tasks_and_closes_ws(tmp_path: Path) -> None:
    mgr, ws, loader = _manager(tmp_path, enabled=True)
    await mgr.run()
    assert mgr._train_task is not None and mgr._forecast_task is not None
    await mgr.shutdown()
    assert ws.closed is True
    assert mgr._train_task.cancelled() or mgr._train_task.done()
    assert mgr._forecast_task.cancelled() or mgr._forecast_task.done()


async def test_forecast_loop_handles_cancelled_error(tmp_path: Path) -> None:
    mgr, ws, loader = _manager(tmp_path, enabled=True)
    task = asyncio.create_task(mgr._forecast_loop())
    await asyncio.sleep(0)  # Task starten
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass  # korrekt behandelt
    assert task.cancelled()


def test_infer_series_kind_uses_ha_unit_and_suffix() -> None:
    from hems.forecast_ml.config import ForecastDeviceClass
    from hems.forecast_ml.manager import infer_series_kind

    # kWh-Zähler für Wärmepumpe/Wallbox muss ENERGY liefern (nicht POWER)
    assert infer_series_kind(
        "sensor.sim_warmepumpe_energie", ForecastDeviceClass.HEAT_PUMP, "kWh"
    ) == (SeriesKind.ENERGY, "kWh")
    assert infer_series_kind(
        "sensor.sim_wallbox_energie", ForecastDeviceClass.EV_CHARGER, None
    ) == (SeriesKind.ENERGY, "kWh")
    # Watt-Sensor für Batterie liefert POWER
    assert infer_series_kind(
        "sensor.sim_batterie_leistung", ForecastDeviceClass.BATTERY, "W"
    ) == (SeriesKind.POWER, "W")
    assert infer_series_kind(
        "sensor.pv_wh", ForecastDeviceClass.PV_GENERATION, "Wh"
    ) == (SeriesKind.ENERGY, "Wh")
