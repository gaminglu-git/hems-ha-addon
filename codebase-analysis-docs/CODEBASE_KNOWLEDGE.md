# HEMS Grid-Supportive Orchestrator — Codebase Knowledge Base

> **Audience:** an LLM or engineer who must implement features, fix bugs, or refactor this
> repository **without reading all of it first**.
> **Scope:** everything in `hems_orchestrator/` (runtime code + tests), `docs/` (binding specs),
> plus repo-level packaging (`repository.yaml`, `AGENTS.md`).
> **Verified state at authoring time:** `ruff check src tests` → clean; `pytest -q` → **209 passed**
> (after the §14.1 benchmark fix); git HEAD `d698ea4` ("Phase 8: Externer MarketDataClient …").
>
> Every claim below is tied to a file. Paths are **relative to the repository root**, e.g.
> `hems_orchestrator/src/hems/control/cascade.py`. Symbols are cited as `path::symbol`.

---

## 0. STATE BLOCK (resume point)

```
INDEX_VERSION      : 2 (2026-11-30, after §14.1 benchmark fix)
SCOPE_READ         : 100 % of src/hems (18 modules), all 19 test files (skimmed + targeted reads),
                     docs/00, docs/03, docs/09 headers, config.yaml, pyproject.toml, Dockerfile,
                     run.sh, build.yaml, repository.yaml, web/static/index.html (structure)
GATE_RESULT        : ruff clean, 209 tests passed
OPEN_QUESTIONS     : (1) whether `mqtt_command_topic` should be honoured by the dispatcher (§14.2),
                     (2) whether `dso_14a_limit_w` default 0.0 in config.yaml is intended (§14.4)
KNOWN_RISKS        : double actuator topic families (§14.3); sticky DSO overlay (§14.5);
                     suppressed Prio-1 correctness in two places (§14.7, §14.8)
GLOSSARY_DELTA     : SteuVE, EMS-Saldierungsprivileg, SG-Ready, EEG 60 %, Prio 1..4, Quasi-HIL
```

---

## 1. High-Level Overview

### 1.1 What the application is

`hems_orchestrator` is a **Home Assistant add-on** (HA ≥ 2026.2 "App") written in Python 3.12 with
asyncio. It is a **Home Energy Management System (HEMS) orchestrator** for a single-family home with
PV, a battery, a wallbox (EV charger) and a heat pump. It:

1. **ingests live measurements** over MQTT,
2. **asks EMHASS for an optimal 6-hour schedule** (stateless HTTP call, no shared state),
3. **runs a deterministic 4-stage priority cascade at 1 Hz** that legally clamps the EMHASS proposal,
4. **publishes actuator setpoints** (shadow or real, depending on `dry_run`),
5. **writes a tamper-evident audit trail** (append-only JSONL + SQLite WAL) that satisfies the
   § 14a EnWG two-year proof obligation,
6. **proves the effect** of § 14a interventions with a delayed verification job,
7. **ships an ingress web UI** for live control, device management and forecasts,
8. **produces bottom-up consumption forecasts** — both a rule/pattern based 96-slot forecast and an
   optional per-entity quantile ML forecast.

Primary sources of truth:
`docs/00_MASTER_EXECUTION_PLAN.md` (architecture + hard rules),
`docs/01…09_*.md` (phase specs), `AGENTS.md` (agent operating manual).

### 1.2 Target users and business purpose

| User | Need | Where it is served |
|---|---|---|
| Homeowner with PV + EV + heat pump under a § 14a controllable-consumption tariff | Keep grid draw inside the DSO dimming envelope while still cheap/green | `control/cascade.py`, `io/emhass_client.py` |
| DSO / regulator (§ 14a EnWG, BK6-22-300) | Auditable, timestamped proof that the dimming signal was honoured | `logging/sqlite_store.py`, `logging/verification.py` |
| Researcher (thesis evaluation) | Reproducible A/B/C comparison on reference load profiles | `hil/replay_driver.py`, `hil/benchmark.py`, `hil/kpi_calculator.py` |
| Installer | Turn devices on/off, watch state, sync WashData appliances | `web/app.py`, `web/static/index.html` |

### 1.3 Feature inventory with business purpose

| # | Feature | Business purpose | Core files |
|---|---|---|---|
| F1 | Add-on packaging & strict config validation | Fail fast on misconfiguration before touching hardware | `hems_orchestrator/config.yaml`, `src/hems/config.py` |
| F2 | Canonical data models (units/sign conventions) | One *only* interpretation of "W", "grid", "battery" — prevents sign bugs that would invert battery behaviour | `src/hems/models.py` |
| F3 | MQTT ingestion (state, mode, dry-run, § 14a signal) | Runtime control + live data without HA templates | `src/hems/io/mqtt_client.py` |
| F4 | Stateless EMHASS client + `runtimeparams` hashing | Optimisation without configuration drift; hash makes each solve auditable/replayable | `src/hems/io/emhass_client.py` |
| F5 | Operating modes A/B/C | A = self-consumption baseline, B = cost/§ 41a market, C = grid-supportive | `src/hems/control/modes.py`, `cascade.py`, `scheduler.py` |
| F6 | 4-stage priority cascade (P1 § 14a/§ 9/fuse > P2 comfort > P3 EMHASS > P4 fallback) | Lawful, deterministic safety envelope over the optimiser | `src/hems/control/cascade.py` |
| F7 | Dual audit logging (JSONL rolling + SQLite WAL) | Legal 2-year proof + fast local inspection | `src/hems/logging/{jsonl_logger,sqlite_store}.py` |
| F8 | Delayed § 14a effect verification | Proves the command actually reduced grid draw | `src/hems/logging/verification.py` |
| F9 | Log deduplication + heartbeat | Avoids 1 Hz log spam (SD-card / HA-backup protection) | `src/hems/control/scheduler.py::should_log_decision` |
| F10 | HA Core API client | Reads states/history, calls services (actuation + forecasting) | `src/hems/io/ha_core_client.py` |
| F11 | Device registry + dispatcher | Universal consumer abstraction; `is_controllable=False` never switches | `src/hems/control/device_registry.py` |
| F12 | WashData auto-discovery | Zero-config appliance onboarding | `device_registry.py::sync_washdata_devices`, `forecast/washdata_adapter.py` |
| F13 | Pattern learning (circular 1-D clustering) | Learns "the dishwasher usually runs at 19:10" | `src/hems/forecast/pattern_learner.py` |
| F14 | 96-slot per-consumer forecast + EMHASS feedback | Feeds `load_power_forecast` instead of a flat constant | `src/hems/forecast/appliance_forecaster.py` |
| F15 | Web UI + REST API (ingress) | Day-to-day operation and diagnostics | `src/hems/web/app.py`, `web/static/index.html` |
| F16 | External market/CO₂ forecast (Energy-Charts, aWATTar, HA sensor) | Time-varying price + CO₂ vector for EMHASS | `src/hems/io/market_client.py` |
| F17 | Bottom-up ML forecast (optional, `forecast_ml`) | Per-entity p10/p50/p90 forecasts; residual-load series via MQTT discovery | `src/hems/forecast_ml/*` |
| F18 | Quasi-HIL replay + fault injection | Deterministic regression harness for the control core | `src/hems/hil/replay_driver.py` |
| F19 | KPI calculator + thesis benchmark | Scientific evaluation (cost, peak, CO₂, § 14a compliance, latency) | `src/hems/hil/{kpi_calculator,benchmark}.py` |

### 1.4 How the features combine (value chain)

```
MQTT state ─┐
HA /states ─┼─► LiveState.inputs ─┐
Market cache┘                     ├─► evaluate_cascade ─► ControlOutputs ─┬─► MQTT cmd/shadow
ForecastManager ─► load vector ───┤                                     ├─► DeviceCommandDispatcher
EMHASS proposal ──────────────────┘                                     └─► JSONL + SQLite ─► VerificationTracker ─► SQLite UPDATE
                                                                                                    └─► KPI/benchmark
```
* The **cascade never reads I/O**; the scheduler supplies everything (see §4.1). This is what makes
  the Quasi-HIL replay able to run the *real* control core (`hil/replay_driver.py`).
* The **forecast layer is advisory only**: the aggregated forecast is passed to EMHASS and the UI, it
  never writes actuator setpoints.
* The **registry layer is additive**: it sheds *extra* deferrable loads after the cascade
  (`device_registry.py::apply_registry_load_shedding`) and never changes `ControlOutputs`.

---

## 2. Tech Stack, Dependencies, Repository Layout

### 2.1 Stack

| Layer | Choice | Evidence |
|---|---|---|
| Language | Python ≥ 3.12, `from __future__ import annotations` everywhere | `hems_orchestrator/pyproject.toml::requires-python` |
| Validation | Pydantic v2, `ConfigDict(extra="forbid")` (+ `frozen=True` for domain models) | `src/hems/models.py`, `config.py` |
| Async I/O | `aiomqtt`, `httpx.AsyncClient`, `aiosqlite`, `websockets` | `pyproject.toml::dependencies` |
| Web | FastAPI + uvicorn (only in `main.py`; app factory is dependency-injected) | `src/hems/web/app.py` |
| ML | scikit-learn `HistGradientBoostingRegressor(loss="quantile")`, `joblib` | `src/hems/forecast_ml/modeling.py` |
| Tests | pytest + pytest-asyncio (`asyncio_mode=auto`), `respx` for HTTP | `pyproject.toml::tool.pytest.ini_options` |
| Lint | ruff, line length 100, rules `E,F,I,B,UP` (UP042 ignored on purpose) | `pyproject.toml::tool.ruff` |
| Container | HA base image (Alpine/musl); ML libs come from `apk` because wheels are unavailable | `hems_orchestrator/Dockerfile` |

