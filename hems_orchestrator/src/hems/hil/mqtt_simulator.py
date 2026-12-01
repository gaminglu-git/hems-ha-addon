"""Realitätsnaher Closed-Loop-MQTT-Anlagensimulator (Variante A: CLI & Variante B: Add-on).

Simuliert ohne reale Hardware ein Einfamilienhaus mit:
- PV-Anlage (Jahreszeit, Sonnenstand, stochastischer Wolkendurchzug, § 9 EEG 60%-Abregelung)
- LiFePO4-Batteriespeicher (Rampenrate, CC/CV-Derating ab 90 % SoC, Standby, eta=0.95)
- Wallbox & E-Auto (Fahrplan/Override, 2.5s Laderampe, 1380 W Min-Schwelle, 100 % Ladeende)
- Wärmepumpe & Pufferspeicher (Außentemperatur-COP, SG-Ready 1..4, Gebäudewärmeverlust)
- Hausgrundlast (VDI-4655-ähnliches H25-Profil oder optionales OPSD/CSV-Replay + Rauschen)

Publiziert Home-Assistant-MQTT-Discovery-Payloads (inkl. kWh-Zähler für das Energy-Dashboard
und interaktiver Test-Schalter für § 14a-Dimmung, EV-Stecker, Wetter-Preset und Zeitraffer)
und schließt den Regelkreis über ``hems/sensors/state`` sowie ``hems/(shadow/)cmd/...``.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
import math
import random
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import aiomqtt
from pydantic import BaseModel, ConfigDict, Field

from hems.config import AppConfig, load_config
from hems.forecast_ml.features import _is_de_holiday
from hems.io.mqtt_client import actuator_topics, resolve_mqtt_credentials
from hems.models import HeatpumpSGReadyMode, SystemInputs

logger = logging.getLogger(__name__)

_SIM_DEVICE_ID = "hems_plant_simulator"
_SIM_PREFIX = "hems_sim"
_DISCOVERY_PREFIX = "homeassistant"


class WeatherPreset(str, Enum):
    """Wählbare Wetter-Szenarien (auch live über HA-Select umschaltbar)."""

    SUNNY = "sunny"
    PARTLY_CLOUDY = "partly_cloudy"
    WINTER_CLOUDY = "winter_cloudy"


class SimScenario(str, Enum):
    """Alltags- und Anomalie-Szenarien (Feiertag, Urlaub, Homeoffice, Störung)."""

    NORMAL = "normal"
    HOLIDAY = "holiday"
    HOMEOFFICE = "homeoffice"
    VACATION = "vacation"
    HIGH_LOAD = "high_load"
    PV_SNOW = "pv_snow"
    NEGATIVE_PRICE = "negative_price"


class SimulatorOptions(BaseModel):
    """Konfiguration des Anlagensimulators."""

    model_config = ConfigDict(extra="forbid")

    mqtt_host: str = "core-mosquitto"
    mqtt_port: int = Field(default=1883, ge=1, le=65535)
    mqtt_username: str = ""
    mqtt_password: str = ""
    topic_prefix: str = "hems"
    dry_run: bool = True
    timezone: str = "Europe/Berlin"

    pv_peak_w: float = Field(default=8500.0, ge=0.0)
    eeg_feedin_limit_pct: float = Field(default=60.0, ge=0.0, le=100.0)
    battery_capacity_wh: float = Field(default=10000.0, ge=0.0)
    battery_max_charge_w: float = Field(default=5000.0, ge=0.0)
    battery_max_discharge_w: float = Field(default=5000.0, ge=0.0)
    wallbox_max_power_w: float = Field(default=11000.0, ge=0.0)
    wallbox_min_power_w: float = Field(default=1380.0, ge=0.0)
    ev_capacity_wh: float = Field(default=60000.0, ge=1000.0)
    heatpump_nominal_power_w: float = Field(default=2500.0, ge=0.0)
    house_annual_kwh: float = Field(default=4200.0, ge=500.0)

    weather: WeatherPreset = WeatherPreset.PARTLY_CLOUDY
    scenario: SimScenario = SimScenario.NORMAL
    time_speed: float = Field(default=1.0, ge=1.0, le=360.0)
    tick_interval_s: float = Field(default=1.0, ge=0.2, le=10.0)
    seed: int = 42
    csv_path: Path | None = None


class PlantSnapshot(BaseModel):
    """Vollständiger physikalischer Zustand eines Simulationsschritts."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    timestamp_utc: datetime
    inputs: SystemInputs
    p_pv_raw_w: float
    p_battery_w: float
    p_wallbox_w: float
    p_heatpump_w: float
    t_outdoor_c: float
    cloud_factor: float
    e_pv_kwh: float
    e_grid_import_kwh: float
    e_grid_export_kwh: float
    e_wallbox_kwh: float
    e_heatpump_kwh: float
    e_battery_charge_kwh: float
    e_battery_discharge_kwh: float


