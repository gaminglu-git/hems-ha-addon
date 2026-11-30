"""Phase-3-Gate (ML): Aggregation (FA-05).

Prüft:
- net_grid > 0 = Bezug, < 0 = Einspeisung.
- battery > 0 = Laden (Verbrauch), < 0 = Entladen (Erzeugung).
- Konservative net_grid-Quantile: p50=cons_p50-gen_p50,
  p90=cons_p90-gen_p10, p10=cons_p10-gen_p90.
- Monotonie p10<=p50<=p90.
- Fehlende Entität / leere Liste bricht Aggregation nicht ab.
- Alle Reihen auf demselben UTC-Zeitraster.
"""

from __future__ import annotations

from hems.forecast_ml.aggregator import aggregate
from hems.forecast_ml.config import ForecastDeviceClass
from hems.forecast_ml.modeling import ForecastResult, QuantilePoint

TS1 = "2024-01-01T00:00:00.000Z"
TS2 = "2024-01-01T01:00:00.000Z"


def _result(
    entity: str, cls: ForecastDeviceClass, points: list[tuple[str, float, float, float]]
) -> ForecastResult:
    return ForecastResult(
        entity_id=entity,
        device_class=cls,
        model_type="ml",
        points=[
            QuantilePoint(timestamp_utc=ts, p10=p10, p50=p50, p90=p90)
            for ts, p10, p50, p90 in points
        ],
        last_trained="2024-01-01T00:00:00.000Z",
        mae=0.0,
        rmse=0.0,
        history_days=30.0,
    )


def test_net_grid_conservative_quantiles_and_sign() -> None:
    """Netzlast: konservative Quantile, Vorzeichen Bezug positiv."""
    # Verbrauch: p10=100, p50=200, p90=300. Erzeugung: p10=50, p50=100, p90=150.
    consumption = _result("sensor.base", ForecastDeviceClass.BASELOAD, [(TS1, 100, 200, 300)])
    generation = _result(
        "sensor.pv", ForecastDeviceClass.PV_GENERATION, [(TS1, 50, 100, 150)]
    )
    report = aggregate([consumption, generation])
    net = report.net_grid_forecast.points[0]
    assert net.p50 == 100.0  # 200 - 100
    assert net.p90 == 250.0  # 300 - 50 (viel Verbrauch, wenig PV)
    assert net.p10 == -50.0  # 100 - 150 (wenig Verbrauch, viel PV)
    assert net.p10 <= net.p50 <= net.p90


def test_net_grid_export_negative_when_generation_dominates() -> None:
    """Einspeisung: net_grid < 0, p10 (größte Einspeisung) am negativsten."""
    consumption = _result("sensor.base", ForecastDeviceClass.BASELOAD, [(TS1, 10, 20, 30)])
    generation = _result("sensor.pv", ForecastDeviceClass.PV_GENERATION, [(TS1, 200, 300, 400)])
    net = aggregate([consumption, generation]).net_grid_forecast.points[0]
    assert net.p50 == -280.0  # 20 - 300
    assert net.p10 == -390.0  # 10 - 400 (max. Einspeisung)
    assert net.p90 == -170.0  # 30 - 200 (min. Einspeisung)


def test_battery_sign_convention_charge_vs_discharge() -> None:
    """battery > 0 = Laden (Verbrauch); battery < 0 = Entladen (Erzeugung)."""
    # Laden: 500 W (alle Quantile positiv) -> Erhöht Verbrauch.
    charge = _result("sensor.bat_c", ForecastDeviceClass.BATTERY, [(TS1, 400, 500, 600)])
    report_c = aggregate([charge])
    assert report_c.total_consumption_forecast.points[0].p50 == 500.0
    assert report_c.total_generation_forecast.points[0].p50 == 0.0

    # Entladen: p50=-500 -> Erzeugung 500 W (invertierte Quantile).
    discharge = _result("sensor.bat_d", ForecastDeviceClass.BATTERY, [(TS1, -600, -500, -400)])
    report_d = aggregate([discharge])
    gen = report_d.total_generation_forecast.points[0]
    assert gen.p50 == 500.0
    assert gen.p10 == 400.0  # -(-600)?? gen_p10 = -battery_p90 = -(-400) = 400
    assert gen.p90 == 600.0  # -battery_p10 = 600
    assert report_d.total_consumption_forecast.points[0].p50 == 0.0


def test_flexible_load_sum() -> None:
    """flexible_load = heat_pump + ev_charger + appliance_flexible."""
    hp = _result("sensor.hp", ForecastDeviceClass.HEAT_PUMP, [(TS1, 100, 200, 300)])
    ev = _result("sensor.ev", ForecastDeviceClass.EV_CHARGER, [(TS1, 500, 1000, 1500)])
    flex = _result("sensor.appl", ForecastDeviceClass.APPLIANCE_FLEXIBLE, [(TS1, 10, 20, 30)])
    base = _result("sensor.base", ForecastDeviceClass.BASELOAD, [(TS1, 50, 100, 150)])
    report = aggregate([hp, ev, flex, base])
    fl = report.flexible_load_forecast.points[0]
    assert (fl.p10, fl.p50, fl.p90) == (610.0, 1220.0, 1830.0)
    # Grundlast zählt nicht als flexibel.
    assert fl.p50 == 200 + 1000 + 20


def test_missing_entity_and_empty_list_do_not_abort() -> None:
    """Fehlerhafte/leere Einzel-Entitäten dürfen die Aggregation nicht abbrechen."""
    good = _result("sensor.pv", ForecastDeviceClass.PV_GENERATION, [(TS1, 10, 20, 30)])
    empty = _result("sensor.empty", ForecastDeviceClass.BASELOAD, [])
    report = aggregate([good, empty])
    assert len(report.total_generation_forecast.points) == 1
    assert len(report.total_consumption_forecast.points) == 1
    assert report.total_consumption_forecast.points[0].p50 == 0.0
    empty_report = aggregate([])
    assert empty_report.net_grid_forecast.points == []


def test_common_utc_grid_alignment() -> None:
    """Alle Aggregat-Reihen teilen dieselbe, sortierte UTC-Zeitachse."""
    a = _result("sensor.pv", ForecastDeviceClass.PV_GENERATION, [(TS2, 20, 30, 40)])
    b = _result("sensor.base", ForecastDeviceClass.BASELOAD, [(TS1, 10, 20, 30), (TS2, 10, 20, 30)])
    report = aggregate([a, b])
    expected_timestamps = [TS1, TS2]
    for series in (
        report.total_consumption_forecast,
        report.total_generation_forecast,
        report.net_grid_forecast,
        report.flexible_load_forecast,
    ):
        assert [p.timestamp_utc for p in series.points] == expected_timestamps


def test_monotonicity_holds_for_all_aggregates() -> None:
    a = _result("sensor.pv", ForecastDeviceClass.PV_GENERATION, [(TS1, 50, 100, 150)])
    b = _result("sensor.base", ForecastDeviceClass.BASELOAD, [(TS1, 100, 200, 300)])
    report = aggregate([a, b])
    for series in (
        report.total_consumption_forecast,
        report.total_generation_forecast,
        report.net_grid_forecast,
        report.flexible_load_forecast,
    ):
        for point in series.points:
            assert point.p10 <= point.p50 <= point.p90