**Dockerfile build trap (do not "simplify"):** ML stack comes from `apk`
(`py3-numpy`, `py3-scipy`, `py3-joblib`, `py3-scikit-learn`), then
`python3 -m venv --system-site-packages /opt/venv` so the venv sees those apk packages, then install
pure-Python deps explicitly, then `pip install --no-deps .`. Installing the project normally would
re-resolve scikit-learn/scipy from PyPI and try to compile them on musl/aarch64.
`ENTRYPOINT []` because `init: false` in `config.yaml`; `run.sh` exports `OMP_NUM_THREADS`
(deterministic thread/CPU cap, silences the joblib/loky core-count warning on Alpine).

**Dependency parity check (verified 2026-11-30):** every runtime dependency in
`pyproject.toml::dependencies` appears in the explicit `pip install` line of `Dockerfile`
(`pydantic`, `pydantic-settings`, `httpx`, **`websockets>=12.0,<15.0`** — required by
`forecast_ml/data_loader.py::HaWebSocketClient` — `aiomqtt`, `aiosqlite`, `fastapi`,
`uvicorn[standard]`), so `--no-deps` cannot silently drop a module at build time. When you add a
runtime dependency you must update **both** files; the ML stack (numpy/scipy/scikit-learn/joblib)
stays apk-only.

### 2.2 Repository layout (all first-party code)

```
repository.yaml                              # HA add-on store metadata
AGENTS.md                                    # binding agent rules (German)
docs/00_MASTER_EXECUTION_PLAN.md             # architecture + hard constraints
docs/01…09_*.md                              # phase specs (binding per phase)
docs/PATCH_SPECIFICATION.md                  # A1/A2/B1/B2/C1/C2 fixes
docs/PATCH_SPEC_PHASE_5_7.md                 # Phase 5–7 coupling rules
hems_orchestrator/
├── config.yaml                              # add-on manifest + options schema (single source for defaults)
├── build.yaml  Dockerfile  run.sh  README.md
├── pyproject.toml
├── src/hems/
│   ├── main.py                              # asyncio orchestrator + uvicorn lifecycle
│   ├── config.py                            # AppConfig (pydantic), load_config()
│   ├── models.py                            # SystemInputs, DecisionTraceRecord, …
│   ├── control/{modes,cascade,scheduler,device_registry}.py
│   ├── io/{mqtt_client,emhass_client,ha_core_client,market_client}.py
│   ├── logging/{jsonl_logger,sqlite_store,verification}.py
│   ├── forecast/{pattern_learner,washdata_adapter,appliance_forecaster}.py
│   ├── forecast_ml/{config,data_loader,preprocessing,features,modeling,aggregator,publisher,manager}.py
│   ├── hil/{replay_driver,kpi_calculator,benchmark}.py
│   └── web/{app.py, static/index.html}
└── tests/                                   # 19 files, 202 test functions, 208 collected tests
```

### 2.3 Layering rules (implicit but enforced by imports)

```
config.py  ◄── everything
models.py  ◄── control, io, logging, web, hil          (imports config only)
logging/   ◄── control, hil, io(market uses Clock only)
io/        ◄── control, forecast, web
control/   ◄── web, hil                                (cascade imports io.emhass_client for the type only)
forecast/  ◄── control(device_registry), web
forecast_ml/config.py is deliberately standalone (no import of hems.config) to avoid a cycle.
```
`forecast_ml/__init__.py` exports only `config` symbols, so importing the package cannot pull
scikit-learn into a module that `hems.config` imports.

---

## 3. System Architecture

### 3.1 Runtime topology

See `codebase-analysis-docs/assets/architecture.mmd` (Mermaid source).

```mermaid
flowchart LR
  subgraph HA["Home Assistant OS"]
    MQTT[(Mosquitto)]
    CORE[HA Core API]
    EMHASS[EMHASS Add-on]
  end
  subgraph ADDON["hems_orchestrator (one container)"]
    ING[run_ingestion] --> LIVE[LiveState] --> SCH[ControlScheduler]
    SCH --> CAS[evaluate_cascade] --> SCH
    SCH --> AUD[(JSONL + SQLite WAL)]
    SCH --> REG[DeviceCommandDispatcher]
    FCM[ForecastManager] --> SCH
    FML[ForecastMLManager] --> MQTT
    WEB[FastAPI :8099]
  end
  MQTT --> ING
  SCH -->|runtimeparams| EMHASS
  SCH -->|cmd or shadow/cmd| MQTT
  CORE --> FCM
  WEB --> SCH
```

### 3.2 Process & task inventory (`src/hems/main.py::async_main`)

1. `load_config()` → `AppConfig` (mutated later at runtime for mode/dry_run).
2. `LiveState(config)`, `JsonlLogger.from_config`, `SqliteAuditStore.from_config` + `initialize()`.
3. `VerificationTracker`, `EmhassClient`, `HaCoreClient`, `DeviceRegistry` + `initialize()`.
4. `registry.sync_washdata_devices(await ha_client.get_states())` → auto-import appliances.
5. `ForecastManager(...)`, `registry.set_change_callback(forecast_manager.refresh)`, initial
   `await forecast_manager.refresh()`.
6. `MarketDataClient(config, ha_client=ha_client)`, `ControlScheduler(...)`.
7. `create_app(...)` → FastAPI, `ForecastMLManager(config)`, `uvicorn.Server(...)` on
   `0.0.0.0:config.ingress_port` (8099).
8. `resolve_mqtt_credentials(config)` (Supervisor lookup when creds empty and `SUPERVISOR_TOKEN` set).
9. Inside `async with aiomqtt.Client(...)`: attach MQTT, start `forecast_ml.startup()`/`run()`, start
   the web task, then `asyncio.gather` of **five** long-running coroutines:
   - `run_ingestion(...)` – MQTT subscribe loop,
   - `scheduler.run()` – MPC loop + 1 Hz loop (+ market loop),
   - `forecast_manager.run_background()` – refresh every 60 s,
   - `forecast_manager.run_retrain_loop()` – pattern retraining every `pattern_retrain_interval_s`,
   - `web_task` – uvicorn.
10. Shutdown path: `web_server.should_exit = True`, wait 5 s, cancel; `forecast_ml.shutdown()`;
    finally `sqlite_store.close()`.

**Consequence for changes:** adding a background loop means adding a coroutine to this `gather`, and
it must never raise (all loops catch `Exception`, log, and continue).

### 3.3 Data flow (end to end)

1. **Inbound measurement**: `{prefix}/sensors/state` carries a full `SystemInputs` JSON
   (`io/mqtt_client.py::handle_message` → `LiveState.set_inputs`). The DSO overlay
   (`hems/dso/14a_signal`) is merged on top of any incoming snapshot.
2. **Forecast enrichment** (MPC cadence only): `ForecastManager.refresh()` builds a 96-slot report;
   `MarketDataClient.get_forecast()` supplies cached price/CO₂ vectors;
   `LiveState.apply_market_forecast` overwrites `tariff_ct_kwh` / `co2_intensity_g_kwh` with slot 0.
3. **Optimisation**: `EmhassClient.optimize(...)` posts `runtimeparams` and parses `P_batt`,
   `P_deferrable0`, `P_deferrable1` (index 0 only) plus 24-slot schedules.
4. **Regulation**: `evaluate_cascade` returns `(ControlOutputs, DecisionDerivation, TriggerReason)`.
5. **Persistence**: deduplicated `DecisionTraceRecord` → JSONL append + SQLite INSERT.
6. **Actuation**: `ActuatorPublisher` (3 fixed topics) + `DeviceCommandDispatcher` (registry devices).
7. **Proof**: `VerificationTracker` sleeps `verification_delay_s`, then writes a
   `VerificationTraceRecord` (JSONL) and UPDATEs the decisions row.
8. **Presentation**: `GET /api/dashboard`, `/api/forecasts`, `/api/patterns`, `/api/devices`, plus
   `{prefix}/status/last_decision`.

### 3.4 Mode semantics (the three operating modes)

| Mode | Base setpoints (step 0) | EMHASS params extra | Intended business outcome |
|---|---|---|---|
| `A_BASELINE` | `compute_baseline_setpoints` (self-consumption), `winning_priority=3`, `emhass_status="disabled"` | not called | Reference case for the thesis |
| `B_MARKET_ORIENTED` | EMHASS if fresh else P4 fallback | `maximum_power_from_grid = house_fuse_limit_w` | § 41a EnWG cost optimisation |
| `C_GRID_SUPPORTIVE` | EMHASS if fresh else P4 fallback | `maximum_power_from_grid = dso_limit` (if active) else `min(fuse, 8000)`; `maximum_power_to_grid = pv_peak * eeg_pct/100`; CO₂ added to `load_cost_forecast` | Grid-supportive default |

`OperatingMode` lives in `src/hems/config.py` (str Enum). Runtime switching goes through
`ControlScheduler.set_operating_mode` / `set_dry_run`, which mutate the **same** `AppConfig` object the
`EmhassClient` holds a reference to — that is how mode changes reach `build_runtimeparams`
(`config.py` is intentionally **not** frozen; the domain models in `models.py` **are**).

### 3.5 Cross-cutting concerns