def _load_csv_profile(csv_path: Path) -> list[dict[str, float]]:
    """Lädt optionale Zeitreihen (OPSD / Quasi-HIL CSV) mit p_pv_w & p_house_base_w."""
    rows: list[dict[str, float]] = []
    with csv_path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        for raw in reader:
            pv = float(raw.get("p_pv_w") or raw.get("pv_w") or 0.0)
            house = float(raw.get("p_house_base_w") or raw.get("house_w") or 400.0)
            rows.append({"p_pv_w": max(0.0, pv), "p_house_base_w": max(50.0, house)})
    return rows


def _h25_base_factor(hour_float: float) -> float:
    """Normierter VDI-4655-ähnlicher Haushalts-Tagesgang (Mittelwert ≈ 1.0)."""
    morning = 0.75 * math.exp(-0.5 * ((hour_float - 7.5) / 1.4) ** 2)
    midday = 0.35 * math.exp(-0.5 * ((hour_float - 12.8) / 1.6) ** 2)
    evening = 1.35 * math.exp(-0.5 * ((hour_float - 19.5) / 2.1) ** 2)
    night_base = 0.42
    return night_base + morning + midday + evening


class RealisticPlantModel:
    """Deterministisches, physikalisch gekoppeltes Haus-/Anlagenmodell."""

    def __init__(
        self,
        options: SimulatorOptions,
        start_utc: datetime | None = None,
    ) -> None:
        self._opt = options
        self._tz = ZoneInfo(options.timezone)
        self._rng = random.Random(options.seed)
        self._sim_time = start_utc or datetime.now(UTC)

        # Anfangszustände
        self.soc_battery_pct: float = 52.0
        self.soc_ev_pct: float = 35.0
        self.t_buffer_c: float = 44.8
        self.weather: WeatherPreset = options.weather
        self.scenario: SimScenario = options.scenario
        self.time_speed: float = options.time_speed
        self.dso_14a_active: bool = False
        self.dso_14a_limit_w: float = 4200.0
        self.ev_connected_override: bool | None = None

        # Aktuelle Aktor-Istwerte & Sollwerte (mit Trägheit)
        self._cmd_wallbox_w: float = 0.0
        self._cmd_battery_w: float = 0.0
        self._cmd_hp_mode: HeatpumpSGReadyMode = HeatpumpSGReadyMode.NORMAL
        self._actual_wallbox_w: float = 0.0
        self._actual_battery_w: float = 0.0
        self._actual_hp_w: float = 0.0

        # Wolkenzustand (Ornstein-Uhlenbeck-artig um Preset-Mittelwert)
        self._cloud_factor: float = 0.85

        # Wärmepumpen-Hysterese & Haushalts-Lastspitzen (Gerätepulse)
        self._hp_heating: bool = True
        self._burst_remaining_s: float = 0.0
        self._burst_power_w: float = 0.0

        # Kumulative Energiezähler (kWh) für HA Energy Dashboard
        self.e_pv_kwh: float = 0.0
        self.e_grid_import_kwh: float = 0.0
        self.e_grid_export_kwh: float = 0.0
        self.e_wallbox_kwh: float = 0.0
        self.e_heatpump_kwh: float = 0.0
        self.e_battery_charge_kwh: float = 0.0
        self.e_battery_discharge_kwh: float = 0.0

        self._csv_rows: list[dict[str, float]] = (
            _load_csv_profile(options.csv_path) if options.csv_path is not None else []
        )
        self._step_idx: int = 0

    def set_commands(
        self,
        *,
        wallbox_w: float | None = None,
        battery_w: float | None = None,
        heatpump_mode: HeatpumpSGReadyMode | None = None,
    ) -> None:
        if wallbox_w is not None:
            self._cmd_wallbox_w = max(0.0, min(self._opt.wallbox_max_power_w, wallbox_w))
        if battery_w is not None:
            self._cmd_battery_w = max(
                -self._opt.battery_max_discharge_w,
                min(self._opt.battery_max_charge_w, battery_w),
            )
        if heatpump_mode is not None:
            self._cmd_hp_mode = heatpump_mode

    def _outdoor_temp_c(self, local_dt: datetime) -> float:
        doy = local_dt.timetuple().tm_yday
        # Jahresmittel ~10.5 °C, Amplitude ±9 °C (Winter ~1.5 °C, Sommer ~19.5 °C)
        seasonal = 10.5 - 9.0 * math.cos(2.0 * math.pi * (doy - 20) / 365.25)
        if self.weather == WeatherPreset.WINTER_CLOUDY:
            seasonal = min(seasonal, 3.0)
        hour_f = local_dt.hour + local_dt.minute / 60.0
        diurnal = -3.2 * math.cos(2.0 * math.pi * (hour_f - 3.5) / 24.0)
        return seasonal + diurnal

    def _update_cloud_factor(self, dt_s: float) -> float:
        if self.weather == WeatherPreset.SUNNY:
            target, sigma, floor = 0.96, 0.02, 0.80
        elif self.weather == WeatherPreset.WINTER_CLOUDY:
            target, sigma, floor = 0.28, 0.05, 0.10
        else:
            target, sigma, floor = 0.72, 0.14, 0.15
        # Mean-reversion + stochastische Wolkenböe
        reversion = 0.08 * (target - self._cloud_factor) * min(dt_s, 10.0)
        noise = self._rng.gauss(0.0, sigma * math.sqrt(min(dt_s, 10.0) / 5.0))
        self._cloud_factor = max(floor, min(1.0, self._cloud_factor + reversion + noise))
        return self._cloud_factor

    def _clear_sky_pv_w(self, local_dt: datetime) -> float:
        doy = local_dt.timetuple().tm_yday
        # Tageslänge & Sonnenhöhe nach Jahreszeit
        season_scale = 0.62 + 0.36 * (-math.cos(2.0 * math.pi * (doy - 10) / 365.25))
        day_half_span_h = 4.2 + 3.8 * (-math.cos(2.0 * math.pi * (doy - 10) / 365.25)) * 0.5 + 1.9
        solar_noon = 13.0 if local_dt.dst() else 12.2
        hour_f = local_dt.hour + local_dt.minute / 60.0 + local_dt.second / 3600.0
        delta_h = abs(hour_f - solar_noon)
        if delta_h >= day_half_span_h:
            return 0.0
        elevation = math.cos(0.5 * math.pi * (delta_h / day_half_span_h))
        return self._opt.pv_peak_w * season_scale * (elevation ** 1.35)

    def _is_free_day(self, local_dt: datetime) -> bool:
        return (
            local_dt.weekday() >= 5
            or _is_de_holiday(local_dt.date())
            or self.scenario == SimScenario.HOLIDAY
        )

    def _ev_schedule(self, local_dt: datetime) -> tuple[bool, float]:
        if self.ev_connected_override is not None:
            connected = self.ev_connected_override
        elif self.scenario == SimScenario.VACATION:
            connected = False
        elif self.scenario == SimScenario.HOMEOFFICE or self._is_free_day(local_dt):
            connected = True
        else:
            hour_f = local_dt.hour + local_dt.minute / 60.0
            # Werktags zwischen 07:30 und 17:30 unterwegs
            connected = not (7.5 <= hour_f < 17.5)
        if not connected:
            return False, 0.0
        # Nächste Abfahrt 07:30 lokal
        next_dep = local_dt.replace(hour=7, minute=30, second=0, microsecond=0)
        if next_dep <= local_dt:
            next_dep += timedelta(days=1)
        return True, (next_dep - local_dt).total_seconds() / 60.0

    def step(self, real_dt_s: float) -> PlantSnapshot:
        """Führt genau einen Simulationsschritt aus und aktualisiert alle Zustände."""
        sim_dt_s = max(0.1, real_dt_s * self.time_speed)
        dt_h = sim_dt_s / 3600.0
        self._sim_time += timedelta(seconds=sim_dt_s)
        local_dt = self._sim_time.astimezone(self._tz)

        t_out_c = self._outdoor_temp_c(local_dt)
        cloud = self._update_cloud_factor(sim_dt_s)

        # 1. Hausgrundlast & ungedrosselte PV (CSV oder synthetisch)
        if self._csv_rows:
            row = self._csv_rows[self._step_idx % len(self._csv_rows)]
            p_pv_raw_w = row["p_pv_w"]
            p_house_w = row["p_house_base_w"]
        else:
            hour_f = local_dt.hour + local_dt.minute / 60.0
            if self.scenario == SimScenario.VACATION:
                # Urlaub: reine Standby-Grundlast (Kühlschrank, Router, keine Pulse)
                p_house_w = max(80.0, 145.0 + self._rng.gauss(0.0, 8.0))
            else:
                eff_hour = (hour_f - 1.5) % 24.0 if self._is_free_day(local_dt) else hour_f
                mean_w = (self._opt.house_annual_kwh * 1000.0) / 8760.0
                if self._burst_remaining_s > 0.0:
                    self._burst_remaining_s = max(0.0, self._burst_remaining_s - sim_dt_s)
                    if self._burst_remaining_s == 0.0:
                        self._burst_power_w = 0.0
                elif 6.5 <= hour_f <= 22.0 and self._rng.random() < (sim_dt_s / 1800.0):
                    # Realistischer Haushalts-Gerätepuls (Wasserkocher, Kaffeemaschine, Herd)
                    self._burst_power_w = self._rng.uniform(1200.0, 2200.0)
                    self._burst_remaining_s = self._rng.uniform(120.0, 480.0)
                extra_w = 0.0
                if self.scenario == SimScenario.HOMEOFFICE and 9.0 <= hour_f <= 17.0:
                    extra_w += 250.0
                elif self.scenario == SimScenario.HIGH_LOAD and 18.0 <= hour_f <= 22.5:
                    extra_w += 1400.0
                p_house_w = max(
                    80.0,
                    mean_w * _h25_base_factor(eff_hour)
                    + self._burst_power_w
                    + extra_w
                    + self._rng.gauss(0.0, 12.0),
                )
            p_pv_raw_w = self._clear_sky_pv_w(local_dt) * cloud
            if self.scenario == SimScenario.PV_SNOW:
                p_pv_raw_w *= 0.03

        # 2. Batterie (Rampenrate + CC/CV-Derating > 90 % SoC + Grenzen)
        target_bat = self._cmd_battery_w
        if self.soc_battery_pct >= 100.0 and target_bat > 0.0:
            target_bat = 0.0
        elif self.soc_battery_pct > 90.0 and target_bat > 0.0:
            derate = max(0.1, (100.0 - self.soc_battery_pct) / 10.0)
            target_bat = min(target_bat, self._opt.battery_max_charge_w * derate)
        if self.soc_battery_pct <= 10.0 and target_bat < 0.0:
            target_bat = 0.0
        max_ramp_bat = 2500.0 * sim_dt_s
        diff_bat = target_bat - self._actual_battery_w
        if abs(diff_bat) > max_ramp_bat:
            diff_bat = math.copysign(max_ramp_bat, diff_bat)
        self._actual_battery_w += diff_bat
        if self._opt.battery_capacity_wh > 0.0:
            if self._actual_battery_w >= 0.0:
                delta_wh = self._actual_battery_w * 0.95 * dt_h - 15.0 * dt_h
            else:
                delta_wh = (self._actual_battery_w / 0.95) * dt_h - 15.0 * dt_h
            self.soc_battery_pct = max(
                0.0,
                min(100.0, self.soc_battery_pct + 100.0 * delta_wh / self._opt.battery_capacity_wh),
            )

        # 3. Wallbox & E-Auto (2.5 s Rampen-Verzögerung + 1380 W Min-Schwelle + Fahrverbrauch)
        ev_connected, ev_dep_min = self._ev_schedule(local_dt)
        if not ev_connected:
            # Realistischer Fahrverbrauch während Abwesenheit (~1.8 %/h, min 15 %)
            self.soc_ev_pct = max(15.0, self.soc_ev_pct - 1.8 * dt_h)
        target_wb = self._cmd_wallbox_w
        if (
            not ev_connected
            or self.soc_ev_pct >= 100.0
            or target_wb < self._opt.wallbox_min_power_w
        ):
            target_wb = 0.0
        alpha_wb = min(1.0, sim_dt_s / 2.5)
        self._actual_wallbox_w += alpha_wb * (target_wb - self._actual_wallbox_w)
        if self._actual_wallbox_w < 50.0:
            self._actual_wallbox_w = 0.0
        if ev_connected and self._actual_wallbox_w > 0.0:
            ev_delta_wh = self._actual_wallbox_w * 0.92 * dt_h
            self.soc_ev_pct = min(
                100.0, self.soc_ev_pct + 100.0 * ev_delta_wh / self._opt.ev_capacity_wh
            )

        # 4. Wärmepumpe & Pufferspeicher (SG-Ready + Hysterese + temperaturabhängiger COP)
        nom_hp = self._opt.heatpump_nominal_power_w
        setback_k = -3.0 if self.scenario == SimScenario.VACATION else 0.0
        if self._cmd_hp_mode == HeatpumpSGReadyMode.BLOCKED or self.t_buffer_c >= 60.0:
            self._hp_heating = False
            target_hp = 0.0
        elif self._cmd_hp_mode == HeatpumpSGReadyMode.FORCED:
            self._hp_heating = True
            target_hp = nom_hp
        elif self._cmd_hp_mode == HeatpumpSGReadyMode.RECOMMENDED:
            if self.t_buffer_c < (51.0 + setback_k):
                self._hp_heating = True
            elif self.t_buffer_c >= (55.0 + setback_k):
                self._hp_heating = False
            target_hp = nom_hp * 0.75 if self._hp_heating else 0.0
        else:
            if self.t_buffer_c < (44.8 + setback_k):
                self._hp_heating = True
            elif self.t_buffer_c >= (48.5 + setback_k):
                self._hp_heating = False
            target_hp = nom_hp * 0.50 if self._hp_heating else 0.0
        alpha_hp = min(1.0, sim_dt_s / 4.0)
        self._actual_hp_w += alpha_hp * (target_hp - self._actual_hp_w)
        cop = max(2.2, min(4.8, 2.8 + (t_out_c / 15.0) * 1.7))
        building_loss_w = max(200.0, (18.0 - t_out_c) * 140.0)
        net_heat_wh = (self._actual_hp_w * cop - building_loss_w) * dt_h
        self.t_buffer_c = max(20.0, min(75.0, self.t_buffer_c + net_heat_wh / 1500.0))

        # 5. Netzbilanz & § 9 EEG Wechselrichter-Abregelung
        total_load_w = (
            p_house_w + self._actual_wallbox_w + self._actual_hp_w + self._actual_battery_w
        )
        feedin_limit_w = self._opt.pv_peak_w * (self._opt.eeg_feedin_limit_pct / 100.0)
        p_pv_w = p_pv_raw_w
        if p_pv_w - total_load_w > feedin_limit_w:
            p_pv_w = max(0.0, total_load_w + feedin_limit_w)

        p_grid_w = total_load_w - p_pv_w + self._rng.gauss(0.0, 5.0)

        # 6. Kumulative Energiezähler (kWh)
        self.e_pv_kwh += (p_pv_w / 1000.0) * dt_h
        if p_grid_w >= 0.0:
            self.e_grid_import_kwh += (p_grid_w / 1000.0) * dt_h
        else:
            self.e_grid_export_kwh += (-p_grid_w / 1000.0) * dt_h
        self.e_wallbox_kwh += (self._actual_wallbox_w / 1000.0) * dt_h
        self.e_heatpump_kwh += (self._actual_hp_w / 1000.0) * dt_h
        if self._actual_battery_w >= 0.0:
            self.e_battery_charge_kwh += (self._actual_battery_w / 1000.0) * dt_h
        else:
            self.e_battery_discharge_kwh += (-self._actual_battery_w / 1000.0) * dt_h

        # Dynamischer Strompreis & CO2-Intensität (Fallback-Werte)
        hour_f = local_dt.hour + local_dt.minute / 60.0
        tariff_ct = (
            -8.0
            if self.scenario == SimScenario.NEGATIVE_PRICE
            else 28.0 + 7.0 * math.sin(2.0 * math.pi * (hour_f - 14.0) / 24.0)
        )
        co2_g = 380.0 - 120.0 * (p_pv_w / max(1.0, self._opt.pv_peak_w))

        self._step_idx += 1

        inputs = SystemInputs(
            p_grid_before_w=round(p_grid_w, 1),
            p_pv_w=round(p_pv_w, 1),
            p_house_base_w=round(p_house_w, 1),
            soc_battery_pct=round(self.soc_battery_pct, 2),
            soc_ev_pct=round(self.soc_ev_pct, 2),
            ev_connected=ev_connected,
            ev_departure_in_min=round(ev_dep_min, 1),
            t_buffer_c=round(self.t_buffer_c, 2),
            tariff_ct_kwh=round(tariff_ct, 2),
            co2_intensity_g_kwh=round(co2_g, 1),
            dso_14a_active=self.dso_14a_active,
            dso_14a_limit_w=self.dso_14a_limit_w,
            eeg_feedin_limit_pct=self._opt.eeg_feedin_limit_pct,
        )
        return PlantSnapshot(
            timestamp_utc=self._sim_time,
            inputs=inputs,
            p_pv_raw_w=round(p_pv_raw_w, 1),
            p_battery_w=round(self._actual_battery_w, 1),
            p_wallbox_w=round(self._actual_wallbox_w, 1),
            p_heatpump_w=round(self._actual_hp_w, 1),
            t_outdoor_c=round(t_out_c, 1),
            cloud_factor=round(cloud, 2),
            e_pv_kwh=round(self.e_pv_kwh, 4),
            e_grid_import_kwh=round(self.e_grid_import_kwh, 4),
            e_grid_export_kwh=round(self.e_grid_export_kwh, 4),
            e_wallbox_kwh=round(self.e_wallbox_kwh, 4),
            e_heatpump_kwh=round(self.e_heatpump_kwh, 4),
            e_battery_charge_kwh=round(self.e_battery_charge_kwh, 4),
            e_battery_discharge_kwh=round(self.e_battery_discharge_kwh, 4),
        )


