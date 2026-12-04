"""15-min-MPC-Loop & 1-Hz-Real-Time-Loop (docs/03 §4 Schritt 3, Fix C1/K4).

Log-Deduplizierung mit Heartbeat (audit_heartbeat_s); Verifikations-Scheduling
ausschließlich für tatsächlich geloggte Entscheidungen (K4). Alle I/O-Operationen
laufen nicht-blockierend; Solver-Fehler führen deterministisch zu Prio 4.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime

import aiomqtt

from hems.config import (
    AppConfig,
    BatteryControlMode,
    HeatpumpControlMode,
    OperatingMode,
    WallboxChargeMode,
)
from hems.control.cascade import evaluate_cascade
from hems.control.device_registry import DeviceCommandDispatcher, DeviceRegistry
from hems.forecast.appliance_forecaster import ForecastManager
from hems.forecast_ml.manager import ForecastMLManager
from hems.io.emhass_client import EmhassClient, EmhassResult
from hems.io.ha_core_client import HaCoreClient
from hems.io.market_client import MarketDataClient
from hems.io.mqtt_client import ActuatorPublisher, LiveState, publish_control_states
from hems.logging.jsonl_logger import JsonlLogger
from hems.logging.sqlite_store import SqliteAuditStore
from hems.logging.verification import Clock, RealClock, VerificationTracker, format_utc_ms
from hems.models import (
    ControlOutputs,
    DecisionDerivation,
    DecisionTraceRecord,
    ProposedSetpoints,
    SystemInputs,
    TriggerReason,
)

logger = logging.getLogger(__name__)


def should_log_decision(
    previous: DecisionTraceRecord | None,
    outputs: ControlOutputs,
    derivation: DecisionDerivation,
    trigger: TriggerReason,
    is_mpc_cycle: bool,
    seconds_since_last_log: float | None,
    heartbeat_s: int,
    previous_trigger: TriggerReason | None = None,
) -> bool:
    """Log-Deduplizierung & Heartbeat (docs/03 Schritt 3, Fix C1).

    previous_trigger erlaubt den Vergleich gegen den rohen Kaskaden-Trigger des
    letzten geloggten Zyklus (Heartbeat-Logs speichern PERIODIC_1HZ, dürfen aber
    keinen künstlichen Trigger-Wechsel erzeugen).
    """
    if previous is None or is_mpc_cycle:
        return True
    if derivation.winning_priority != previous.derivation.winning_priority:
        return True
    reference_trigger = previous_trigger if previous_trigger is not None else previous.trigger
    if trigger is not reference_trigger:
        return True
    if abs(outputs.cmd_wallbox_w - previous.outputs.cmd_wallbox_w) > 10.0:
        return True
    if abs(outputs.cmd_battery_w - previous.outputs.cmd_battery_w) > 10.0:
        return True
    if outputs.cmd_heatpump_sg_ready is not previous.outputs.cmd_heatpump_sg_ready:
        return True
    return seconds_since_last_log is not None and seconds_since_last_log >= heartbeat_s


class ControlScheduler:
    """Orchestriert MPC- und Regel-Loop inkl. Persistenz und Aktor-Publikation."""

    def __init__(
        self,
        config: AppConfig,
        state: LiveState,
        jsonl_logger: JsonlLogger,
        sqlite_store: SqliteAuditStore,
        verification_tracker: VerificationTracker,
        emhass_client: EmhassClient,
        clock: Clock | None = None,
        *,
        device_registry: DeviceRegistry | None = None,
        ha_client: HaCoreClient | None = None,
        forecast_manager: ForecastManager | None = None,
        market_client: MarketDataClient | None = None,
        forecast_ml: ForecastMLManager | None = None,
    ) -> None:
        self._config = config
        self._state = state
        self._jsonl = jsonl_logger
        self._sqlite = sqlite_store
        self._tracker = verification_tracker
        self._emhass = emhass_client
        self._forecast_manager = forecast_manager
        self._market_client = market_client
        self._forecast_ml = forecast_ml
        self._clock: Clock = clock if clock is not None else RealClock()
        self._publisher = ActuatorPublisher(config.mqtt_topic_prefix)
        self._device_registry = device_registry
        self._dispatcher: DeviceCommandDispatcher | None = (
            DeviceCommandDispatcher(config, device_registry, ha_client=ha_client)
            if device_registry is not None
            else None
        )
        self._mqtt: aiomqtt.Client | None = None
        self._emhass_result: EmhassResult | None = None
        self._emhass_time_utc: datetime | None = None
        self._last_logged: DecisionTraceRecord | None = None
        self._last_raw_trigger: TriggerReason | None = None
        self._last_log_monotonic_ns: int | None = None
        self._decision_seq = 0
        self._mpc_pending = False
        self.last_outputs: ControlOutputs | None = None

    def attach_mqtt(self, client: aiomqtt.Client) -> None:
        self._mqtt = client
        if self._dispatcher is not None:
            self._dispatcher.attach_mqtt(client)

    @property
    def last_decision(self) -> DecisionTraceRecord | None:
        """Letzte tatsächlich geloggte Entscheidung (für GET /api/dashboard)."""
        return self._last_logged

    @property
    def live_state(self) -> LiveState:
        """Aktueller Live-State (für GET /api/dashboard)."""
        return self._state

    def set_operating_mode(self, mode: OperatingMode) -> None:
        """Synchronisiert LiveState, Scheduler-Config und EmhassClient."""
        self._state.operating_mode = mode
        self._config.operating_mode = mode
        self._emhass.set_operating_mode(mode)
        self._schedule_state_publish()

    def set_dry_run(self, dry_run: bool) -> None:
        """Synchronisiert LiveState, Scheduler-Config und EmhassClient."""
        self._state.dry_run = dry_run
        self._config.dry_run = dry_run
        self._emhass.set_dry_run(dry_run)
        self._schedule_state_publish()

    def set_wallbox_mode(self, mode: WallboxChargeMode) -> None:
        """Setzt den bidirektionalen Wallbox-Lademodus und publiziert den Zustand."""
        self._state.wallbox_mode = mode
        self._schedule_state_publish()

    def set_battery_mode(self, mode: BatteryControlMode) -> None:
        """Setzt den bidirektionalen Speicher-Modus und publiziert den Zustand."""
        self._state.battery_mode = mode
        self._schedule_state_publish()

    def set_heatpump_mode(self, mode: HeatpumpControlMode) -> None:
        """Setzt den bidirektionalen Wärmepumpen-Modus und publiziert den Zustand."""
        self._state.heatpump_mode = mode
        self._schedule_state_publish()

    def set_ev_target_soc(self, soc_pct: float) -> None:
        """Setzt den E-Auto-Ziel-SoC und publiziert den Zustand."""
        self._state.ev_target_soc_pct = soc_pct
        self._config.ev_target_soc_pct = soc_pct
        self._schedule_state_publish()

    def _schedule_state_publish(self) -> None:
        if self._mqtt is None:
            return
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(
                publish_control_states(self._mqtt, self._config.mqtt_topic_prefix, self._state)
            )
        except RuntimeError:
            pass

    async def mpc_cycle(self) -> None:
        """Ein 15-min-MPC-Lauf; Fehler werden geloggt und führen zu Prio 4."""
        inputs = self._state.inputs
        if inputs is None:
            return
        aggregated_load_w: list[float] | None = None
        if self._forecast_manager is not None:
            try:
                report = await self._forecast_manager.refresh()
                candidate = report.aggregated_uncontrollable_w
                if candidate and any(value > 0.0 for value in candidate):
                    aggregated_load_w = candidate
            except Exception as exc:  # noqa: BLE001 - Prognosefehler -> Fallback-Last
                logger.error("Forecast refresh before MPC failed: %s", exc)
        # Marktdaten (kein HTTP im MPC-Pfad) in LiveState und EMHASS-Vektor übernehmen.
        market_forecast = None
        if self._market_client is not None:
            try:
                market_forecast = self._market_client.get_forecast()
                if market_forecast is not None:
                    self._state.apply_market_forecast(market_forecast)
                    inputs = self._state.inputs if self._state.inputs is not None else inputs
            except Exception as exc:  # noqa: BLE001 - Marktdatenfehler -> MQTT-Wert
                logger.error("Market forecast application failed: %s", exc)
                market_forecast = None
        pv_forecast_w = (
            self._forecast_ml.get_pv_forecast_vector()
            if self._forecast_ml is not None
            else None
        )
        try:
            if pv_forecast_w is not None:
                self._emhass_result = await self._emhass.optimize(
                    inputs,
                    aggregated_load_w=aggregated_load_w,
                    market_forecast=market_forecast,
                    pv_forecast_w=pv_forecast_w,
                )
            elif aggregated_load_w is None:
                self._emhass_result = await self._emhass.optimize(
                    inputs, market_forecast=market_forecast
                )
            else:
                self._emhass_result = await self._emhass.optimize(
                    inputs, aggregated_load_w, market_forecast
                )
        except Exception as exc:  # noqa: BLE001 - jede Exception -> Prio-4-Fallback
            logger.error("EMHASS MPC cycle failed, falling back to Prio 4: %s", exc)
            self._emhass_result = None
        if self._forecast_manager is not None:
            self._forecast_manager.set_emhass_result(self._emhass_result)
        self._emhass_time_utc = self._clock.now_utc()
        self._mpc_pending = True

    async def control_cycle(
        self, now_monotonic_ns: int | None = None
    ) -> DecisionTraceRecord | None:
        """Ein 1-Hz-Regelzyklus; gibt den geloggten Record zurück (sonst None)."""
        inputs = self._state.inputs
        if inputs is None:
            return None
        now_ns = now_monotonic_ns if now_monotonic_ns is not None else time.monotonic_ns()
        cycle_start_real_ns = time.monotonic_ns()
        effective_config = self._config.model_copy(
            update={
                "operating_mode": self._state.operating_mode,
                "dry_run": self._state.dry_run,
                "ev_target_soc_pct": self._state.ev_target_soc_pct,
            }
        )
        effective_inputs = inputs
        wb_mode = self._state.wallbox_mode
        if wb_mode == WallboxChargeMode.PAUSE:
            effective_inputs = inputs.model_copy(update={"ev_connected": False})
        elif wb_mode == WallboxChargeMode.NOW and inputs.ev_connected:
            effective_config = effective_config.model_copy(update={"ev_target_soc_pct": 100.0})
            effective_inputs = inputs.model_copy(update={"ev_departure_in_min": 15.0})
        elif wb_mode == WallboxChargeMode.PV_ONLY and inputs.ev_connected:
            surplus_w = max(0.0, inputs.p_pv_w - inputs.p_house_base_w)
            if surplus_w < effective_config.wallbox_min_power_w:
                effective_inputs = inputs.model_copy(update={"ev_connected": False})
            else:
                effective_config = effective_config.model_copy(
                    update={
                        "wallbox_max_power_w": min(
                            effective_config.wallbox_max_power_w, surplus_w
                        )
                    }
                )
        effective_emhass = self._emhass_result
        setpoint_age_s = (
            (self._clock.now_utc() - self._emhass_time_utc).total_seconds()
            if self._emhass_time_utc is not None
            else None
        )

        bat_mode = self._state.battery_mode
        if bat_mode == BatteryControlMode.HOLD:
            effective_config = effective_config.model_copy(
                update={"battery_max_discharge_w": 0.0}
            )
        elif bat_mode == BatteryControlMode.CHARGE:
            effective_config = effective_config.model_copy(
                update={"battery_max_discharge_w": 0.0}
            )
            base_sp = (
                effective_emhass.setpoints
                if effective_emhass is not None and effective_emhass.setpoints is not None
                else ProposedSetpoints(wallbox_w=0.0, battery_w=0.0, heatpump_w=0.0)
            )
            effective_emhass = EmhassResult(
                status="ok",
                solve_ms=0,
                setpoints=base_sp.model_copy(
                    update={"battery_w": effective_config.battery_max_charge_w}
                ),
                runtimeparams_hash="battery_charge_override",
            )
            setpoint_age_s = 0.0

        hp_mode = self._state.heatpump_mode
        if hp_mode == HeatpumpControlMode.BOOST:
            effective_inputs = effective_inputs.model_copy(
                update={"t_buffer_c": effective_config.heatpump_temp_min_c - 1.0}
            )
        elif hp_mode == HeatpumpControlMode.ECO:
            effective_inputs = effective_inputs.model_copy(
                update={"t_buffer_c": effective_config.heatpump_temp_max_c}
            )

        reg_devices = (
            await self._device_registry.list_devices()
            if self._device_registry is not None
            else None
        )
        outputs, derivation, trigger = evaluate_cascade(
            effective_inputs,
            effective_config,
            effective_emhass,
            setpoint_age_s,
            devices=reg_devices,
        )
        self.last_outputs = outputs

        is_mpc_cycle = self._mpc_pending
        self._mpc_pending = False
        seconds_since_last_log = (
            (now_ns - self._last_log_monotonic_ns) / 1e9
            if self._last_log_monotonic_ns is not None
            else None
        )
        if not should_log_decision(
            self._last_logged,
            outputs,
            derivation,
            trigger,
            is_mpc_cycle,
            seconds_since_last_log,
            effective_config.audit_heartbeat_s,
            previous_trigger=self._last_raw_trigger,
        ):
            await self._publish_outputs(outputs, effective_config.dry_run)
            await self._dispatch_registry(
                outputs, inputs, effective_config, effective_config.dry_run
            )
            return None

        # Fix K4: Heartbeat-only-Logs (keine Zustands-, Regel- oder Sollwertänderung)
        # erhalten deterministisch PERIODIC_1HZ; reine Sollwertänderungen ohne
        # Ereignis-Trigger werden SETPOINT_CHANGE.
        raw_trigger = trigger
        change_detected = (
            self._last_logged is None
            or derivation.winning_priority != self._last_logged.derivation.winning_priority
            or trigger is not self._last_raw_trigger
            or outputs != self._last_logged.outputs
        )
        if not is_mpc_cycle and self._last_logged is not None and not change_detected:
            trigger = TriggerReason.PERIODIC_1HZ
        elif (
            not is_mpc_cycle
            and trigger is TriggerReason.PERIODIC_1HZ
            and self._last_logged is not None
            and outputs != self._last_logged.outputs
        ):
            trigger = TriggerReason.SETPOINT_CHANGE

        record = self._build_record(inputs, effective_config, trigger, derivation, outputs)
        decision_monotonic_ns = now_ns
        await self._jsonl.append(record)
        await self._sqlite.insert_decision(record)
        await self._publish_outputs(outputs, effective_config.dry_run)
        await self._dispatch_registry(outputs, inputs, effective_config, effective_config.dry_run)
        if self._mqtt is not None:
            await self._publisher.publish_status(self._mqtt, record)
        # Latenz konsistent zur Zyklus-Zeitbasis (virtuell im HIL, real in Produktion).
        dispatch_monotonic_ns = now_ns + (time.monotonic_ns() - cycle_start_real_ns)

        # Fix K4: Verifikation NUR für tatsächlich geloggte Entscheidungen.
        self._tracker.schedule_verification(
            record,
            decision_monotonic_ns,
            dispatch_monotonic_ns,
            state_provider=self._current_inputs,
        )
        self._last_logged = record
        self._last_raw_trigger = raw_trigger
        self._last_log_monotonic_ns = now_ns
        return record

    def _current_inputs(self) -> SystemInputs:
        inputs = self._state.inputs
        if inputs is None:
            raise RuntimeError("LiveState has no inputs snapshot")
        return inputs

    def _build_record(
        self,
        inputs: SystemInputs,
        config: AppConfig,
        trigger: TriggerReason,
        derivation: DecisionDerivation,
        outputs: ControlOutputs,
    ) -> DecisionTraceRecord:
        self._decision_seq += 1
        now: datetime = self._clock.now_utc()
        decision_id = now.strftime("%Y-%m-%dT%H:%M:%SZ") + f"_{self._decision_seq:04d}"
        return DecisionTraceRecord(
            decision_id=decision_id,
            timestamp_utc=format_utc_ms(now),
            mode=config.operating_mode,
            dry_run=config.dry_run,
            trigger=trigger,
            inputs=inputs,
            derivation=derivation,
            outputs=outputs,
        )

    async def _publish_outputs(self, outputs: ControlOutputs, dry_run: bool) -> None:
        if self._mqtt is not None:
            await self._publisher.publish_outputs(self._mqtt, outputs, dry_run)

    async def _dispatch_registry(
        self,
        outputs: ControlOutputs,
        inputs: SystemInputs,
        config: AppConfig,
        dry_run: bool,
    ) -> None:
        if self._dispatcher is not None:
            await self._dispatcher.dispatch_cascade(outputs, inputs, config, dry_run=dry_run)

    async def run(self) -> None:
        """Startet MPC-Loop (15 min), Real-Time-Loop (1 Hz) und Markt-Loop."""
        tasks = [self._run_mpc_loop(), self._run_control_loop()]
        if self._market_client is not None and self._config.tariff_source != "mqtt_only":
            tasks.append(self._run_market_loop())
        await asyncio.gather(*tasks)

    async def _run_market_loop(self) -> None:
        """Aktualisiert den Marktprognose-Cache periodisch (docs/09 §6.3)."""
        assert self._market_client is not None
        try:
            await self._market_client.refresh(force=True)
        except Exception as exc:  # noqa: BLE001 - Startfehler loggen, Loop bleibt aktiv
            logger.error("Initial market refresh failed: %s", exc)
        while True:
            await self._clock.sleep(self._config.market_refresh_interval_s)
            try:
                await self._market_client.refresh(force=False)
            except Exception as exc:  # noqa: BLE001 - Refreshfehler loggen, Loop bleibt aktiv
                logger.error("Market refresh failed: %s", exc)

    async def _run_mpc_loop(self) -> None:
        while True:
            await self.mpc_cycle()
            await self._clock.sleep(self._config.mpc_interval_s)

    async def _run_control_loop(self) -> None:
        while True:
            try:
                await self.control_cycle()
            except Exception as exc:  # noqa: BLE001 - Fehler loggen, Loop bleibt deterministisch
                logger.error("Control cycle failed: %s", exc)
            await self._clock.sleep(self._config.control_loop_interval_s)