| Concern | Mechanism | File |
|---|---|---|
| No event-loop blocking | `asyncio.to_thread` for file/model work; async HTTP/MQTT/SQLite; `run.sh` exports `OMP_NUM_THREADS` | `jsonl_logger.py`, `device_registry.py`, `modeling.py`, `run.sh` |
| Fail-safe | `dry_run` default `True` in `config.yaml` **and** `AppConfig`; Shadow topics only | `config.py`, `mqtt_client.py::actuator_topics` |
| Error policy | Never swallow: log + deterministic Prio 4 (`scheduler.mpc_cycle` catches everything from EMHASS) | `scheduler.py` |
| Determinism | Pure cascade, `Clock` protocol, canonical JSON hash, seeded sklearn, sorted structures | `cascade.py`, `verification.py`, `emhass_client.py::canonical_runtimeparams_hash` |
| Security | No own auth (trusts HA ingress token); ingress host allowlist; no CDN in UI; secrets via env/options | `web/app.py::_ALLOWED_INGRESS_HOSTS`, `config.yaml` |
| Filesystem policy | Persistent data only under `{data_dir}` (`/data`), temp under `/tmp`; one approved exception for atomic writes (temp file beside target) | `jsonl_logger.py`, `device_registry.py::_write_devices_atomic`, `modeling.py::ModelStore.save_sync` |
| Time | All persisted timestamps `YYYY-MM-DDTHH:MM:SS.sssZ` UTC via `format_utc_ms` | `logging/verification.py` |

---

## 4. Control Core Deep Dive (safety-critical)

### 4.1 The 1 Hz cycle (`src/hems/control/scheduler.py::ControlScheduler.control_cycle`)

Order matters and is tested:

1. `inputs = self._state.inputs`; if `None`, return `None` (nothing logged, nothing published).
2. Build `effective_config = self._config.model_copy(update={operating_mode, dry_run})` from
   **LiveState**, not from the original config (runtime switches win).
3. `setpoint_age_s = clock.now_utc() - self._emhass_time_utc` (virtual time in HIL).
4. `evaluate_cascade(inputs, effective_config, self._emhass_result, setpoint_age_s)`.
5. `self.last_outputs = outputs` (used by ReplayDriver).
6. `is_mpc_cycle = self._mpc_pending; self._mpc_pending = False`.
7. `should_log_decision(...)`; if false → **still publish** outputs and dispatch, return `None`.
8. If logging: derive the *audit* trigger (`PERIODIC_1HZ` for pure heartbeat, `SETPOINT_CHANGE` for
   pure value change), build the record, append JSONL, INSERT SQLite, publish, dispatch,
   publish `status/last_decision`, compute `dispatch_monotonic_ns`, schedule verification, update
   `_last_logged`, `_last_raw_trigger`, `_last_log_monotonic_ns`.

`control_cycle` accepts `now_monotonic_ns` so the replay driver can inject virtual time; the
`DecisionTraceRecord.decision_id` = second-resolution UTC + 4-digit sequence
(`_decision_seq` increments per logged record).

### 4.2 Deduplication rule (`should_log_decision`)

Log if **any** is true: no previous record; MPC cycle; `winning_priority` changed; raw trigger
changed (compared against `previous_trigger`, the *un-modified* cascade trigger); `|Δwallbox| > 10 W`;
`|Δbattery| > 10 W`; `cmd_heatpump_sg_ready` changed; `seconds_since_last_log >= audit_heartbeat_s`.

`previous_trigger` exists because a heartbeat record stores `PERIODIC_1HZ`; without it, the next real
`PERIODIC_1HZ` cycle would look like a "trigger change" and re-log immediately.

### 4.3 Cascade steps (`src/hems/control/cascade.py::evaluate_cascade`)

**Step 0 — base setpoints.**
```
A_BASELINE                  → baseline(compute_baseline_setpoints), P3, emhass_status="disabled"
EMHASS ok & setpoints & age ≤ mpc_interval_s + 60 → EMHASS setpoints, P3, "ok"
otherwise                   → baseline but wallbox = min(wallbox, dso_14a_min_power_w), P4,
                              trigger=SOLVER_TIMEOUT_FALLBACK, rule "P4_fallback_active",
                              emhass_status = "stale" if result None or ok else result.status
```
The P4 wallbox cap at 4200 W is the deliberate "safe throttle" for solver outages.

**Step 1 — P2 comfort.**
- `t_buffer_c < heatpump_temp_min_c` → `heatpump_w = nominal`, rule `P2_hp_temp_below_min`,
  `winning_priority = min(current, 2)` (so P2 also outranks the P4 fallback).
- `t_buffer_c > heatpump_temp_max_c` → `heatpump_w = 0`, rule `P2_hp_temp_above_max`
  (**priority is not lowered**; this is a "just switch off" case).
- EV target SoC: `e_missing_wh = (target - soc)/100 * ev_capacity_wh`,
  `p_required = e_missing_wh / (departure_min/60)`. **Round-up before clamping:**
  `0 < p_required < wallbox_min_power_w` → `p_required = wallbox_min_power_w` (1380 W), then
  `wallbox_w = min(p_required, wallbox_max_power_w)` only if it *increases* the setpoint →
  rule `P2_ev_target_soc_guard`, `winning_priority = 2`, `trigger = COMFORT_GUARD_OVERRIDE`.

**Step 1.5 — SG-Ready pre-quantisation (fix K1).**
`map_heatpump_power_to_sg_ready(heatpump_w, config, force_blocked=False, force_boost=(t_buffer < min))`.
Mapping table (`control/modes.py`):

| Condition | SG state | `heatpump_w` |
|---|---|---|
| `force_blocked` | `BLOCKED` | 0.0 |
| `force_boost` | `FORCED` | nominal |
| `heatpump_w <= 0` | `NORMAL` | 0.0 |
| `0 < heatpump_w < 0.8·nominal` | `RECOMMENDED` | 0.5·nominal |
| else | `FORCED` | nominal |

All later P1 arithmetic uses the **quantised** value. `BLOCKED` is reserved for P1 shedding.

**Step 2a — § 14a EnWG (EMS netting privilege).**
```
limit_14a  = max(inputs.dso_14a_limit_w, config.dso_14a_min_power_w)
pv_offset  = max(0, p_pv - p_house_base)
P_steuve,grid = max(0, wallbox + heatpump + max(0, battery) - pv_offset)
if P_steuve,grid > limit_14a: shed in this exact order
   1) battery charge down (to 0 at most)
   2) wallbox down; if target < wallbox_min_power_w → 0.0
   3) heatpump → 0.0 and sg_ready = BLOCKED
   rule "P1_14a_limit_violated_{int(P)}W_gt_{int(limit)}W", P1,
   trigger=DSO_14A_DIMMING_EVENT, override_reason=rule
else rule "P1_14a_limit_ok"
```
Battery **discharge** is never limited by § 14a (negative `battery_w` is excluded by `max(0, battery)`).

**Step 2b — § 9 EEG feed-in limit.**
```
max_feedin = pv_peak_w * eeg_pct/100
p_grid_est = house_base + wallbox + heatpump + battery - pv
if p_grid_est < -max_feedin:
    if soc_battery < 99: battery += min(excess, battery_max_charge - battery)
    battery, reclamped = reclamp_battery_after_eeg(...)   # A1/K6
    rules += "P1_eeg_feedin_limit_active" (+ "P1_14a_reclamp_after_eeg" if reclamped)
    P1, trigger = EEG_FEEDIN_LIMIT_EVENT
else rule "P1_eeg_feedin_ok"
```
`reclamp_battery_after_eeg` recomputes `P_steuve,grid` and removes **only** the EEG increment:
it early-returns unless `dso_14a_active and battery_w > 0.0`, and never zeroes an existing discharge.
This is the K6 guard: § 9 charging may not break the § 14a envelope.

**Step 2c — house fuse.**
Same `p_grid_est`; if `> house_fuse_limit_w`: (1) charge → 0, (2) increase discharge up to
`battery_max_discharge_w + battery_w` if `soc > 10`, (3) wallbox down (to 0 possible), (4) heatpump →
0 + `BLOCKED`; rule `P1_house_fuse_violated`, `trigger=HOUSE_FUSE_PROTECTION`. Else
`P1_house_fuse_ok`.

**Step 2.5 — global clamps (all paths).**
`0 < wallbox_w < wallbox_min_power_w → 0.0` (`POST_wallbox_below_min_clamped_to_0`);
`battery_w = clamp(−battery_max_discharge_w, battery_max_charge_w)`;
`heatpump_w = clamp(0, nominal)`. **No re-quantisation** after P1.

**Trigger precedence caveat:** § 14a sets `trigger=DSO_14A_DIMMING_EVENT`, then § 9 may overwrite it
with `EEG_FEEDIN_LIMIT_EVENT`, then the fuse with `HOUSE_FUSE_PROTECTION` — the last *violating* rule
wins the recorded trigger while `winning_priority` stays 1. `override_reason` is only set by § 14a.

### 4.4 Units and signs (violating these breaks the machine)

- Power: **W, float**. `p_grid_*`: import > 0, export < 0. `*_battery_w`: charge > 0, discharge < 0.
  `P_batt` from EMHASS is **inverted** (`battery_w = -P_batt`).
- PV and consumer loads ≥ 0. Energy Wh. SoC 0…100 %. Temperature °C. Price ct/kWh. CO₂ g/kWh.
- Timestamps UTC ISO-8601 with milliseconds.
- `SystemInputs.dso_14a_limit_w` must be ≥ 4200 when `dso_14a_active` (validator). The 4200 W floor is
  the BNetzA direct-control minimum; `AppConfig` additionally enforces `dso_14a_min_power_w ≥ 4200`.