def build_ha_discovery_payloads() -> list[tuple[str, dict[str, Any]]]:
    """Erzeugt alle HA-MQTT-Discovery-Payloads für Sensoren, Zähler und Schalter."""
    device = {
        "identifiers": [_SIM_DEVICE_ID],
        "name": "HEMS Anlagensimulator",
        "manufacturer": "NetzDiener",
        "model": "Virtual Closed-Loop Plant",
    }
    sensors: list[tuple[str, str, str, str, str, str]] = [
        ("pv_power", "Sim PV Leistung", "W", "power", "measurement", "mdi:solar-power"),
        (
            "house_power",
            "Sim Hauslast",
            "W",
            "power",
            "measurement",
            "mdi:home-lightning-bolt",
        ),
        (
            "grid_power",
            "Sim Netzleistung",
            "W",
            "power",
            "measurement",
            "mdi:transmission-tower",
        ),
        (
            "battery_power",
            "Sim Batterie Leistung",
            "W",
            "power",
            "measurement",
            "mdi:battery-charging",
        ),
        ("battery_soc", "Sim Batterie SoC", "%", "battery", "measurement", "mdi:battery"),
        ("wallbox_power", "Sim Wallbox Leistung", "W", "power", "measurement", "mdi:ev-station"),
        ("ev_soc", "Sim E-Auto SoC", "%", "battery", "measurement", "mdi:car-electric"),
        (
            "heatpump_power",
            "Sim Wärmepumpe Leistung",
            "W",
            "power",
            "measurement",
            "mdi:heat-pump",
        ),
        (
            "buffer_temp",
            "Sim Pufferspeicher",
            "°C",
            "temperature",
            "measurement",
            "mdi:thermometer",
        ),
        (
            "outdoor_temp",
            "Sim Außentemperatur",
            "°C",
            "temperature",
            "measurement",
            "mdi:weather-partly-cloudy",
        ),
        ("pv_energy", "Sim PV Energie", "kWh", "energy", "total_increasing", "mdi:solar-power"),
        (
            "grid_import_energy",
            "Sim Netzbezug Energie",
            "kWh",
            "energy",
            "total_increasing",
            "mdi:transmission-tower-import",
        ),
        (
            "grid_export_energy",
            "Sim Netzeinspeisung Energie",
            "kWh",
            "energy",
            "total_increasing",
            "mdi:transmission-tower-export",
        ),
        (
            "wallbox_energy",
            "Sim Wallbox Energie",
            "kWh",
            "energy",
            "total_increasing",
            "mdi:ev-station",
        ),
        (
            "heatpump_energy",
            "Sim Wärmepumpe Energie",
            "kWh",
            "energy",
            "total_increasing",
            "mdi:heat-pump",
        ),
        (
            "battery_charge_energy",
            "Sim Batterie Ladung",
            "kWh",
            "energy",
            "total_increasing",
            "mdi:battery-plus",
        ),
        (
            "battery_discharge_energy",
            "Sim Batterie Entladung",
            "kWh",
            "energy",
            "total_increasing",
            "mdi:battery-minus",
        ),
    ]
    payloads: list[tuple[str, dict[str, Any]]] = []
    for key, name, unit, dev_cls, state_cls, icon in sensors:
        topic = f"{_DISCOVERY_PREFIX}/sensor/{_SIM_DEVICE_ID}/{key}/config"
        payloads.append(
            (
                topic,
                {
                    "name": name,
                    "unique_id": f"{_SIM_DEVICE_ID}_{key}",
                    "state_topic": f"{_SIM_PREFIX}/sensor/{key}",
                    "unit_of_measurement": unit,
                    "device_class": dev_cls,
                    "state_class": state_cls,
                    "icon": icon,
                    "device": device,
                },
            )
        )

    switches = [
        ("sim_14a_dimming", "Sim § 14a Dimmung (4200 W)", "mdi:flash-alert"),
        ("sim_ev_connected", "Sim E-Auto angesteckt", "mdi:ev-plug-type2"),
    ]
    for key, name, icon in switches:
        payloads.append(
            (
                f"{_DISCOVERY_PREFIX}/switch/{_SIM_DEVICE_ID}/{key}/config",
                {
                    "name": name,
                    "unique_id": f"{_SIM_DEVICE_ID}_{key}",
                    "state_topic": f"{_SIM_PREFIX}/switch/{key}/state",
                    "command_topic": f"{_SIM_PREFIX}/switch/{key}/set",
                    "payload_on": "ON",
                    "payload_off": "OFF",
                    "icon": icon,
                    "device": device,
                },
            )
        )

    selects = [
        (
            "sim_weather_preset",
            "Sim Wetter-Szenario",
            [p.value for p in WeatherPreset],
            "mdi:weather-cloudy",
        ),
        (
            "sim_scenario",
            "Sim Alltags-/Anomalie-Szenario",
            [s.value for s in SimScenario],
            "mdi:calendar-alert",
        ),
        ("sim_time_speed", "Sim Zeitraffer", ["1x", "10x", "60x"], "mdi:fast-forward"),
    ]
    for key, name, opts, icon in selects:
        payloads.append(
            (
                f"{_DISCOVERY_PREFIX}/select/{_SIM_DEVICE_ID}/{key}/config",
                {
                    "name": name,
                    "unique_id": f"{_SIM_DEVICE_ID}_{key}",
                    "state_topic": f"{_SIM_PREFIX}/select/{key}/state",
                    "command_topic": f"{_SIM_PREFIX}/select/{key}/set",
                    "options": opts,
                    "icon": icon,
                    "device": device,
                },
            )
        )
    return payloads


