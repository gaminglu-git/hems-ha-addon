"""Bottom-Up-ML-Modellierung (Phase 2, FA-04).

Ein separates, CPU-freundliches Quantil-Modell pro Entität
(``HistGradientBoostingRegressor`` mit ``loss="quantile"``). Drei Modelle
(p10/p50/p90) je Entität, zeitlicher Holdout-Split, Cold-Start-Fallback mit
identischem Output-Schema, atomare und fehlertolerante Persistenz unter
``/data/models``. ``fit`` und ``predict`` laufen zwingend in ``asyncio.to_thread``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from zoneinfo import ZoneInfo

if TYPE_CHECKING:  # nur für Typprüfung; sklearn wird lazy importiert (NFA-01)
    from sklearn.ensemble import HistGradientBoostingRegressor

from pydantic import BaseModel, ConfigDict, Field

from hems.config import AppConfig
from hems.forecast_ml.config import ForecastDeviceClass, ForecastMlConfig
from hems.forecast_ml.data_loader import SeriesPoint, WeatherForecastPoint
from hems.forecast_ml.features import build_feature_rows, horizon_safe_lag_hours

logger = logging.getLogger(__name__)

ModelType = Literal["ml", "cold_start"]

_QUANTILES = (0.10, 0.50, 0.90)
_HOLDOUT_FRACTION = 0.20
_MIN_TRAIN_SAMPLES = 30
_SAFE_NAME = re.compile(r"[^a-z0-9_-]")

# Klassen, deren Prognose nicht negativ sein darf (nur battery darf negativ).
_NON_NEGATIVE_CLASSES = frozenset(
    {
        ForecastDeviceClass.PV_GENERATION,
        ForecastDeviceClass.BASELOAD,
        ForecastDeviceClass.HEAT_PUMP,
        ForecastDeviceClass.EV_CHARGER,
        ForecastDeviceClass.APPLIANCE_FLEXIBLE,
    }
)


class QuantilePoint(BaseModel):
    """Ein Quantil-Prognosepunkt (p10 <= p50 <= p90, clipping bereits angewandt)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    timestamp_utc: str
    p10: float
    p50: float
    p90: float


class ModelMetadata(BaseModel):
    """Persistierte Metadaten eines trainierten Modells."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    entity_id: str
    device_class: ForecastDeviceClass
    model_type: ModelType
    trained_at_utc: str
    mae: float = Field(ge=0.0)
    rmse: float = Field(ge=0.0)
    horizon_hours: int
    history_days: float = Field(ge=0.0)
    sklearn_version: str
    feature_names: list[str]


class ModelBundle(BaseModel):
    """Alles, was für Persistenz und Inferenz nötig ist."""

    model_config = ConfigDict(extra="forbid")

    metadata: ModelMetadata
    models: dict[str, Any] = Field(default_factory=dict)  # joblib Modelle
    # Cold-Start-Profil: (is_weekend, hour) -> [p10, p50, p90]
    profile: dict[str, list[float]] = Field(default_factory=dict)


class ForecastResult(BaseModel):
    """Einheitliches Rückgabe-Schema für ML- und Cold-Start-Pfad (FA-04.4)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    entity_id: str
    device_class: ForecastDeviceClass
    model_type: ModelType
    points: list[QuantilePoint]
    last_trained: str
    mae: float = Field(ge=0.0)
    rmse: float = Field(ge=0.0)
    history_days: float = Field(ge=0.0)


def _safe_name(entity_id: str) -> str:
    return _SAFE_NAME.sub("_", entity_id) or "entity"