---

## 5. Audit Logging & Verification

### 5.1 JSONL (`src/hems/logging/jsonl_logger.py`)

- Path `{data_dir}/logs/decision_trace.jsonl`; **rolling short-term buffer**, not the legal archive.
- Rotates when `current_size + line > jsonl_max_bytes` (default 10 MiB): gzip copy to
  `decision_trace.<UTCstamp>.jsonl.gz`, atomic `os.replace`, `unlink` original, prune to
  `jsonl_backup_count`.
- `asyncio.Lock` serialises writes; the actual write runs in `asyncio.to_thread`; `flush()` after each line.
- Append-only: never edited, never rewritten. Both record types share this file.

### 5.2 SQLite (`src/hems/logging/sqlite_store.py`)

- Path `{data_dir}/db/hems_audit.db`, `PRAGMA journal_mode=WAL`, `synchronous=NORMAL`, `foreign_keys=ON`.
- This is the **2-year proof source**. No pruning exists anywhere.
- `decisions` (PK `decision_id`), indexes on `timestamp_utc`, `(dso_14a_active, timestamp_utc)`, `(mode, timestamp_utc)`.
- Verification columns start NULL and are set later by `UPDATE … WHERE decision_id = ?`.
- `raw_json` stores the complete `DecisionTraceRecord` for lossless reconstruction.
- `learned_patterns` is **replaced atomically** per retrain: `BEGIN IMMEDIATE` → `DELETE` →
  `executemany` → `COMMIT`, `ROLLBACK` on error.
- `query_14a_events(since_utc)` returns dicts for the regulatory export.

Schema (authoritative DDL in `sqlite_store.py::_SCHEMA`):

```mermaid
erDiagram
  decisions {
    TEXT decision_id PK
    TEXT timestamp_utc
    TEXT mode
    INT dry_run
    TEXT trigger_reason
    INT winning_priority
    TEXT override_reason
    TEXT emhass_status
    INT emhass_solve_ms
    TEXT runtimeparams_hash
    REAL p_grid_before_w
    REAL p_pv_w
    REAL p_house_base_w
    REAL soc_battery_pct
    REAL soc_ev_pct
    REAL t_buffer_c
    REAL tariff_ct_kwh
    REAL co2_intensity_g_kwh
    INT dso_14a_active
    REAL dso_14a_limit_w
    REAL eeg_feedin_limit_pct
    REAL cmd_wallbox_w
    REAL cmd_battery_w
    TEXT cmd_heatpump_sg_ready
    REAL cmd_heatpump_w_est
    TEXT verified_at_utc
    REAL check_after_s
    REAL p_grid_after_w
    REAL controllable_load_after_w
    INT compliance_ok
    INT e2e_latency_ms
    TEXT raw_json
  }
  learned_patterns {
    TEXT pattern_id PK
    TEXT entity_id
    TEXT friendly_name
    TEXT domain
    TEXT day_type
    INT typical_on_minute
    INT typical_off_minute
    REAL avg_duration_min
    REAL std_dev_min
    REAL confidence
    INT sample_count
    REAL estimated_power_w
    TEXT updated_at_utc
  }
```
No FK is declared; the JSONL verification record and the SQLite UPDATE are linked by `decision_id`
application-side (documented 1:1 integrity requirement of fix K4).

### 5.3 Verification tracker (`src/hems/logging/verification.py`)

- One `asyncio.Task` per logged decision; sleeps `verification_delay_s` on the injected `Clock`
  (`RealClock` in production, `SimulatedClock` in HIL).
- `controllable_load_after_w = max(0, min(p_grid, p_grid + p_pv − p_house_base))` — netting-consistent
  aggregate (K2).
- `compliance_ok`:
  - `dso_14a_active` in the original decision → `controllable_load ≤ limit_14a · 1.02`
  - else if `HOUSE_FUSE_PROTECTION` → `p_grid ≤ house_fuse_limit · 1.02`
  - else if `EEG_FEEDIN_LIMIT_EVENT` → `p_grid ≥ −max_feedin · 1.02`
  - else `True`
- `e2e_latency_ms = (dispatch_ns − decision_ns) // 1_000_000`.
- Writes `VerificationTraceRecord` to JSONL, then `sqlite.update_verification`.
- `format_utc_ms(dt)` is the canonical timestamp formatter used across the codebase.

---

## 6. I/O Layer

### 6.1 MQTT (`src/hems/io/mqtt_client.py`)

Subscribed: `{p}/sensors/state` (SystemInputs JSON), `{p}/control/mode`, `{p}/control/dry_run`
(`"true"|"false"`, anything else rejected), `{p}/dso/14a_signal` (`{"active":bool,"limit_w":float}`).

Published:
- `ActuatorPublisher` → `{p}/cmd/{wallbox_w,battery_w,heatpump_sg_ready}` or
  `{p}/shadow/cmd/...` when `dry_run`.
- `{p}/status/last_decision` (always).
- Registry dispatcher → `{p}/cmd/<device_id>` (or shadow) — **different topic family**, see §14.3.

Credential resolution: if both username and password are empty *and* `SUPERVISOR_TOKEN` exists, one
`GET http://supervisor/services/mqtt`; failure logs and falls back to configured values.

`LiveState` holds `inputs`, `operating_mode`, `dry_run`, and a **sticky** `_pending_dso` overlay that is
re-applied to every new snapshot (`set_inputs`).

### 6.2 EMHASS (`src/hems/io/emhass_client.py`)

`POST {emhass_url}/action/naive-mpc-optim` with a complete `runtimeparams` dict:

```
prediction_horizon 24            time_step 15                  soc_init soc/100
soc_final 0.20                   load_cost_forecast[24]         prod_price_forecast[24] (0.08 or 0.0)
pv_power_forecast[24]            load_power_forecast[24]        def_total_hours [wallbox_h, hp_h]
number_of_deferrable_loads 2     nominal_power_of_deferrable_loads [wallbox_max, hp_nominal]
alpha 0.5  beta 0.5              weight_battery_discharge cycle_cost/100      costfun "profit"
+ B: maximum_power_from_grid = house_fuse_limit_w
+ C: maximum_power_from_grid = dso_limit (active) | min(fuse, 8000) (inactive)
     maximum_power_to_grid  = pv_peak * eeg_pct/100
```
- `runtimeparams_hash = sha256(canonical_json(sort_keys, separators=(',',':')))[:8]`.
- Failure mapping: `TimeoutException → status="timeout"`, any `HTTPError`/non-200/invalid JSON/missing
  columns → `status="error"`; all carry `solve_ms` and the hash. `EmhassResult` is frozen with
  `extra="forbid"`, plus optional 24-slot schedules (`wallbox_schedule_w`, `heatpump_schedule_w`,
  `battery_schedule_w`) used by the forecast UI.
- Parsing is index-0 only for setpoints; schedules are padded by repeating the last value.
- CO₂ pricing constant `_CO2_COST_EUR_PER_KG = 0.05` (EUR per kg g→kg via /1000).
- Deferrable hours: wallbox from missing EV energy / `wallbox_max_power_w`; heat pump from
  `(temp_min − t_buffer)·1500 Wh/K / COP 3.5 / nominal`.

### 6.3 HA Core (`src/hems/io/ha_core_client.py`)

Base URL `ha_api_url` (`http://supervisor/core/api`), token = `ha_token` or `SUPERVISOR_TOKEN`.
Missing token ⇒ warn once, return safe empties (`[]`, `{}`, `False`) — the add-on must run outside HA.
- `get_states()` → `HaEntityState` (projects only known fields; `last_updated`/`context` dropped so
  `extra="forbid"` accepts the payload).
- `get_history(entity_ids, start, end)` → `{entity_id: sorted[HaHistoryPoint]}` via
  `/history/period/<start>?filter_entity_id=…&minimal_response=true&no_attributes=true`.
- `call_service(domain, service, service_data)` → bool (200/201).

### 6.4 Market data (`src/hems/io/market_client.py`)

- Methods: `get_forecast()` (pure cache read, MPC-safe), `refresh(force=False)` (lock +
  `market_refresh_interval_s` TTL), `_build_forecast` fallback chain
  `energy_charts → awattar → cache`, or `ha_sensor` → cache.
- `MarketForecast` = 24 × `MarketSlot` + `load_cost_forecast_eur_kwh` + `co2_forecast_g_kwh`,
  `source ∈ {energy_charts, awattar, ha_sensor, cache}`.
- Gross price: `max(0, (spot_eur_mwh/10 + grid_fees_ct) * (1 + vat/100))`.
- CO₂: `clamp(650 · (1 − ren_share/100), 40, 650)`.
- aWATTar hourly values replicated into 4 quarter-hour slots.
- Energy-Charts parsing is deliberately tolerant (`price|values`, `ren_share|values|forecast`).
- Assembly anchors slots to the current 15-minute grid and forward-fills the last known value; if the
  first slot has no data at all, assembly fails (`None`) and the previous cache survives.

---

## 7. Device Registry & Actuation

`src/hems/control/device_registry.py`

### 7.1 Model

`ControllableDevice` (`extra="forbid"`, **not** frozen): `device_id` (`^[a-z0-9_-]{1,64}$`), `name`,
`category ∈ {wallbox,battery,heatpump,deferrable_load,appliance_cycle,monitored_load}`,
`is_controllable`, `control_mode ∈ {none,continuous_watt,binary_switch,sg_ready}`, `enabled`,
`is_steuve_14a`, `priority_rank 1..100`, `min/max/nominal_power_w`, sensor ids, `washdata_prefix`,
`source_integration ∈ {manual,washdata,ha_power_sensor,ha_pattern}`,
`transport ∈ {none,mqtt,ha_service}`, `mqtt_command_topic`, `ha_binding`.