class MqttPlantSimulator:
    """Async Closed-Loop-Runner: verbindet ``RealisticPlantModel`` mit Mosquitto & HA."""

    def __init__(self, options: SimulatorOptions) -> None:
        self._opt = options
        self.model = RealisticPlantModel(options)

    def handle_incoming(self, topic: str, payload: bytes) -> str | None:
        """Verarbeitet HEMS-Aktor-Befehle und HA-Simulatorschalter."""
        text = payload.decode("utf-8", errors="ignore").strip()
        shadow_topics = actuator_topics(self._opt.topic_prefix, True)
        live_topics = actuator_topics(self._opt.topic_prefix, False)

        if topic in (shadow_topics["wallbox"], live_topics["wallbox"]):
            with suppress(ValueError):
                self.model.set_commands(wallbox_w=float(text))
        elif topic in (shadow_topics["battery"], live_topics["battery"]):
            with suppress(ValueError):
                self.model.set_commands(battery_w=float(text))
        elif topic in (shadow_topics["heatpump"], live_topics["heatpump"]):
            with suppress(ValueError):
                self.model.set_commands(heatpump_mode=HeatpumpSGReadyMode(text.lower()))
        elif topic == f"{_SIM_PREFIX}/switch/sim_14a_dimming/set":
            active = text.upper() == "ON"
            self.model.dso_14a_active = active
            return "dso_14a"
        elif topic == f"{_SIM_PREFIX}/switch/sim_ev_connected/set":
            self.model.ev_connected_override = text.upper() == "ON"
            return "ev_override"
        elif topic == f"{_SIM_PREFIX}/select/sim_weather_preset/set":
            with suppress(ValueError):
                self.model.weather = WeatherPreset(text)
            return "weather"
        elif topic == f"{_SIM_PREFIX}/select/sim_scenario/set":
            with suppress(ValueError):
                self.model.scenario = SimScenario(text)
            return "scenario"
        elif topic == f"{_SIM_PREFIX}/select/sim_time_speed/set":
            speed_map = {"1x": 1.0, "10x": 10.0, "60x": 60.0}
            if text in speed_map:
                self.model.time_speed = speed_map[text]
            return "time_speed"
        return None

    async def run(self) -> None:
        logger.info(
            "Starting MQTT plant simulator (host=%s:%d, prefix=%s, weather=%s, speed=%.0fx)",
            self._opt.mqtt_host,
            self._opt.mqtt_port,
            self._opt.topic_prefix,
            self.model.weather.value,
            self.model.time_speed,
        )
        async with aiomqtt.Client(
            hostname=self._opt.mqtt_host,
            port=self._opt.mqtt_port,
            username=self._opt.mqtt_username or None,
            password=self._opt.mqtt_password or None,
        ) as client:
            for disc_topic, disc_payload in build_ha_discovery_payloads():
                await client.publish(disc_topic, json.dumps(disc_payload), retain=True)

            await self._publish_control_states(client)

            for sub_topic in (
                f"{self._opt.topic_prefix}/shadow/cmd/#",
                f"{self._opt.topic_prefix}/cmd/#",
                f"{_SIM_PREFIX}/switch/+/set",
                f"{_SIM_PREFIX}/select/+/set",
            ):
                await client.subscribe(sub_topic)

            await asyncio.gather(
                self._rx_loop(client),
                self._tx_loop(client),
            )

    async def _publish_control_states(self, client: aiomqtt.Client) -> None:
        await client.publish(
            f"{_SIM_PREFIX}/switch/sim_14a_dimming/state",
            "ON" if self.model.dso_14a_active else "OFF",
            retain=True,
        )
        ev_connected, _ = self.model._ev_schedule(self.model._sim_time.astimezone(self.model._tz))
        await client.publish(
            f"{_SIM_PREFIX}/switch/sim_ev_connected/state",
            "ON" if ev_connected else "OFF",
            retain=True,
        )
        await client.publish(
            f"{_SIM_PREFIX}/select/sim_weather_preset/state",
            self.model.weather.value,
            retain=True,
        )
        await client.publish(
            f"{_SIM_PREFIX}/select/sim_scenario/state",
            self.model.scenario.value,
            retain=True,
        )
        speed_label = f"{int(self.model.time_speed)}x"
        await client.publish(
            f"{_SIM_PREFIX}/select/sim_time_speed/state",
            speed_label if speed_label in ("1x", "10x", "60x") else "1x",
            retain=True,
        )

    async def _rx_loop(self, client: aiomqtt.Client) -> None:
        async for message in client.messages:
            payload = message.payload if isinstance(message.payload, bytes) else b""
            changed = self.handle_incoming(str(message.topic), payload)
            if changed == "dso_14a":
                await client.publish(
                    f"{self._opt.topic_prefix}/dso/14a_signal",
                    json.dumps(
                        {
                            "active": self.model.dso_14a_active,
                            "limit_w": self.model.dso_14a_limit_w,
                        }
                    ),
                )
            if changed is not None:
                await self._publish_control_states(client)

    async def _tx_loop(self, client: aiomqtt.Client) -> None:
        while True:
            snap = self.model.step(self._opt.tick_interval_s)
            await client.publish(
                f"{self._opt.topic_prefix}/sensors/state",
                snap.inputs.model_dump_json(),
            )
            sensor_values: dict[str, Any] = {
                "pv_power": snap.inputs.p_pv_w,
                "house_power": snap.inputs.p_house_base_w,
                "grid_power": snap.inputs.p_grid_before_w,
                "battery_power": snap.p_battery_w,
                "battery_soc": snap.inputs.soc_battery_pct,
                "wallbox_power": snap.p_wallbox_w,
                "ev_soc": snap.inputs.soc_ev_pct,
                "heatpump_power": snap.p_heatpump_w,
                "buffer_temp": snap.inputs.t_buffer_c,
                "outdoor_temp": snap.t_outdoor_c,
                "pv_energy": snap.e_pv_kwh,
                "grid_import_energy": snap.e_grid_import_kwh,
                "grid_export_energy": snap.e_grid_export_kwh,
                "wallbox_energy": snap.e_wallbox_kwh,
                "heatpump_energy": snap.e_heatpump_kwh,
                "battery_charge_energy": snap.e_battery_charge_kwh,
                "battery_discharge_energy": snap.e_battery_discharge_kwh,
            }
            for key, value in sensor_values.items():
                await client.publish(f"{_SIM_PREFIX}/sensor/{key}", str(value))
            await asyncio.sleep(self._opt.tick_interval_s)


