"""Tests für den realitätsnahen Closed-Loop-MQTT-Anlagensimulator."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from hems.config import AppConfig
from hems.hil.mqtt_simulator import (
    MqttPlantSimulator,
    RealisticPlantModel,
    SimScenario,
    SimulatorOptions,
    WeatherPreset,
    build_ha_discovery_payloads,
)
from hems.models import HeatpumpSGReadyMode


def test_app_config_simulation_mode_default_false() -> None:
    cfg = AppConfig()
    assert cfg.simulation_mode is False
    cfg_on = AppConfig(simulation_mode=True)
    assert cfg_on.simulation_mode is True


def test_plant_model_pv_season_and_eeg_curtailment() -> None:
    opts = SimulatorOptions(
        pv_peak_w=10000.0,
        eeg_feedin_limit_pct=60.0,
        weather=WeatherPreset.SUNNY,
    )
    summer_noon = datetime(2026, 6, 21, 11, 0, tzinfo=UTC)  # 13:00 MESZ
    winter_noon = datetime(2026, 12, 21, 11, 30, tzinfo=UTC)  # 12:30 MEZ

    m_summer = RealisticPlantModel(opts, start_utc=summer_noon)
    m_winter = RealisticPlantModel(opts, start_utc=winter_noon)
    snap_s = m_summer.step(1.0)
    snap_w = m_winter.step(1.0)

    assert snap_s.p_pv_raw_w > snap_w.p_pv_raw_w > 0.0
    # § 9 EEG: Einspeisung darf 60 % von pv_peak_w (6000 W) nicht deutlich überschreiten
    assert -snap_s.inputs.p_grid_before_w <= 6050.0


def test_plant_model_battery_cc_cv_derating_and_wallbox_min_power() -> None:
    opts = SimulatorOptions(
        battery_capacity_wh=10000.0,
        battery_max_charge_w=5000.0,
        wallbox_min_power_w=1380.0,
    )
    model = RealisticPlantModel(opts, start_utc=datetime(2026, 5, 1, 20, 0, tzinfo=UTC))
    model.soc_battery_pct = 95.0
    model.ev_connected_override = True
    model.set_commands(battery_w=5000.0, wallbox_w=800.0)  # Wallbox unter 1380 W -> 0 W

    snap = model.step(5.0)
    # Über 90 % SoC wird Ladeleistung gedrosselt (bei 95 % auf ~50 % = 2500 W)
    assert 0.0 < snap.p_battery_w <= 2600.0
    assert snap.p_wallbox_w == 0.0

    # Jetzt gültige Wallbox-Leistung (11 kW) -> Rampe lädt EV und erhöht SoC + kWh-Zähler
    soc_before = model.soc_ev_pct
    model.set_commands(wallbox_w=11000.0)
    snap2 = model.step(10.0)
    assert snap2.p_wallbox_w > 1380.0
    assert snap2.inputs.soc_ev_pct > soc_before
    assert snap2.e_wallbox_kwh > 0.0


def test_plant_model_heatpump_sg_ready_and_csv_replay(tmp_path: Path) -> None:
    csv_file = tmp_path / "opsd_sample.csv"
    csv_file.write_text("p_pv_w,p_house_base_w\n3200.0,650.0\n", encoding="utf-8")

    opts = SimulatorOptions(csv_path=csv_file, heatpump_nominal_power_w=3000.0)
    model = RealisticPlantModel(opts, start_utc=datetime(2026, 1, 15, 10, 0, tzinfo=UTC))
    model.set_commands(heatpump_mode=HeatpumpSGReadyMode.FORCED)
    snap = model.step(4.0)

    assert snap.inputs.p_house_base_w == 650.0
    assert snap.p_heatpump_w > 2000.0

    model.set_commands(heatpump_mode=HeatpumpSGReadyMode.BLOCKED)
    snap_blocked = model.step(20.0)
    assert snap_blocked.p_heatpump_w < 50.0


def test_mqtt_simulator_incoming_commands_and_discovery() -> None:
    sim = MqttPlantSimulator(SimulatorOptions(topic_prefix="hems"))

    assert sim.handle_incoming("hems_sim/switch/sim_14a_dimming/set", b"ON") == "dso_14a"
    assert sim.model.dso_14a_active is True

    assert sim.handle_incoming("hems_sim/select/sim_weather_preset/set", b"sunny") == "weather"
    assert sim.model.weather is WeatherPreset.SUNNY

    assert sim.handle_incoming("hems_sim/select/sim_time_speed/set", b"60x") == "time_speed"
    assert sim.model.time_speed == 60.0

    sim.handle_incoming("hems/shadow/cmd/wallbox_w", b"7360.0")
    sim.handle_incoming("hems/shadow/cmd/battery_w", b"-1500.0")
    sim.handle_incoming("hems/shadow/cmd/heatpump_sg_ready", b"forced")
    assert sim.model._cmd_wallbox_w == 7360.0
    assert sim.model._cmd_battery_w == -1500.0
    assert sim.model._cmd_hp_mode is HeatpumpSGReadyMode.FORCED

    discovery = build_ha_discovery_payloads()
    topics = [t for t, _ in discovery]
    assert "homeassistant/sensor/hems_plant_simulator/pv_power/config" in topics
    assert "homeassistant/switch/hems_plant_simulator/sim_14a_dimming/config" in topics
    assert "homeassistant/select/hems_plant_simulator/sim_weather_preset/config" in topics


def test_plant_model_ev_commute_discharge_and_hp_hysteresis() -> None:
    opts = SimulatorOptions(time_speed=60.0)
    # Werktag 10:00 MESZ -> E-Auto unterwegs
    model = RealisticPlantModel(opts, start_utc=datetime(2026, 6, 15, 8, 0, tzinfo=UTC))
    model.soc_ev_pct = 80.0
    snap = model.step(60.0)  # 60s * 60x = 1h simuliert
    assert snap.inputs.ev_connected is False
    assert snap.inputs.soc_ev_pct < 80.0  # Fahrverbrauch wurde abgezogen

    # Hysterese in NORMAL: bei 46.5 °C (zwischen 44.8 und 48.5) bleibt WP aus wenn _hp_heating=False
    model.t_buffer_c = 46.5
    model._hp_heating = False
    model.set_commands(heatpump_mode=HeatpumpSGReadyMode.NORMAL)
    snap2 = model.step(1.0)
    assert snap2.p_heatpump_w < 50.0
    # Unter 44.8 °C schaltet WP ein und bleibt über 46.5 °C an
    model.t_buffer_c = 44.5
    snap3 = model.step(1.0)
    assert snap3.p_heatpump_w > 0.0
    assert model._hp_heating is True


def test_plant_model_holidays_vacation_and_anomalies() -> None:
    # 1. Gesetzlicher Feiertag (25.12.2026 ist Freitag): EV bleibt wie am Wochenende zu Hause
    christmas = datetime(2026, 12, 25, 10, 0, tzinfo=UTC)
    m_hol = RealisticPlantModel(SimulatorOptions(), start_utc=christmas)
    snap_hol = m_hol.step(1.0)
    assert snap_hol.inputs.ev_connected is True

    # 2. Urlaub (VACATION): Standby-Last (~145 W), EV weg, WP im Absenkbetrieb (-3 K)
    m_vac = RealisticPlantModel(
        SimulatorOptions(scenario=SimScenario.VACATION),
        start_utc=datetime(2026, 6, 15, 19, 0, tzinfo=UTC),
    )
    m_vac.t_buffer_c = 43.0  # Normalerweise an (<44.8), im Urlaub erst <41.8
    m_vac._hp_heating = False
    snap_vac = m_vac.step(1.0)
    assert snap_vac.inputs.ev_connected is False
    assert snap_vac.inputs.p_house_base_w < 200.0
    assert snap_vac.p_heatpump_w == 0.0

    # 3. Anomalien: PV-Schnee & negativer Strompreis + HA-Select-Steuerung
    sim = MqttPlantSimulator(SimulatorOptions(pv_peak_w=10000.0, weather=WeatherPreset.SUNNY))
    assert sim.handle_incoming("hems_sim/select/sim_scenario/set", b"pv_snow") == "scenario"
    sim.model._sim_time = datetime(2026, 6, 21, 11, 0, tzinfo=UTC)
    snap_snow = sim.model.step(1.0)
    assert snap_snow.p_pv_raw_w < 500.0

    assert sim.handle_incoming("hems_sim/select/sim_scenario/set", b"negative_price") == "scenario"
    snap_neg = sim.model.step(1.0)
    assert snap_neg.inputs.tariff_ct_kwh < 0.0

    topics = [t for t, _ in build_ha_discovery_payloads()]
    assert "homeassistant/select/hems_plant_simulator/sim_scenario/config" in topics
