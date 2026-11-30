"""Bottom-up-Aggregation (Phase 3, FA-05).

Summiert die Einzelprognosen zu vier Summenzeitreihen:
``total_consumption_forecast``, ``total_generation_forecast``,
``net_grid_forecast`` (Residual-Last) und ``flexible_load_forecast``.

Vorzeichen-Konvention (verbindlich):
- ``net_grid > 0`` = Netzbezug, ``net_grid < 0`` = Einspeisung.
- ``battery > 0`` = Laden (Verbrauch), ``battery < 0`` = Entladen (Erzeugung).
  Die Entlade-Menge geht als positiver Wert in ``total_generation`` ein.

Quantil-Logik: Summen werden quantilweise addiert (Monotonie bleibt erhalten).
Für ``net_grid`` wird **konservativ** gerechnet, nicht naiv p10-p10/p90-p90:

    net_p50 = cons_p50 - gen_p50
    net_p90 = cons_p90 - gen_p10   (viel Verbrauch, wenig PV)
    net_p10 = cons_p10 - gen_p90   (wenig Verbrauch, viel PV)

Alle Reihen werden auf demselben UTC-Zeitraster ausgerichtet; fehlende oder
fehlerhafte Einzel-Entitäten werden übersprungen (kein Abbruch der Aggregation).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict

from hems.forecast_ml.config import FLEXIBLE_DEVICE_CLASSES, ForecastDeviceClass
from hems.forecast_ml.modeling import ForecastResult

logger = logging.getLogger(__name__)


class AggregatePoint(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    timestamp_utc: str
    p10: float
    p50: float
    p90: float


class AggregateSeries(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    points: list[AggregatePoint]


class AggregationReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    generated_at_utc: str
    total_consumption_forecast: AggregateSeries
    total_generation_forecast: AggregateSeries
    net_grid_forecast: AggregateSeries
    flexible_load_forecast: AggregateSeries


Triple = tuple[float, float, float]  # (p10, p50, p90)


def _fmt(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


def _point_map(result: ForecastResult) -> dict[str, Triple]:
    out: dict[str, Triple] = {}
    for point in result.points:
        out[point.timestamp_utc] = (point.p10, point.p50, point.p90)
    return out


def _sum_triples(a: Triple, b: Triple) -> Triple:
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _zero() -> Triple:
    return (0.0, 0.0, 0.0)


def _battery_split(triple: Triple) -> tuple[Triple, Triple]:
    """Zerlegt battery in (Verbrauch, Erzeugung) gemäß Vorzeichen-Konvention.

    p50 >= 0 (Laden): Verbrauch = max(0, quantile), Erzeugung = 0.
    p50 < 0 (Entladen): Erzeugung = max(0, -quantil) mit invertierter
    Quantil-Reihenfolge (gen_p10 = -battery_p90, gen_p90 = -battery_p10),
    Verbrauch = 0.
    """
    p10, p50, p90 = triple
    if p50 >= 0.0:
        return (max(0.0, p10), max(0.0, p50), max(0.0, p90)), _zero()
    generation = (max(0.0, -p90), max(0.0, -p50), max(0.0, -p10))
    return _zero(), generation


def _net_grid(consumption: Triple, generation: Triple) -> Triple:
    """Konservative Residual-Last (siehe Modul-Docstring)."""
    c10, c50, c90 = consumption
    g10, g50, g90 = generation
    net = (c10 - g90, c50 - g50, c90 - g10)
    # Monotonie erzwingen (Schutz vor numerischen/pathologischen Eingaben).
    low, mid, high = sorted(net)
    return (low, mid, high)


def _to_series(name: str, timestamps: list[str], triples: list[Triple]) -> AggregateSeries:
    return AggregateSeries(
        name=name,
        points=[
            AggregatePoint(timestamp_utc=ts, p10=low, p50=mid, p90=high)
            for ts, (low, mid, high) in zip(timestamps, triples, strict=True)
        ],
    )


def aggregate(results: list[ForecastResult]) -> AggregationReport:
    """Aggregiert alle Einzelprognosen bottom-up (Fehler pro Entität isoliert)."""
    # Zeitachse: Vereinigung aller timestamps, sortiert (UTC ISO-8601 lexikografisch).
    timestamp_set: set[str] = set()
    valid: list[tuple[ForecastResult, dict[str, Triple]]] = []
    for result in results:
        try:
            mapping = _point_map(result)
        except (TypeError, ValueError, AttributeError) as exc:
            logger.warning("Skipping malformed forecast from %s: %s", result.entity_id, exc)
            continue
        if not mapping:
            logger.warning("Forecast %s has no points; skipping in aggregation", result.entity_id)
            continue
        timestamp_set.update(mapping)
        valid.append((result, mapping))
    timestamps = sorted(timestamp_set)

    consumption = [_zero() for _ in timestamps]
    generation = [_zero() for _ in timestamps]
    flexible = [_zero() for _ in timestamps]
    index = {ts: idx for idx, ts in enumerate(timestamps)}

    for result, mapping in valid:
        cls = result.device_class
        for ts, triple in mapping.items():
            idx = index[ts]
            if cls is ForecastDeviceClass.PV_GENERATION:
                generation[idx] = _sum_triples(generation[idx], triple)
            elif cls is ForecastDeviceClass.BATTERY:
                charge, discharge = _battery_split(triple)
                consumption[idx] = _sum_triples(consumption[idx], charge)
                generation[idx] = _sum_triples(generation[idx], discharge)
            else:
                # Verbraucherklassen (baseload, heat_pump, ev_charger, appliance_flexible).
                consumption[idx] = _sum_triples(consumption[idx], triple)
                if cls in FLEXIBLE_DEVICE_CLASSES:
                    flexible[idx] = _sum_triples(flexible[idx], triple)

    net = [_net_grid(consumption[i], generation[i]) for i in range(len(timestamps))]
    return AggregationReport(
        generated_at_utc=_fmt(datetime.now(UTC)),
        total_consumption_forecast=_to_series(
            "total_consumption_forecast", timestamps, consumption
        ),
        total_generation_forecast=_to_series("total_generation_forecast", timestamps, generation),
        net_grid_forecast=_to_series("net_grid_forecast", timestamps, net),
        flexible_load_forecast=_to_series("flexible_load_forecast", timestamps, flexible),
    )