Validator rules: non-controllable ⇒ `is_steuve_14a` forced False (mutated in validator);
controllable ⇒ transport ≠ none; MQTT ⇒ non-empty `mqtt_command_topic`; HA_SERVICE ⇒ `ha_binding`;
`min ≤ max`, `nominal ≤ max`.

### 7.2 Persistence

`{data_dir}/config/devices.json`, a JSON **list**. Atomic write:
`.{name}.tmp` in the same directory + `os.replace` (the approved /tmp exception).
Corrupt/unreadable file ⇒ log + reseed defaults (data loss is accepted and logged).
Seeded defaults: `default_wallbox`, `default_battery`, `default_heatpump` (all MQTT, steuVE,
min/max from `AppConfig`).

### 7.3 Registry shedding (separate stage, cascade untouched)

`apply_registry_load_shedding(outputs, inputs, config, devices)`:
only `DEFERRABLE_LOAD` devices that are enabled, controllable and `is_steuve_14a` are eligible;
they start at `nominal_power_w`; if `dso_14a_active` and
`wallbox + hp + max(0,battery) + Σsetpoints − pv_offset > limit_14a`, shed by ascending
`priority_rank` (lowest rank first) with rule `P1_registry_load_shed_<device_id>`.
`evaluate_cascade` signature and behaviour are untouched by design (Phase 5 constraint).

### 7.4 Dispatch

`dispatch_cascade` → `dispatch_outputs` merges
`{default_wallbox: cmd_wallbox_w, default_battery: cmd_battery_w, default_heatpump: cmd_heatpump_w_est}`
with registry setpoints, then per device `dispatch_device`.
- Skips `not enabled` / `not is_controllable`.
- `binary_switch` → `nominal_power_w` if > 0.
- MQTT: publishes to `{prefix}[/shadow]/cmd/<device_id>` (see §14.3).
- HA_SERVICE: picks `service_off` when value ≤ 0 and it exists, else `service_on_or_set`, adds
  `entity_id` and `value_field: value`; in `dry_run` **only logs** the shadow call.

---

## 8. Forecast Stack (rule/pattern based)

### 8.1 Pattern learning (`src/hems/forecast/pattern_learner.py`)

- Candidate entities: `light.*`, `switch.*` (excluding `hems_*`), plus `*_running` / `*_state`
  binary/sensors, plus caller-supplied extras (`analyze_entities`).
- Active-state set `{on, running, starting, ending}`; events extracted from history pairs, capped at
  720 min, min 2 min.
- Circular statistics: mean angle `atan2(Σsin, Σcos)` mod 1440, circular std from resultant length.
- Clustering over 5-min candidate centers within a ±30-min window; keeps the sample count per day
  (best distance per date), suppresses centers closer than 60 min, then filters
  `sample_count ≥ 3`, `confidence = samples/days ≥ 0.50`, `std ≤ 35 min`.
- `LearnedPattern.pattern_id = f"{entity_id}_{day_type}_{mean:04d}"`.
- Power estimate priority: WashData power → registry nominal → measured → domain default
  (light 15 W, switch 100 W, appliance 800 W, otherwise 50 W).

### 8.2 WashData adapter (`src/hems/forecast/washdata_adapter.py`)

Detects appliances by `sensor.<slug>_state` in the 13-value WashData state set **plus** at least one
of `sensor.<slug>_time_remaining` / `binary_sensor.<slug>_running`.
Builds `WashDataLiveStatus` incl. `reference_profile_w` (from program/progress attributes),
projected/last-cycle energy and duration.
`project_washdata_forecast` returns **exactly 96 slots**: active cycle first (profile-indexed by
progress, else average power from remaining energy/time capped at 3680 W, confidence 0.90–0.95), then
habitual patterns for the remaining slots (`WASHDATA_HABITUAL`).

### 8.3 Per-consumer/system forecast (`src/hems/forecast/appliance_forecaster.py`)

`ApplianceForecaster.build_forecast` per enabled device, in this priority:
1. WashData live status → `project_washdata_forecast`;
2. controllable device → EMHASS schedule (`heatpump/battery/wallbox_schedule_w`, confidence 0.90 for
   24 slots, then `min_power_w` baseline);
3. learned patterns → `_pattern_slots`;
4. HA history (≥3 samples per (day-type, slot)) → `_history_slots` (confidence 0.75);
5. static `min_power_w` (confidence 0.20).
Then, patterns not covered by the registry become extra consumers (`category="light"|"switch"`,
`source_integration="ha_pattern"`). Aggregates: `total_house_predicted_w` (all) and
`aggregated_uncontrollable_w` (**only** `is_controllable == False`).

`ForecastManager`: cached `SystemForecastReport` + `asyncio.Lock`; `refresh()` pulls states, WashData
statuses, patterns from SQLite, devices, history (only for `analyze_entities(...)` output) and rebuilds.
`retrain_patterns()` runs `learn_patterns` in a thread and `replace_patterns` in SQLite.
Background loops: `run_background()` every 60 s, `run_retrain_loop()` every
`pattern_retrain_interval_s`.

**Coupling to EMHASS (Phase 6/7 rule):** `scheduler.mpc_cycle` passes
`report.aggregated_uncontrollable_w` (first 24 slots **verbatim**, no hourly averaging) as
`load_power_forecast`; if the vector is missing/zero, the constant `p_house_base_w` is used.

### 8.4 Bottom-up ML forecast (`src/hems/forecast_ml/*`, optional)

| Module | Responsibility |
|---|---|
| `config.py` | `ForecastMlConfig` (enabled False by default), `ForecastEntityConfig`, device classes, `FLEXIBLE_DEVICE_CLASSES`, `GENERATION_DEVICE_CLASSES` |
| `data_loader.py` | `HaWebSocketClient` (auth via `SUPERVISOR_TOKEN`, injectable `connector`), `DataLoader` for `recorder/statistics_during_period`, `history/history_during_period`, `weather.get_forecasts` |
| `preprocessing.py` | `energy_to_power` (counter diffs, resets dropped, gap cap 7200 s), `resample` (15/60 min), `impute_gaps`, `despike` (MAD×12), `time_features`, async `PreprocessPipeline` |
| `features.py` | **Horizon-safe lags** `[H, H+24, 168]` so training and inference share one matrix; cyclic hour/dow; class-specific weather channels |
| `modeling.py` | `QuantileModeler` (p10/p50/p90 HistGBR, 100 iters, 15 leaves), chronological holdout 80/20, cold-start weekday/hour profile, `ModelStore` (joblib, atomic, sklearn-version gate), `_enforce_monotonic_and_clip` |
| `aggregator.py` | `aggregate()` → `total_consumption`, `total_generation`, `net_grid`, `flexible_load`; battery split by sign; conservative net `(c10−g90, c50−g50, c90−g10)` then sorted |
| `publisher.py` | MQTT discovery under `homeassistant/sensor/hems_forecast_ml/<uid>/config`, all retained; per-sensor error isolation; MAE sensor |
| `manager.py` | `ForecastMLManager`: feature flag, initial cycle on startup, forecast loop (`forecast_interval_s`), training loop at local `train_hour_local`, per-entity error isolation, clean shutdown |

Note `manager._load_history` constructs a throwaway `ForecastEntityConfig(device_class="baseload")`
just to satisfy `DataLoader`; the real device class is passed to `train/predict`.

---

## 9. Web UI & REST API

`src/hems/web/app.py` (factory, no global state; uvicorn only in `main.py`).

Middleware `ingress_only_guard`: when `config.ingress_only`, allow only hosts
`172.30.32.2`, `127.0.0.1`, `::1`, `testclient`; otherwise 403. No authentication by design
(trusts the ingress token).

| Method | Path | Purpose |
|---|---|---|
| GET | `/` | `static/index.html` |
| GET | `/api/dashboard` | mode, dry_run, live inputs, last decision, device counts, WashData statuses, pattern count |
| POST | `/api/control/mode` | `{mode}` → `scheduler.set_operating_mode` |
| POST | `/api/control/dry_run` | `{dry_run}` → `scheduler.set_dry_run` (logs WARNING when disabling shadow) |
| GET | `/api/devices` | registry list |
| POST | `/api/devices` | upsert (201) |
| PUT | `/api/devices/{id}` | upsert, 400 on id mismatch |
| PATCH | `/api/devices/{id}/enabled` | enable/disable, 404 if unknown |
| DELETE | `/api/devices/{id}` | 404 if unknown |
| GET | `/api/ha/entities?domain=a,b` | HA states (filter by domain) |
| GET | `/api/integrations/washdata` | discovered WashData appliances |
| POST | `/api/integrations/washdata/sync` | import into registry |
| GET | `/api/patterns` | learned patterns from SQLite |
| POST | `/api/patterns/retrain` | retrain now |
| GET | `/api/forecasts` | cached report (refresh if empty) |

Frontend `static/index.html` (462 lines, no build step, no CDN): four tabs
(Übersicht & Live-Regelung, Einzelverbraucher-Prognosen, Erkannte Schaltmuster, Verbraucher & Geräte),
theme toggle, 96-slot bar chart, shadow banner. **All fetches are relative without a leading slash**
(`fetch("api/...")`) so the UI works behind `/api/hassio_ingress/<token>/`. Server routes *do* start with
`/`; the comment at the top of `app.py` explicitly warns not to "fix" this asymmetry.

