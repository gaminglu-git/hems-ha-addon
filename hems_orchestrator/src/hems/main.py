"""Asyncio Orchestrator Entrypoint & Lifecycle (docs/00 Dateibaum).

Verdrahtet Konfiguration, Audit-Logging, MQTT-Ingestion, EMHASS-MPC und die
1-Hz-Prioritätskaskade. Fail-Safe: dry_run=True ist der Standard (Shadow-Mode).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import aiomqtt
import uvicorn

from hems.config import load_config
from hems.control.device_registry import DeviceRegistry
from hems.control.scheduler import ControlScheduler
from hems.forecast.appliance_forecaster import ForecastManager
from hems.forecast_ml.manager import ForecastMLManager
from hems.hil.mqtt_simulator import run_from_app_config as run_plant_simulator
from hems.io.emhass_client import EmhassClient
from hems.io.ha_core_client import HaCoreClient
from hems.io.ha_telemetry import HaTelemetryBridge
from hems.io.market_client import MarketDataClient
from hems.io.mqtt_client import LiveState, resolve_mqtt_credentials, run_ingestion
from hems.io.weather_client import OpenMeteoWeatherClient
from hems.logging.jsonl_logger import JsonlLogger
from hems.logging.sqlite_store import SqliteAuditStore
from hems.logging.verification import VerificationTracker
from hems.web.app import create_app

logger = logging.getLogger(__name__)


async def async_main() -> None:
    config = load_config()
    logging.basicConfig(level=config.log_level)
    logger.info(
        "HEMS orchestrator starting (mode=%s, dry_run=%s)",
        config.operating_mode.value,
        config.dry_run,
    )

    state = LiveState(config)
    jsonl_logger = JsonlLogger.from_config(config)
    sqlite_store = SqliteAuditStore.from_config(config)
    await sqlite_store.initialize()
    tracker = VerificationTracker(config, jsonl_logger, sqlite_store)
    emhass_client = EmhassClient(config)
    ha_client = HaCoreClient(config)
    registry = DeviceRegistry(config)
    await registry.initialize()
    imported = await registry.sync_washdata_devices(await ha_client.get_states())
    if imported:
        logger.info("Imported %d WashData device(s) into registry", len(imported))
    forecast_manager = ForecastManager(
        config, registry, ha_client, sqlite_store, live_state=state
    )
    registry.set_change_callback(forecast_manager.refresh)
    await forecast_manager.refresh()
    market_client = MarketDataClient(config, ha_client=ha_client)
    telemetry_bridge = HaTelemetryBridge(config, state, ha_client, registry)
    forecast_ml = ForecastMLManager(
        config, ha_client=ha_client, weather_client=OpenMeteoWeatherClient()
    )
    scheduler = ControlScheduler(
        config,
        state,
        jsonl_logger,
        sqlite_store,
        tracker,
        emhass_client,
        device_registry=registry,
        ha_client=ha_client,
        forecast_manager=forecast_manager,
        market_client=market_client,
        forecast_ml=forecast_ml,
    )
    app = create_app(
        config,
        scheduler,
        registry,
        ha_client,
        sqlite_store,
        forecast_manager,
        forecast_ml=forecast_ml,
    )
    web_server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="0.0.0.0",
            port=config.ingress_port,
            log_level=config.log_level.lower(),
            access_log=False,
        )
    )

    credentials = await resolve_mqtt_credentials(config)
    try:
        async with aiomqtt.Client(
            hostname=credentials.host,
            port=credentials.port,
            username=credentials.username or None,
            password=credentials.password or None,
        ) as client:
            scheduler.attach_mqtt(client)
            forecast_ml.attach_mqtt(client)
            await forecast_ml.startup()  # sofortiger erster Lauf (nur wenn aktiv)
            await forecast_ml.run()  # Hintergrund-Tasks (nur wenn aktiv)
            web_task = asyncio.create_task(web_server.serve())
            tasks: list[asyncio.Future[Any] | asyncio.Task[Any]] = [
                run_ingestion(client, state, config, scheduler),
                telemetry_bridge.run(),
                scheduler.run(),
                forecast_manager.run_background(),
                forecast_manager.run_retrain_loop(),
                web_task,
            ]
            if config.simulation_mode:
                logger.info("Simulation mode enabled: starting closed-loop MQTT plant simulator")
                tasks.append(asyncio.create_task(run_plant_simulator(config)))
            try:
                await asyncio.gather(*tasks)
            finally:
                web_server.should_exit = True
                try:
                    await asyncio.wait_for(web_task, timeout=5.0)
                except (TimeoutError, asyncio.CancelledError):
                    web_task.cancel()
                await forecast_ml.shutdown()
    finally:
        await sqlite_store.close()


def main() -> None:
    try:
        asyncio.run(async_main())
    except KeyboardInterrupt:
        logger.info("HEMS orchestrator stopped by user")


if __name__ == "__main__":
    main()