def _format_utc(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


def _quantile(sorted_values: list[float], q: float) -> float:
    """Linear interpoliertes Quantil (pure Python, kein numpy-Direktimport nötig)."""
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = q * (len(sorted_values) - 1)
    lower = int(pos)
    upper = min(lower + 1, len(sorted_values) - 1)
    frac = pos - lower
    return sorted_values[lower] * (1.0 - frac) + sorted_values[upper] * frac


def _sklearn_version() -> str:
    """sklearn-Version erfragen, ohne die Bibliothek beim Modul-Import zu laden.

    ``import sklearn`` kostet ~140 MB RSS; Idle-Budget (NFA-01) verlangt, dass
    die ML-Stack-Importe erst beim ersten Training/Load anfallen.
    """
    import sklearn

    return sklearn.__version__


def _make_model(q: float) -> HistGradientBoostingRegressor:
    """Kleines, CPU-freundliches Quantil-Modell (RAM-Schonung)."""
    from sklearn.ensemble import HistGradientBoostingRegressor

    return HistGradientBoostingRegressor(
        loss="quantile",
        quantile=q,
        max_iter=100,
        max_leaf_nodes=15,
        min_samples_leaf=20,
        learning_rate=0.1,
        l2_regularization=1.0,
        random_state=42,
    )


def _build_samples(
    *,
    history: list[SeriesPoint],
    horizon_hours: int,
    device_class: ForecastDeviceClass,
    tz: Any,
    weather: list[WeatherForecastPoint] | None,
) -> tuple[list[list[float]], list[float], list[datetime], list[str]]:
    """Erzeugt (X, y, timestamps, feature_names) aus der Historie.

    Nur Zielpunkte mit ausreichendem Lookback (max. Lag) werden verwendet,
    damit keine künstlichen Null-Lags das Modell verzerren.
    """
    if not history:
        return [], [], [], []
    lags = horizon_safe_lag_hours(horizon_hours)
    max_lag = max(lags)
    min_ts = min(point.timestamp_utc for point in history)
    max_ts = max(point.timestamp_utc for point in history)
    span_hours = (max_ts - min_ts).total_seconds() / 3600.0
    effective_lag = max_lag if span_hours >= max_lag + _MIN_TRAIN_SAMPLES else min(lags)
    earliest = min_ts + timedelta(hours=effective_lag)
    targets = [point for point in history if point.timestamp_utc >= earliest]
    if not targets:
        return [], [], [], []
    timestamps = [point.timestamp_utc for point in targets]
    rows = build_feature_rows(
        history=history,
        target_timestamps=timestamps,
        horizon_hours=horizon_hours,
        device_class=device_class,
        tz=tz,
        weather=weather,
    )
    feature_names = sorted(rows[0].keys())
    x = [[row[name] for name in feature_names] for row in rows]
    y = [point.value for point in targets]
    return x, y, timestamps, feature_names


def _mae_rmse(actual: list[float], predicted: list[float]) -> tuple[float, float]:
    if not actual:
        return 0.0, 0.0
    errors = [float(a) - float(p) for a, p in zip(actual, predicted, strict=False)]
    mae = sum(abs(error) for error in errors) / len(errors)
    rmse = (sum(error * error for error in errors) / len(errors)) ** 0.5
    return mae, rmse


def _enforce_monotonic_and_clip(
    values: list[tuple[float, float, float]], device_class: ForecastDeviceClass
) -> list[tuple[float, float, float]]:
    """Erzwingt p10<=p50<=p90 pro Slot und clippt nicht-negative Klassen auf >=0."""
    result: list[tuple[float, float, float]] = []
    clip = device_class in _NON_NEGATIVE_CLASSES
    for p10, p50, p90 in values:
        low, mid, high = sorted((float(p10), float(p50), float(p90)))
        if clip:
            low, mid, high = max(0.0, low), max(0.0, mid), max(0.0, high)
        result.append((low, mid, high))
    return result


def _cold_start_profile(
    history: list[SeriesPoint], tz: Any
) -> dict[str, list[float]]:
    """Wochenprofil: (weekend, hour) -> [p10, p50, p90] aus der Historie."""
    buckets: dict[tuple[int, int], list[float]] = {}
    for point in history:
        local = point.timestamp_utc.astimezone(tz)
        key = (1 if local.weekday() >= 5 else 0, local.hour)
        buckets.setdefault(key, []).append(point.value)
    profile: dict[str, list[float]] = {}
    for (weekend, hour), values in buckets.items():
        ordered = sorted(values)
        profile[f"{weekend}_{hour:02d}"] = [
            _quantile(ordered, q) for q in _QUANTILES
        ]
    return profile


def _cold_start_predict(
    profile: dict[str, list[float]],
    target_timestamps: list[datetime],
    device_class: ForecastDeviceClass,
    tz: Any,
) -> list[tuple[float, float, float]]:
    values: list[tuple[float, float, float]] = []
    for ts in target_timestamps:
        local = ts.astimezone(tz)
        key = f"{1 if local.weekday() >= 5 else 0}_{local.hour:02d}"
        triple = profile.get(key, [0.0, 0.0, 0.0])
        values.append((triple[0], triple[1], triple[2]))
    return _enforce_monotonic_and_clip(values, device_class)


class ModelStore:
    """Atomare, fehlertolerante Persistenz der Modelle unter ``models_dir``."""

    def __init__(self, models_dir: Path) -> None:
        self._dir = models_dir

    def _path(self, entity_id: str) -> Path:
        return self._dir / f"{_safe_name(entity_id)}.joblib"

    def save_sync(self, bundle: ModelBundle) -> None:
        import joblib

        self._dir.mkdir(parents=True, exist_ok=True)
        target = self._path(bundle.metadata.entity_id)
        tmp = target.with_name(f".{target.name}.tmp")
        try:
            joblib.dump(bundle, tmp)
            os.replace(tmp, target)
        except (OSError, ValueError, TypeError) as exc:
            logger.error("Could not persist model %s: %s", bundle.metadata.entity_id, exc)
            tmp.unlink(missing_ok=True)
            raise

    def load_sync(self, entity_id: str) -> ModelBundle | None:
        """Lädt ein Modell; korrupte Dateien / Versionskonflikte -> None (kein Crash)."""
        path = self._path(entity_id)
        if not path.exists():
            return None
        import joblib

        try:
            bundle = joblib.load(path)
        except Exception as exc:  # noqa: BLE001 - bewusst: jede Ladefehlerart abfangen
            logger.warning(
                "Discarding unusable model %s (%s): %s", path.name, type(exc).__name__, exc
            )
            return None
        if not isinstance(bundle, ModelBundle):
            logger.warning("Unexpected model payload in %s; discarding", path.name)
            return None
        if bundle.metadata.sklearn_version != _sklearn_version():
            logger.warning(
                "sklearn version mismatch for %s (%s != %s); discarding",
                entity_id,
                bundle.metadata.sklearn_version,
                _sklearn_version(),
            )
            return None
        return bundle

    async def save(self, bundle: ModelBundle) -> None:
        await asyncio.to_thread(self.save_sync, bundle)

    async def load(self, entity_id: str) -> ModelBundle | None:
        return await asyncio.to_thread(self.load_sync, entity_id)


class QuantileModeler:
    """Trainiert und prognostiziert Quantil-Modelle pro Entität (FA-04)."""

    def __init__(self, config: AppConfig, store: ModelStore | None = None) -> None:
        self._config = config
        self._forecast: ForecastMlConfig = config.forecast_ml or ForecastMlConfig()
        models_dir = Path(self._forecast.models_dir)
        self._store = store or ModelStore(models_dir)
        self._tz = ZoneInfo(config.timezone)

    def _history_days(self, history: list[SeriesPoint]) -> float:
        if len(history) < 2:
            return 0.0
        span = max(p.timestamp_utc for p in history) - min(p.timestamp_utc for p in history)
        return span.total_seconds() / 86400.0

    def _train_sync(
        self,
        entity_id: str,
        device_class: ForecastDeviceClass,
        history: list[SeriesPoint],
        weather: list[WeatherForecastPoint] | None,
    ) -> ModelBundle:
        """CPU-lastiges Training (sync, läuft in to_thread)."""
        horizon = self._forecast.horizon_hours
        x, y, timestamps, feature_names = _build_samples(
            history=history,
            horizon_hours=horizon,
            device_class=device_class,
            tz=self._tz,
            weather=weather,
        )
        history_days = self._history_days(history)
        now_str = _format_utc(datetime.now(UTC))

        # Cold-Start-Pfad: zu wenig Historie ODER zu wenige Samples.
        if history_days < self._forecast.cold_start_days or len(x) < _MIN_TRAIN_SAMPLES:
            profile = _cold_start_profile(history, self._tz)
            metadata = ModelMetadata(
                entity_id=entity_id,
                device_class=device_class,
                model_type="cold_start",
                trained_at_utc=now_str,
                mae=0.0,
                rmse=0.0,
                horizon_hours=horizon,
                history_days=history_days,
                sklearn_version=_sklearn_version(),
                feature_names=feature_names,
            )
            return ModelBundle(metadata=metadata, models={}, profile=profile)

        # Zeitlicher Holdout-Split (NIEMALS random).
        split = max(1, int(len(x) * (1.0 - _HOLDOUT_FRACTION)))
        x_train, y_train = x[:split], y[:split]
        x_holdout, y_holdout = x[split:], y[split:]
        if len(x_holdout) < 1:
            x_train, y_train = x, y
            x_holdout, y_holdout = x[-1:], y[-1:]

        models: dict[str, Any] = {}
        for q in _QUANTILES:
            model = _make_model(q)
            model.fit(x_train, y_train)
            models[f"p{int(q * 100)}"] = model
        p50 = models["p50"].predict(x_holdout)
        mae, rmse = _mae_rmse(y_holdout, list(p50))

        metadata = ModelMetadata(
            entity_id=entity_id,
            device_class=device_class,
            model_type="ml",
            trained_at_utc=now_str,
            mae=mae,
            rmse=rmse,
            horizon_hours=horizon,
            history_days=history_days,
            sklearn_version=_sklearn_version(),
            feature_names=feature_names,
        )
        return ModelBundle(metadata=metadata, models=models)

    async def train(
        self,
        entity_id: str,
        device_class: ForecastDeviceClass,
        history: list[SeriesPoint],
        weather: list[WeatherForecastPoint] | None = None,
    ) -> ModelBundle:
        """Trainiert (via to_thread) und speichert atomar; liefert das Bundle."""
        bundle = await asyncio.to_thread(
            self._train_sync, entity_id, device_class, history, weather
        )
        await self._store.save(bundle)
        logger.info(
            "Trained %s: type=%s mae=%.1f rmse=%.1f days=%.1f",
            entity_id,
            bundle.metadata.model_type,
            bundle.metadata.mae,
            bundle.metadata.rmse,
            bundle.metadata.history_days,
        )
        return bundle

    def _predict_sync(
        self,
        bundle: ModelBundle,
        target_timestamps: list[datetime],
        history: list[SeriesPoint],
        weather: list[WeatherForecastPoint] | None,
    ) -> list[tuple[float, float, float]]:
        """CPU-lastige Inferenz (sync, läuft in to_thread)."""
        meta = bundle.metadata
        if meta.model_type == "cold_start":
            return _cold_start_predict(
                bundle.profile, target_timestamps, meta.device_class, self._tz
            )
        rows = build_feature_rows(
            history=history,
            target_timestamps=target_timestamps,
            horizon_hours=meta.horizon_hours,
            device_class=meta.device_class,
            tz=self._tz,
            weather=weather,
        )
        x = [[row[name] for name in meta.feature_names] for row in rows]
        triples: list[tuple[float, float, float]] = []
        for idx in range(len(target_timestamps)):
            row = x[idx]
            p10 = float(bundle.models["p10"].predict([row])[0])
            p50 = float(bundle.models["p50"].predict([row])[0])
            p90 = float(bundle.models["p90"].predict([row])[0])
            triples.append((p10, p50, p90))
        return _enforce_monotonic_and_clip(triples, meta.device_class)

    async def predict(
        self,
        entity_id: str,
        target_timestamps: list[datetime],
        history: list[SeriesPoint],
        weather: list[WeatherForecastPoint] | None = None,
        bundle: ModelBundle | None = None,
        device_class: ForecastDeviceClass = ForecastDeviceClass.BASELOAD,
    ) -> ForecastResult:
        """Prognostiziert Quantile. Bei fehlerhaftem Modell -> Cold-Start-Fallback."""
        if bundle is None:
            bundle = await self._store.load(entity_id)
        if bundle is None:
            logger.warning("No usable model for %s; using cold-start fallback", entity_id)
            bundle = await asyncio.to_thread(
                self._train_sync, entity_id, device_class, history, weather
            )
        triples = await asyncio.to_thread(
            self._predict_sync, bundle, target_timestamps, history, weather
        )
        points = [
            QuantilePoint(
                timestamp_utc=_format_utc(ts), p10=low, p50=mid, p90=high
            )
            for ts, (low, mid, high) in zip(target_timestamps, triples, strict=True)
        ]
        meta = bundle.metadata
        return ForecastResult(
            entity_id=entity_id,
            device_class=meta.device_class,
            model_type=meta.model_type,
            points=points,
            last_trained=meta.trained_at_utc,
            mae=meta.mae,
            rmse=meta.rmse,
            history_days=meta.history_days,
        )

    async def train_and_predict(
        self,
        entity_id: str,
        device_class: ForecastDeviceClass,
        history: list[SeriesPoint],
        target_timestamps: list[datetime],
        weather: list[WeatherForecastPoint] | None = None,
    ) -> ForecastResult:
        """Kombi für den täglichen Trainingszyklus (train + immediate predict)."""
        bundle = await self.train(entity_id, device_class, history, weather)
        return await self.predict(
            entity_id,
            target_timestamps,
            history,
            weather,
            bundle=bundle,
            device_class=device_class,
        )

    def metadata_path(self, entity_id: str) -> Path:
        """Pfad der Modell-Datei (für Tests/Diagnostics)."""
        return self._store._path(entity_id)