---

## 10. Quasi-HIL, KPI, Benchmark

### 10.1 Replay (`src/hems/hil/replay_driver.py`)

- CSV schema (exact, order enforced): `timestamp_utc,p_pv_w,p_house_base_w,tariff_ct_kwh,
  co2_intensity_g_kwh,ev_connected,ev_departure_in_min,dso_14a_active,dso_14a_limit_w`.
- `PlantInitialState` defaults: battery 50 %, EV 30 %, buffer 48 °C (fix B3).
- `PlantSimulator.step`: battery SoC with η=0.95, EV with η=0.92, buffer loss
  `0.0005 °C/s`, thermal gain `P·COP 3.5 / 1500 Wh/K`, and `p_grid_w` per sign convention.
- `SimulatedClock` implements the `Clock` protocol with waiters and `advance_to` (4 loop passes +
  gather), so verification tasks fire deterministically.
- `FaultInjectingEmhassClient` injects `INJECT_SOLVER_TIMEOUT`; `_row_inputs` applies
  `INJECT_14A_DIMMING` and `INJECT_NEGATIVE_TARIFF` windows.
- Driver runs the **real** `ControlScheduler` (including JSONL + SQLite), triggers `mpc_cycle()` when
  `elapsed_s % mpc_interval_s == 0`, calls `control_cycle(now_monotonic_ns=virtual_ns)`, yields twice
  with `asyncio.sleep(0)` so the verification task registers its waiter, then advances the clock.
- **Gotcha:** `BenchmarkEmhassClient.optimize` signature mismatch (§14.1).

### 10.2 KPI (`src/hems/hil/kpi_calculator.py`)

Zero-order-hold integrals with `max_step_s` cap (default 900 s; last Δt repeated).
Outputs `KpiReport`: peak/mean/peak-to-average grid import, kWh import, cost EUR, CO₂ kg,
§ 14a event count and compliance %, comfort violations (`t_buffer < temp_min`), p95 e2e latency,
solver fallback count (`winning_priority == 4`).
CLI: `python -m hems.hil.kpi_calculator --db … --out report.json`.

### 10.3 Benchmark (`src/hems/hil/benchmark.py`)

- Reference profiles H25 (household), P25 (practice/commercial), S25 (school) with synthetic PV bell
  curve, tariff (18/28/42 ct), CO₂ (240/380/520 g/kWh) and a simulated § 14a window at steps 10–13.
- `BenchmarkEmhassClient`: deterministic, mode-dependent setpoints (no HTTP, no solver).
- `run_benchmark(spec, out, profiles, modes)` runs profile × mode through `ReplayDriver`, computes KPIs,
  adds `net_cost_soc_adjusted_eur` (residual value of stored energy with round-trip 0.9025) and exports
  CSV/JSON/Markdown via `export_report`.
- **Known defect (FIXED 2026-11-30):** see §14.1 — the offline optimiser previously lacked the
  scheduler's `optimize()` keyword arguments, so through `ReplayDriver` every mode degraded to Prio 4.
  Now guarded by `tests/test_benchmark.py::test_benchmark_client_survives_scheduler_mpc_cycle`.

---

## 11. Configuration Reference (`hems_orchestrator/config.yaml` ↔ `src/hems/config.py::AppConfig`)

`config.yaml` is the operator-facing schema; `AppConfig` is the runtime mirror with `extra="forbid"`.
`load_config()` reads `HEMS_OPTIONS_PATH` (default `/data/options.json`) and applies `HEMS_<FIELD>`
environment overrides for every declared field.

| Option | Default | Meaning / why it matters |
|---|---|---|
| `operating_mode` | `C_GRID_SUPPORTIVE` | A/B/C |
| `dry_run` | `true` | Shadow mode — never publish real commands |
| `mqtt_*` | `core-mosquitto:1883`, prefix `hems` | Broker + topic namespace |
| `emhass_url`, `emhass_timeout_s` | `http://a0d7b954-emhass:5000`, 15 s | Optimiser endpoint |
| `mpc_interval_s` | 900 | Optimiser cadence; also setpoint freshness window (+60 s) |
| `control_loop_interval_s` | 1.0 | 1 Hz cascade |
| `verification_delay_s` | 10.0 | Delay before § 14a effect proof |
| `house_fuse_limit_w` | 22000 | P1 fuse protection |
| `pv_peak_w` | 10000 | Basis for the § 9 EEG feed-in limit |
| `eeg_feedin_limit_pct` | 60.0 | § 9 EEG percentage |
| `dso_14a_min_power_w` | 4200 | Regulator floor; validator rejects < 4200 |
| `battery_*` | 10 kWh, ±5000 W, 5 ct/kWh | Battery model + `weight_battery_discharge` |
| `wallbox_max/min_power_w` | 11000 / 1380 | Min power drives P2 round-up and the global clamp |
| `heatpump_*` | 2500 W, 45/58 °C | Comfort band + SG-Ready mapping |
| `ev_target_soc_pct`, `ev_capacity_wh` | 80 %, 60000 | EV guard |
| `jsonl_max_bytes`, `jsonl_backup_count` | 10 MiB, 10 | Rolling buffer only |
| `audit_heartbeat_s` | 60 | Max silence between audit records |
| `ha_api_url`, `ha_token` | `http://supervisor/core/api`, `""` | HA Core proxy |
| `ingress_port`, `ingress_only` | 8099, true | Web UI + host allowlist |
| `pattern_lookback_days`, `pattern_retrain_interval_s`, `auto_discover_washdata`, `timezone` | 14, 21600, true, Europe/Berlin | Forecast layer |
| `tariff_source` | `energy_charts` | `mqtt_only|energy_charts|awattar|ha_sensor` |
| `tariff_grid_fees_ct_kwh`, `tariff_vat_pct`, `ha_tariff_entity_id` | 18.0, 19.0, null | Gross price model |
| `market_refresh_interval_s` | 1800 | Market cache TTL |
| `forecast_ml.*` | `enabled: false` | Optional ML block (see `forecast_ml/config.py`) |

Server code never invents defaults that contradict `config.yaml`; when you add an option, update
**both** files, `tests/conftest.py::valid_options` (if validation-relevant) and the options schema.

---

## 12. Feature-by-Feature Reference (entry points → internals → interactions)

### F6 — Priority cascade *(the product's core)*
- **Entry:** `evaluate_cascade` called only from `ControlScheduler.control_cycle`; also indirectly from
  `ReplayDriver`.
- **Inputs:** `SystemInputs`, `AppConfig`, `EmhassResult | None`, `setpoint_age_s`.
- **Outputs:** `ControlOutputs`, `DecisionDerivation`, `TriggerReason` — all frozen Pydantic models.
- **Interactions:** consumes EMHASS results (F4), is persisted by F7, drives actuation (F3/F11), and its
  `winning_priority`/`solver_fallback_count` feed the KPI (F19).
- **Edge cases:** EMHASS present but stale (> interval+60 s) → P4; `A_BASELINE` ignores EMHASS
  entirely; `t_buffer > max` does not lower priority; PV battery charging during § 9 may be clamped back
  by § 14a; wallbox values in (0, 1380) never escape.

### F11/F12 — Device registry & WashData onboarding
- **Entry:** `main.async_main` (initialize + sync), `web/app.py` (CRUD), `scheduler` (dispatch).
- **Side effects:** writes `devices.json` atomically, triggers `ForecastManager.refresh` via
  `set_change_callback`.
- **Interactions:** non-controllable devices feed `aggregated_uncontrollable_w` only; `is_steuve_14a`
  gating decides whether registry shedding applies.

### F16 — Market data
- **Entry:** `scheduler._run_market_loop` (only when `tariff_source != "mqtt_only"`) and
  `mpc_cycle` (cache read).
- **Interactions:** writes into `LiveState` (tariff/CO₂) and into `runtimeparams.load_cost_forecast`.
- **Fallback:** any HTTP/parse failure → last cache with `source="cache"`; no exception escapes.

### F17 — ML forecast
- **Entry:** `main.async_main` (`ForecastMLManager.startup/run/shutdown`), fully inert when disabled.
- **Side effects:** model files under `models_dir`, retained MQTT discovery/state/attribute topics.
- **Interactions:** none with the control core; it is an outbound reporting channel.

### F15 — Web UI
- **Entry:** uvicorn task in `main.py`.
- **Interactions:** mutates `AppConfig`/`LiveState` through the scheduler; never touches cascade logic.

### F18/F19 — HIL & benchmark
- **Entry:** library use + CLI (`kpi_calculator.cli_main`), `run_benchmark`.
- **Interactions:** uses production classes unmodified (that is the point), writes to a throwaway
  `data_dir` per run.

---

## 13. Data Models (canonical, `src/hems/models.py`)

All frozen, `extra="forbid"`.

