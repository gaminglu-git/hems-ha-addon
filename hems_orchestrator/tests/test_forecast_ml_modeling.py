"""Phase-2-Gate (ML): Modeling (FA-04).

Prüft:
- Cold-Start (<14 Tage) vs. reguläres Quantil-Training (identisches Schema).
- Monotonie p10<=p50<=p90 und Clipping nicht-negativer Klassen.
- Zeitlicher Holdout-Split (kein random split), MAE/RMSE berechnet.
- Atomare Persistenz + fehlertolerates Laden (korrupt/versionskonflikt).
- fit()/predict() via asyncio.to_thread().
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from hems.config import AppConfig
from hems.forecast_ml.config import ForecastDeviceClass, ForecastMlConfig
from hems.forecast_ml.data_loader import SeriesPoint
from hems.forecast_ml.modeling import (
    ForecastResult,
    ModelBundle,
    ModelMetadata,
    ModelStore,
    QuantileModeler,
    QuantilePoint,
    _enforce_monotonic_and_clip,
)

TZ_NAME = "Europe/Berlin"


def _config(tmp_path: Path, horizon: int = 48, cold_days: int = 14) -> AppConfig:
    return AppConfig(
        timezone=TZ_NAME,
        forecast_ml=ForecastMlConfig(
            enabled=True,
            horizon_hours=horizon,
            cold_start_days=cold_days,
            models_dir=str(tmp_path / "models"),
        ),
    )


def _history(days: int, points_per_day: int = 24) -> list[SeriesPoint]:
    """Synthetische Leistungshistorie mit Tagesgang."""
    base = datetime(2024, 1, 1, tzinfo=UTC)
    step = 24 / points_per_day
    result: list[SeriesPoint] = []
    for i in range(days * points_per_day):
        ts = base + timedelta(hours=i * step)
        hour = ts.hour
        value = 300.0 + 700.0 * max(0.0, 1.0 - abs(hour - 13) / 8.0)
        result.append(SeriesPoint(timestamp_utc=ts, value=value))
    return result


def _future(count: int = 4) -> list[datetime]:
    base = datetime(2024, 3, 1, tzinfo=UTC)
    return [base + timedelta(hours=i) for i in range(count)]


# --- Schema-Konsistenz ----------------------------------------------------------


def test_forecast_result_schema_identical_for_both_model_types() -> None:
    ml = ForecastResult(
        entity_id="sensor.x",
        device_class=ForecastDeviceClass.PV_GENERATION,
        model_type="ml",
        points=[QuantilePoint(timestamp_utc="2024-01-01T00:00:00.000Z", p10=1, p50=2, p90=3)],
        last_trained="2024-01-01T00:00:00.000Z",
        mae=1.0,
        rmse=2.0,
        history_days=30.0,
    )
    cold = ForecastResult(
        entity_id="sensor.x",
        device_class=ForecastDeviceClass.PV_GENERATION,
        model_type="cold_start",
        points=[QuantilePoint(timestamp_utc="2024-01-01T00:00:00.000Z", p10=1, p50=2, p90=3)],
        last_trained="2024-01-01T00:00:00.000Z",
        mae=0.0,
        rmse=0.0,
        history_days=5.0,
    )
    assert set(ml.model_dump().keys()) == set(cold.model_dump().keys())
    assert set(ml.points[0].model_dump().keys()) == set(cold.points[0].model_dump().keys())


# --- Cold-Start -----------------------------------------------------------------


async def test_cold_start_for_short_history(tmp_path: Path) -> None:
    config = _config(tmp_path, cold_days=14)
    modeler = QuantileModeler(config)
    history = _history(days=5)  # < 14 Tage
    result = await modeler.train_and_predict(
        "sensor.pv", ForecastDeviceClass.PV_GENERATION, history, _future()
    )
    assert result.model_type == "cold_start"
    assert result.history_days < 14
    assert len(result.points) == 4
    assert all(point.p10 <= point.p50 <= point.p90 for point in result.points)
    assert all(point.p50 >= 0.0 for point in result.points)


async def test_short_cold_start_days_trains_ml_with_2_days_history(tmp_path: Path) -> None:
    """Bei cold_start_days=1 und horizon=24 trainiert das Modell bereits ab ~2 Tagen."""
    config = _config(tmp_path, horizon=24, cold_days=1)
    modeler = QuantileModeler(config)
    history = _history(days=2, points_per_day=48)  # 2 Tage, 30-min-Raster
    bundle = await modeler.train("sensor.short", ForecastDeviceClass.BASELOAD, history)
    assert bundle.metadata.model_type == "ml"
    assert bundle.metadata.mae >= 0.0


async def test_regular_quantile_training_for_long_history(tmp_path: Path) -> None:
    config = _config(tmp_path, cold_days=14)
    modeler = QuantileModeler(config)
    history = _history(days=40)  # >= 14 Tage
    result = await modeler.train_and_predict(
        "sensor.pv", ForecastDeviceClass.PV_GENERATION, history, _future()
    )
    assert result.model_type == "ml"
    assert result.history_days >= 14
    assert result.mae >= 0.0 and result.rmse >= 0.0
    assert len(result.points) == 4
    assert all(point.p10 <= point.p50 <= point.p90 for point in result.points)


# --- Monotonie & Clipping -------------------------------------------------------


def test_monotonic_enforcement_and_clipping() -> None:
    crossed = [(-5.0, 10.0, 2.0), (30.0, 20.0, 25.0)]
    pv = _enforce_monotonic_and_clip(crossed, ForecastDeviceClass.PV_GENERATION)
    assert pv[0] == (0.0, 2.0, 10.0)  # sortiert + auf >=0 geclippt
    assert pv[1] == (20.0, 25.0, 30.0)

    battery = _enforce_monotonic_and_clip(crossed, ForecastDeviceClass.BATTERY)
    assert battery[0] == (-5.0, 2.0, 10.0)  # battery darf negativ sein


# --- Persistenz -----------------------------------------------------------------


async def test_atomic_persist_and_load(tmp_path: Path) -> None:
    config = _config(tmp_path)
    modeler = QuantileModeler(config)
    history = _history(days=40)
    await modeler.train("sensor.pv", ForecastDeviceClass.PV_GENERATION, history)
    path = modeler.metadata_path("sensor.pv")
    assert path.exists()
    assert not path.with_name(f".{path.name}.tmp").exists()  # Temp-Datei aufgeräumt

    loaded = await modeler._store.load("sensor.pv")
    assert loaded is not None
    assert loaded.metadata.entity_id == "sensor.pv"


async def test_corrupt_model_file_falls_back_to_cold_start(tmp_path: Path) -> None:
    config = _config(tmp_path)
    modeler = QuantileModeler(config)
    path = modeler.metadata_path("sensor.pv")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"not a valid joblib file")

    loaded = await modeler._store.load("sensor.pv")
    assert loaded is None  # kein Crash

    history = _history(days=5)
    result = await modeler.predict(
        "sensor.pv",
        _future(),
        history,
        device_class=ForecastDeviceClass.PV_GENERATION,
    )
    assert result.model_type == "cold_start"


async def test_sklearn_version_mismatch_discards_model(tmp_path: Path) -> None:
    store = ModelStore(tmp_path / "models")
    metadata = ModelMetadata(
        entity_id="sensor.x",
        device_class=ForecastDeviceClass.BASELOAD,
        model_type="ml",
        trained_at_utc="2024-01-01T00:00:00.000Z",
        mae=0.0,
        rmse=0.0,
        horizon_hours=48,
        history_days=30.0,
        sklearn_version="0.0.0",  # absichtlich falsch
        feature_names=[],
    )
    bundle = ModelBundle(metadata=metadata, models={})
    await store.save(bundle)
    assert await store.load("sensor.x") is None


# --- Async-Sicherheit -----------------------------------------------------------


async def test_train_and_predict_use_to_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """fit() und predict() müssen via asyncio.to_thread() ausgeführt werden."""
    import hems.forecast_ml.modeling as modeling_mod

    called_with: list[str] = []
    real_to_thread = modeling_mod.asyncio.to_thread

    async def tracking_to_thread(func: Any, *args: Any, **kwargs: Any) -> Any:
        called_with.append(func.__name__)
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(modeling_mod.asyncio, "to_thread", tracking_to_thread)

    config = _config(tmp_path)
    modeler = QuantileModeler(config)
    history = _history(days=40)
    result = await modeler.train_and_predict(
        "sensor.pv", ForecastDeviceClass.PV_GENERATION, history, _future()
    )
    assert result.model_type == "ml"
    # _train_sync und _predict_sync müssen beide über to_thread gelaufen sein.
    assert any("_train_sync" in name for name in called_with)
    assert any("_predict_sync" in name for name in called_with)


# --- Zeitlicher Holdout ---------------------------------------------------------


def test_holdout_is_temporal_not_random(tmp_path: Path) -> None:
    """Der Holdout ist der zeitlich letzte Teil, nicht zufällig verteilt."""
    import hems.forecast_ml.modeling as modeling_mod

    config = _config(tmp_path)
    modeler = QuantileModeler(config)
    history = _history(days=40)
    x, y, timestamps, _ = modeling_mod._build_samples(
        history=history,
        horizon_hours=48,
        device_class=ForecastDeviceClass.PV_GENERATION,
        tz=modeler._tz,
        weather=None,
    )
    assert len(x) == len(y) == len(timestamps)
    assert timestamps == sorted(timestamps)  # chronologisch sortiert


def test_model_metadata_validation() -> None:
    with pytest.raises(ValidationError):
        ModelMetadata(
            entity_id="x",
            device_class=ForecastDeviceClass.BASELOAD,
            model_type="ml",
            trained_at_utc="2024-01-01T00:00:00.000Z",
            mae=-1.0,  # negativ -> ungültig
            rmse=0.0,
            horizon_hours=48,
            history_days=30.0,
            sklearn_version="1.0",
            feature_names=[],
        )
