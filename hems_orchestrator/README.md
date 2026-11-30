# HEMS Grid-Supportive Orchestrator

Home Assistant Add-on (Python 3.12, asyncio) zur netzdienlichen Steuerung eines Home Energy
Management Systems: zustandslose EMHASS-Kopplung, deterministische § 14a EnWG / § 9 EEG
Prioritätskaskade und revisionssicheres Dual-Logging (JSONL + SQLite).

## Sicherheits-Default

`dry_run: true` (Shadow-Mode): Es werden ausschließlich Shadow-Topics (`hems/shadow/cmd/...`)
bedient, niemals reale Aktor-Topics.

## Betriebsmodi

- `A_BASELINE`: klassischer Eigenverbrauch ohne Optimierung.
- `B_MARKET_ORIENTED`: Kostenminimierung via EMHASS.
- `C_GRID_SUPPORTIVE`: Netzdienliche Optimierung mit harten Netzrestriktionen.

## Bottom-Up-ML-Prognose (`forecast_ml`)

Erzeugt lokale Quantil-Prognosen (p10/p50/p90) pro Entität und aggregiert sie
bottom-up zu einer Residual-Last-Prognose. Läuft vollständig im Add-on-Container
(CPU, kein GPU/Cloud), Modelle werden unter `/data/models` persistiert.

### Konfigurationsbeispiel (Copy & Paste)

In den Add-on-Optionen ergänzen (abwärtskompatibel – ohne diesen Block läuft
das Add-on wie bisher, `forecast_ml` ist standardmäßig deaktiviert):

```yaml
forecast_ml:
  enabled: true
  resolution_minutes: 60          # 15 oder 60
  horizon_hours: 48               # Prognosehorizont in Stunden
  cold_start_days: 14             # unterhalb: Fallback-Profil statt ML
  lookback_days: 90               # Trainingshistorie
  train_hour_local: 3             # tägliches Training (Ortszeit)
  forecast_interval_s: 3600       # Prognosezyklus (Sekunden)
  models_dir: "/data/models"      # persistent
  weather_entity_id: "weather.home"  # optional, für get_forecasts
  publish_format: "compact"       # kompakte MQTT-Attribute (oder "full")
  entities:
    - entity_id: sensor.pv_power
      device_class: pv_generation
      friendly_name: "PV Erzeugung"
    - entity_id: sensor.house_power
      device_class: baseload
      friendly_name: "Grundlast"
    - entity_id: sensor.heatpump_power
      device_class: heat_pump
    - entity_id: sensor.wallbox_power
      device_class: ev_charger
    - entity_id: sensor.battery_power
      device_class: battery
    - entity_id: sensor.washer_power
      device_class: appliance_flexible
```

> **Hinweis:** `weather_entity_id` ist optional. Ohne Wetter-Kovariate nutzt das
> Modell nur Zeit-Features und horizontsichere Lags (kein Data Leakage).

### Geräteklassen (`device_class`)

| Klasse | Bedeutung | Gruppe |
|---|---|---|
| `pv_generation` | PV-Erzeugung | Erzeugung |
| `baseload` | Grundlast / Haushaltsstrom | Verbrauch |
| `heat_pump` | Wärmepumpe / Heizung | Verbrauch + **flexibel** |
| `ev_charger` | Wallbox / E-Auto | Verbrauch + **flexibel** |
| `battery` | Heimspeicher | Verbrauch **oder** Erzeugung (s. u.) |
| `appliance_flexible` | steuerbarer Großverbraucher | Verbrauch + **flexibel** |

### Vorzeichen-Konvention (verbindlich)

- **`net_grid` (Residual-Last):** `> 0` = Netzbezug, `< 0` = Einspeisung.
  Konservative Quantile: `p50 = Verbrauch_p50 - Erzeugung_p50`,
  `p90 = Verbrauch_p90 - Erzeugung_p10` (viel Verbrauch, wenig PV),
  `p10 = Verbrauch_p10 - Erzeugung_p90` (wenig Verbrauch, viel PV).
  Damit gilt immer `p10 <= p50 <= p90` – auch bei Einspeisung.
- **`battery`:** `> 0` = **Laden** (zählt als Verbrauch), `< 0` = **Entladen**
  (zählt als Erzeugung). Die Entlade-Quantile werden invertiert
  (`gen_p10 = -battery_p90`, `gen_p90 = -battery_p10`).

### Erzeugte MQTT-Sensoren & Attribute

Alle Sensoren liegen unter dem gemeinsamen HA-Device **„HEMS Bottom-Up Forecast"**
(`hems_forecast_ml`). Discovery-Configs, States und Attribute werden mit
`retain=True` publiziert – die Sensoren sind nach einem HA-Neustart sofort wieder
verfügbar. `unique_id`s sind deterministisch (keine Duplikate bei Neustart).

Pro Entität und je Aggregation (`total_consumption_forecast`,
`total_generation_forecast`, `net_grid_forecast`, `flexible_load_forecast`)
wird ein Sensor publiziert:

- **State:** nächster p50-Prognosewert (W).
- **Attribute:** Forecast-Liste, `model_type`, `last_trained`, `device_class`,
  `history_days`. Zusätzlich ein **MAE-Diagnosesensor** pro Entität
  (`hems_fcst_mae_<entität>` mit Attribut `rmse`).

Bei `publish_format: compact` (Standard) werden kurze Keys und gerundete Werte
verwendet, um den HA-Recorder klein zu halten:

| compact-Key | Bedeutung |
|---|---|
| `f` | Forecast-Liste (`t` = Timestamp, `p10`, `p50`, `p90` je Slot) |
| `m` | `model_type` (`ml` / `cold_start` / `aggregate`) |
| `lt` | `last_trained` (ISO-8601 UTC) |
| `d` | `device_class` (nur Entitätssensoren) |
| `h` | `history_days` (nur Entitätssensoren) |

Mit `publish_format: full` werden die langen Keys (`forecast`, `model_type`,
`last_trained`, …) und ungerundete Werte verwendet.

### Cold-Start-Verhalten

Liegen für eine Entität **weniger als `cold_start_days` (Standard 14) Tage**
verwertbare Historie vor, wird automatisch ein robustes Wochenprofil
(Wochentag/Wochenende × Stunde) als Fallback verwendet. Der Sensor meldet dann
`model_type = "cold_start"` und `mae = 0`. Das Rückgabe-Schema ist **identisch**
zum trainierten Modell (p10/p50/p90), d. h. nachgelagerte Automationen müssen
nicht zwischen ML und Fallback unterscheiden. Sobald genug Historie vorliegt,
wechselt das tägliche Training automatisch auf das Quantil-Modell.

## Persistenz

- Audit-DB (2-Jahres-Nachweis § 14a EnWG): `/data/db/hems_audit.db`
- Decision-Trace (rotierend): `/data/logs/decision_trace.jsonl`
- Trainierte ML-Modelle + Metadaten: `/data/models/<entity>.joblib`

## Entwicklung

```bash
pip install -e ".[dev]"
ruff check src tests
pytest -v
```

Verbindliche Spezifikationen: `docs/00_MASTER_EXECUTION_PLAN.md` bis `docs/04_QUASI_HIL_AND_VERIFICATION.md`.