| Model | Fields (abridged) | Notes |
|---|---|---|
| `SystemInputs` | `p_grid_before_w`, `p_pv_w≥0`, `p_house_base_w≥0`, `soc_battery_pct 0..100`, `soc_ev_pct 0..100`, `ev_connected`, `ev_departure_in_min?`, `t_buffer_c`, `tariff_ct_kwh`, `co2_intensity_g_kwh≥0`, `dso_14a_active`, `dso_14a_limit_w`, `eeg_feedin_limit_pct 0..100`, `pv_forecast_next_1h_w=0` | validator: active ⇒ limit ≥ 4200 |
| `ProposedSetpoints` | `wallbox_w≥0`, `battery_w`, `heatpump_w≥0` | EMHASS/baseline output |
| `DecisionDerivation` | `emhass_status ∈ {ok,timeout,error,stale,disabled}`, `emhass_solve_ms?`, `runtimeparams_hash?`, `emhass_proposed_setpoints_w?`, `cascade_evaluated_rules[]`, `winning_priority 1..4`, `override_reason?` | full audit chain |
| `ControlOutputs` | `cmd_wallbox_w≥0`, `cmd_battery_w`, `cmd_heatpump_sg_ready`, `cmd_heatpump_w_est≥0` | final setpoints |
| `VerificationResult` | `check_after_s`, `verified_at_utc`, `p_grid_after_w`, `controllable_load_after_w`, `compliance_ok`, `e2e_latency_ms` | |
| `DecisionTraceRecord` | `event_type="decision"`, `decision_id` (`^\d{4}-…Z_\d{4}$`), `timestamp_utc`, `mode`, `dry_run`, `trigger`, `inputs`, `derivation`, `outputs` | JSONL + SQLite |
| `VerificationTraceRecord` | `event_type="verification"`, `decision_id`, `verification` | JSONL + UPDATE |
| `TriggerReason` | `mpc_cycle, periodic_1hz, dso_14a_dimming_event, eeg_feedin_limit_event, house_fuse_protection, comfort_guard_override, solver_timeout_fallback, setpoint_change` | |
| `HeatpumpSGReadyMode` | `blocked, normal, recommended, forced` | |

Other Pydantic families: `EmhassResult`, `MarketSlot/MarketForecast`, `HaEntityState/HaHistoryPoint`,
`ControllableDevice`/`HaServiceBinding`, `LearnedPattern`, `WashDataLiveStatus`,
`ConsumerForecast`/`SystemForecastReport`, all `forecast_ml` models, `ModelBundle`/`ForecastResult`,
`KpiReport`/`BenchmarkReport`/`BenchmarkRun`.

---

## 14. Things You Must Know Before Changing Code

### 14.1 FIXED (2026-11-30) — benchmark used to degrade to Prio 4 (signature mismatch)
**History:** `hil/benchmark.py::BenchmarkEmhassClient.optimize(self, inputs)` lacked the
`aggregated_load_w` / `market_forecast` parameters that `scheduler.mpc_cycle` passes
(`optimize(inputs, market_forecast=market_forecast)`). The resulting `TypeError` was caught by the
"any exception → Prio 4" handler, so **every** benchmark run executed the fallback path
(`emhass_status="stale"`, `P4_fallback_active`) and all mode KPIs were silently falsified.
Reproduction that exposed it (8-step H25 replay):
```
EMHASS MPC cycle failed, falling back to Prio 4: BenchmarkEmhassClient.optimize() got an
unexpected keyword argument 'market_forecast'
winning_priority: 2   emhass_status: stale   rules: ['P4_fallback_active', ...]
```
**Fix applied:** the signature now mirrors the base client
(`optimize(self, inputs, aggregated_load_w=None, market_forecast=None)`; both arguments are
deliberately unused — the benchmark optimiser is offline/deterministic) via `del` inside the method.
**Regression guard:** `tests/test_benchmark.py::test_benchmark_client_survives_scheduler_mpc_cycle`
runs a scenario through `ReplayDriver` (i.e. through `ControlScheduler.mpc_cycle`) and asserts
`emhass_status == "ok"`, `"P4_fallback_active" not in cascade_evaluated_rules`,
`winning_priority != 4` and `emhass_proposed_setpoints_w is not None`.
**Post-fix verification:** the same replay now yields `emhass_status: ok`; a 96-step H25 benchmark gives
peak 13 500 W (A), 15 750 W (B), 8 000 W (C) — the modes are distinguishable again, all with 100 %
§ 14a compliance.
**Quantified impact (96 steps = 1 day, 3 profiles × 3 modes, `ReferenceProfile`):**

| Profile | Mode | Cost EUR **before** | Cost EUR **after** | Peak W before | Peak W after | End SoC before | End SoC after |
|---|---|---|---|---|---|---|---|
| H25 | A_BASELINE | 8.971 | 8.971 (unchanged) | 13 500 | 13 500 | 41.2 % | 41.2 % |
| H25 | B_MARKET_ORIENTED | 9.763 | 10.957 | 6 700 | 15 750 | 41.2 % | 11.6 % |
| H25 | C_GRID_SUPPORTIVE | 9.763 | 10.983 | 6 700 | **8 000** | 41.2 % | 6.8 % |
| P25 | A_BASELINE | 8.878 | 8.878 (unchanged) | 13 500 | 13 500 | 83.8 % | 83.8 % |
| P25 | B_MARKET_ORIENTED | 9.670 | 10.448 | 6 700 | 15 800 | 83.8 % | 37.6 % |
| P25 | C_GRID_SUPPORTIVE | 9.670 | 10.317 | 6 700 | **8 000** | 83.8 % | 36.7 % |
| S25 | A_BASELINE | 8.643 | 8.643 (unchanged) | 13 500 | 13 500 | 88.0 % | 88.0 % |
| S25 | B_MARKET_ORIENTED | 9.435 | 10.137 | 6 700 | 15 700 | 88.0 % | 30.9 % |
| S25 | C_GRID_SUPPORTIVE | 9.435 | 9.896 | 6 700 | **8 000** | 88.0 % | 40.4 % |

Reading the table:
- **B and C were numerically identical before** (both pure Prio-4 baseline with the 4200 W wallbox cap →
  6 700 W peak, 9.763 EUR). The whole thesis claim "C is more grid-supportive than B" was unfalsifiable.
- **Mode A is unaffected** (it never consumes the EMHASS result: step 0 sets
  `emhass_status="disabled"`), which is why the bug stayed invisible.
- After the fix C is capped exactly at the documented 8 000 W `maximum_power_from_grid`
  (`min(house_fuse_limit_w, 8000)` in `build_runtimeparams`) while B peaks at the fuse-based value —
  the mode semantics are back. § 14a compliance stays 100 % in both cases.
**Lesson for this codebase:** any object passed as `emhass_client` must match
`EmhassClient.optimize` exactly (`emhass_client.py::optimize`,
`replay_driver.py::FaultInjectingEmhassClient.optimize`, `benchmark.py::BenchmarkEmhassClient.optimize`
are now aligned); the scheduler's blanket `except Exception` hides signature drift, so the regression test
must drive `ControlScheduler.mpc_cycle`, never the client method directly.


### 14.2 `mqtt_command_topic` is validated but never used
`DeviceCommandDispatcher.dispatch_device` publishes to `{prefix}[/shadow]/cmd/{device_id}`.
The configured `mqtt_command_topic` (required by the validator, seeded for default devices) is dead
data. Either honour it or document it as "intent only".

### 14.3 Two actuator topic families coexist
- `ActuatorPublisher`: `{p}/cmd/wallbox_w`, `/battery_w`, `/heatpump_sg_ready` (from the cascade).
- `DeviceCommandDispatcher`: `{p}/cmd/default_wallbox`, `/default_battery`, `/default_heatpump`
  (from the registry) — plus any user devices.

Both fire every cycle. An actuator bound to one family will not see the other. Also, for
`default_heatpump` (control_mode `sg_ready`) the dispatcher publishes a **numeric watt value**, not an
SG state — the SG state only travels on `cmd/heatpump_sg_ready`.

### 14.4 `dso_14a_limit_w` semantics
`config.yaml` has no option for it; it arrives inside `SystemInputs` from MQTT. The DSO overlay is
**sticky** (`LiveState._pending_dso` re-applied to every new snapshot). Always send an explicit
`{"active": false, …}` to clear a dimming state; there is no timeout.

### 14.5 Market overlay mutates the measurement snapshot
`LiveState.apply_market_forecast` overwrites `inputs.tariff_ct_kwh` and `co2_intensity_g_kwh` with slot
0 every MPC cycle. Downstream logic (P2 EV guard, EMHASS params, audit record) therefore sees the
market value, not the MQTT sensor value. With `tariff_source = mqtt_only` nothing is overwritten.

### 14.6 `AppConfig` is intentionally mutable
Only the Pydantic **domain** models are frozen. Mutating `AppConfig` at runtime is how mode/dry-run reach
`EmhassClient`/`MarketDataClient` (shared reference). Do not "harden" it to `frozen=True` without
rewiring schedulers.

### 14.7 Verification formula is netting-based, not per-device
`controllable_load_after_w = max(0, min(p_grid, p_grid + p_pv − p_house_base))`. If you need a
sum of actuator setpoints, compute it explicitly — do not "fix" this formula without re-deriving the
2-year compliance semantics (K2).

### 14.8 `winning_priority` is not monotonic per rule
`P2_hp_temp_above_max` lowers no priority; § 9/fuse overwrite `trigger` set by § 14a. Any new assertion
like "trigger implies priority" will be wrong. Assert on `winning_priority` or on
`cascade_evaluated_rules` instead.

### 14.9 Freshness window
`setpoint_age_s ≤ mpc_interval_s + 60` decides EMHASS usability. With the default 900 s, a frozen
scheduler longer than 16 min automatically degrades to Prio 4 (intended).

### 14.10 Log dedup threshold is 10 W
`abs(Δwallbox) > 10` / `abs(Δbattery) > 10`. A 5 W drift is invisible in the audit trail by design.
The heartbeat guarantees at least one record per `audit_heartbeat_s`.