async def run_from_app_config(config: AppConfig) -> None:
    """Startet den Simulator innerhalb des Add-ons (Variante B, ``simulation_mode=True``)."""
    creds = await resolve_mqtt_credentials(config)
    options = SimulatorOptions(
        mqtt_host=creds.host,
        mqtt_port=creds.port,
        mqtt_username=creds.username,
        mqtt_password=creds.password,
        topic_prefix=config.mqtt_topic_prefix,
        dry_run=config.dry_run,
        timezone=config.timezone,
        pv_peak_w=config.pv_peak_w,
        eeg_feedin_limit_pct=config.eeg_feedin_limit_pct,
        battery_capacity_wh=config.battery_capacity_wh,
        battery_max_charge_w=config.battery_max_charge_w,
        battery_max_discharge_w=config.battery_max_discharge_w,
        wallbox_max_power_w=config.wallbox_max_power_w,
        wallbox_min_power_w=config.wallbox_min_power_w,
        ev_capacity_wh=config.ev_capacity_wh,
        heatpump_nominal_power_w=config.heatpump_nominal_power_w,
    )
    await MqttPlantSimulator(options).run()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="HEMS Closed-Loop MQTT Plant Simulator")
    parser.add_argument("--host", default="127.0.0.1", help="Mosquitto Host/IP")
    parser.add_argument("--port", type=int, default=1883, help="Mosquitto Port")
    parser.add_argument("--username", default="", help="MQTT Benutzername")
    parser.add_argument("--password", default="", help="MQTT Passwort")
    parser.add_argument("--prefix", default="hems", help="HEMS Topic-Präfix")
    parser.add_argument(
        "--weather",
        choices=[w.value for w in WeatherPreset],
        default=WeatherPreset.PARTLY_CLOUDY.value,
    )
    parser.add_argument("--speed", type=float, default=1.0, help="Zeitraffer (z. B. 10 oder 60)")
    parser.add_argument("--csv", type=Path, default=None, help="Optionales OPSD/CSV-Profil")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    app_cfg = load_config()
    opts = SimulatorOptions(
        mqtt_host=args.host,
        mqtt_port=args.port,
        mqtt_username=args.username,
        mqtt_password=args.password,
        topic_prefix=args.prefix,
        timezone=app_cfg.timezone,
        weather=WeatherPreset(args.weather),
        time_speed=args.speed,
        csv_path=args.csv,
    )
    try:
        asyncio.run(MqttPlantSimulator(opts).run())
    except KeyboardInterrupt:
        logger.info("MQTT plant simulator stopped")


if __name__ == "__main__":
    main()