### 14.11 Publish happens even when nothing is logged
`control_cycle` publishes on every cycle (1 Hz) whether or not a record was written. Do not add
rate-limiting inside `ActuatorPublisher` without considering controllers that expect periodic refresh.

### 14.12 Nothing in `hil/` may be imported by production modules
`hil/benchmark.py` imports `AppConfig(data_dir=…)`, i.e. it builds a second config in-process. Keep HIL
imports out of `main.py`/`control/`.

### 14.13 `SimulatedClock` requires yield points
`ReplayDriver.run` deliberately `await asyncio.sleep(0)` twice before advancing, so freshly created
verification tasks register their sleep waiter. Removing those yields loses the last verification.

### 14.14 JSONL is not the legal archive
Never build reporting on the JSONL; it rotates and prunes. Use `hems_audit.db` /
`query_14a_events`. Conversely, never mutate SQLite audit rows except the verification columns.

### 14.15 Add-on packaging constraints
`pyproject.toml::tool.setuptools.package-data` must keep `web/static/*.html`; the Dockerfile installs
pure-Python deps manually and `--no-deps` for the project; `init: false` + `ENTRYPOINT []` are required
for `/run.sh`. Touching any of these breaks the container build or the add-on boot.

### 14.16 Forecast numerics that look like bugs but are rules
- `_pattern_slots` uses `pattern.estimated_power_w * pattern.confidence or default_power_w` —
  the `or` means "if the product is 0.0, use the nominal power".
- `horizon_safe_lag_hours` returns `{H, H+24, 168}` so that a 48 h forecast never uses a 1 h lag
  (leakage prevention). Do not "add usefulness" by shrinking the lags.
- `aggregate()` sorts the net triple; that reorders quantile labels for pathological inputs on purpose.
- `ModelStore.load_sync` discards models on sklearn version mismatch (self-healing cold start).

### 14.17 HA API strictness
`_entity_state_from_raw` drops `last_updated` and `context`. Adding fields to `HaEntityState` without
adjusting the projection will start rejecting whole `/states` payloads.

### 14.18 Timezone use is asymmetric
Pattern/forecast code uses `ZoneInfo(config.timezone)`; audit/scheduler/verification use UTC only.
Never format audit timestamps in local time.

### 14.19 Energy-Charts assembly
Slots are anchored to the current 15-minute boundary and forward-filled. If the first slot is
unavailable, the whole refresh returns `None` (cache preserved) — that is intentional, not a crash.

### 14.20 Test hygiene rules (from `AGENTS.md`)
No `skip`, no weakened assertions, no real network (always `respx`), filesystem via `tmp_path`.
Gate commands are `ruff check src tests` **and** `pytest -v`, both executed in `hems_orchestrator/`.

---

## 15. Glossary

| Term | Definition |
|---|---|
| **HEMS** | Home Energy Management System — the orchestrator itself. |
| **EMHASS** | External HA add-on that solves an MPC optimisation; used strictly statelessly over HTTP. |
| **SteuVE** | Steuerbare Verbrauchseinrichtung (§ 14a EnWG): wallbox, heat pump, battery charging. |
| **Prio 1** | Safety/regulatory layer: § 14a EnWG, § 9 EEG, house fuse. Always wins. |
| **Prio 2** | User comfort layer (heat-pump temperature band, EV target SoC). |
| **Prio 3** | Optimiser plan (EMHASS or baseline in mode A). |
| **Prio 4** | Deterministic fallback when EMHASS is unusable. |
| **EMS-Saldierungsprivileg** | Only the resulting grid draw of the SteuVE counts against the § 14a limit; direct PV surplus may be netted off. |
| **§ 14a EnWG / BK6-22-300** | German rule allowing DSOs to dim controllable consumption; absolute watts, min 4200 W modelled here. |
| **§ 9 EEG (Solarspitzengesetz)** | 60 % feed-in cap at the grid connection point for certain PV systems. |
| **SG-Ready** | 4-state heat-pump interface (`blocked`=1, `normal`=2, `recommended`=3, `forced`=4). |
| **Wallbox min power** | 1380 W: below this an EV cannot charge; values in (0,1380) are clamped to 0. |
| **Shadow mode (`dry_run`)** | Only `{prefix}/shadow/cmd/...` topics are published. |
| **Decision trace** | Complete, append-only audit record of inputs → derivation → outputs. |
| **Quasi-HIL** | Replay of CSV scenarios against the real control core with a simulated clock and plant. |
| **runtimeparams hash** | First 8 hex chars of SHA-256 over canonical JSON of the EMHASS request. |
| **Aggregated uncontrollable load** | 96-slot sum of non-controllable consumer forecasts, fed into EMHASS. |
| **Horizon-safe lag** | Feature lag ≥ forecast horizon, preventing train/serve leakage. |
| **Cold start** | Weekday/hour quantile profile used when history is too short (<14 days or <30 samples). |

---

## 16. How to Change Things Safely (recipes)

**Add a new config option**
`config.yaml options+schema` → `AppConfig` field with bounds → `tests/conftest.py::valid_options` →
read it where needed. Prefer `Field(default=…, ge=…, le=…)` and keep the config.yaml default identical.

**Add a rule to the cascade**
Only inside `evaluate_cascade`, and only if it can be expressed as a deterministic function of
`(inputs, config, setpoints)`. Append a `cascade_evaluated_rules` entry, set `winning_priority` and
`trigger` consistently, and never emit a wallbox value in (0, 1380) — step 2.5 is the backstop. Add a
unit test in `tests/test_priority_cascade.py`; add the corresponding spec text to `docs/03` first
(the spec is binding).

**Add an actuator**
Registry device with a transport + binding, `is_controllable` correct, `is_steuve_14a` only if it really
is one. The dispatcher publishes `{prefix}[/shadow]/cmd/<device_id>`; do not add a new publisher class
without reconciling §14.3.

**Add an external data source**
Follow `market_client.py`: async httpx with timeout, structured error logging, cache with TTL,
deterministic fallback, never raise into the 1 Hz loop, add `respx` tests.

**Add an ML entity class**
`ForecastDeviceClass` enum + `FLEXIBLE_/GENERATION_DEVICE_CLASSES` + `_WEATHER_RELEVANT` +
`_NON_NEGATIVE_CLASSES` + aggregator branch. Then extend `config.yaml` schema.

**Touch the audit schema**
Add columns via migration SQL (no destructive rewrite), fill them with `NULL`, keep `raw_json`
authoritative, update `_INSERT_SQL`, `insert_decision`, `kpi_calculator` queries and tests. Never prune.

**Run the gate**
```bash
cd hems_orchestrator
ruff check src tests
pytest -v
```

---

## 17. Test Map (what protects what)

| Test file | Tests | Protects |
|---|---|---|
| `tests/test_config_and_models.py` | 11 | defaults, cross-field validation, `extra="forbid"`, timezone, 4200 W floor |
| `tests/test_audit_logging.py` | 19 | JSONL rotation/gzip/prune, SQLite insert/update/WAL, patterns, dedup, verification |
| `tests/test_emhass_client.py` | 20 | runtimeparams completeness, hashing, timeout/HTTP-error/invalid-JSON, sign inversion, schedules |
| `tests/test_priority_cascade.py` | 20 | every cascade step: § 14a, § 9 + reclamp, fuse, P2 round-up, SG-Ready pre-quantisation, post-clamp, P4 |
| `tests/test_quasi_hil_e2e.py` | 11 | replay determinism, fault injection, KPI end-to-end |
| `tests/test_device_registry.py` | 15 | validation, atomic persistence, WashData sync, shedding, dispatch/dry-run |
| `tests/test_pattern_forecast.py` | 11 | circular statistics, clustering thresholds, 96-slot construction |
| `tests/test_web_ui_api.py` | 9 | every REST route, ingress guard, device CRUD errors |
| `tests/test_market_client.py` | 15 | energy-charts/aWATTar/HA-sensor parsing, fallbacks, gross price, CO₂ clamp |
| `tests/test_forecast_ml_*` (7 files) | 60 | config, loader, preprocessing, features, modeling, aggregator, publisher, manager |
| `tests/test_benchmark.py` | 7 | profile shapes, CSV determinism, mode differences, report export, **scheduler-MPC regression (§14.1)** |
| **Total** | **203 functions / 209 tests** | |

`tests/conftest.py` provides `valid_options` only; helper builders (`make_inputs`) are re-imported from
`test_audit_logging` in other test modules — keep that helper signature stable.

---

## 18. Open Questions & Next Steps (for the next agent)

1. ~~Decide on the benchmark signature fix (§14.1)~~ — **done 2026-11-30**, regression-guarded.
2. Decide whether `mqtt_command_topic` becomes effective or is removed from the schema (§14.2).
3. Reconcile the duplicate `default_*` actuator topics (§14.3) — pick one family, migrate tests.
4. Confirm whether `verification` should count registry-shed deferrable loads (§14.7).
5. `AppConfig.tmp_dir` is declared but unused — either use it for caches or drop it (config drift risk
   because `extra="forbid"` blocks unknown keys in `options.json`).
6. `ForecastManager.run_background` uses raw `asyncio.sleep` rather than the `Clock` protocol; harmless in
   production, but it means HIL replay never refreshes forecasts — document or align.
7. Add a sentinel so `ControlScheduler.mpc_cycle` distinguishes "optimiser raised" from "optimiser
   returned an error status" (a `TypeError` currently looks identical to a solver outage in the audit
   trail; it only surfaced because a human read the logs).
