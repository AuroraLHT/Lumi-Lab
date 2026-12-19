"""The experiment node: drives a PLD growth end to end.

    python -m nodes.experiment                       # drives the chamber through pld-service
    python -m nodes.experiment --use-legacy-mi-mode  # ... through PLD Controller's MI mode

A consumer, not an instrument, like storage -- it needs clients on the chamber,
RHEED, and storage exchanges, and asks the monitor whether they exist before
promising to drive anything.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from pathlib import Path

from aio_pika import ExchangeType

from lumi.config import settings
from lumi.contracts.chamber import CHAMBER
from lumi.contracts.experiment import EXPERIMENT
from lumi.contracts.rheed import RHEED
from lumi.contracts.storage import STORAGE_NODE
from lumi.contracts.system import SYSTEM
from lumi.experiment.db import GrowthDB
from lumi.experiment.files import MeasurementFileStore
from lumi.experiment.handlers import SNAPSHOT_MAX_BYTES, ExperimentHandler
from lumi.experiment.journal import StepJournal
from lumi.experiment.manager import ExperimentBounds, PLDChamberConfiguration
from lumi.experiment.chamber import MiChamber, PldChamber
from lumi.experiment.mi import MiCommandRunner
from lumi.experiment.rheed_gun import RheedGunSettings
from lumi.generated.clients.chamber import (
    ChamberPldClient,
    ChamberCameraClient,
    ChamberConfigClient,
    ChamberFiducialClient,
    ChamberLogClient,
    ChamberMiModeClient,
)
from lumi.generated.clients.rheed import RheedCameraClient, RheedIntegratorClient, RheedStftClient
from lumi.generated.clients.storage import StorageStorageClient
from lumi.generated.clients.system import SystemRegistryClient
from lumi.node import EquipmentNode

log = logging.getLogger(__name__)


def _pld_config() -> PLDChamberConfiguration:
    cfg = settings.experiment.pld_config
    return PLDChamberConfiguration(
        center_mask_pos=cfg.center_mask_pos,
        center_rheed_pos=cfg.center_rheed_pos,
        plumb_center=cfg.plumb_center,
        target_to_mask_distance=cfg.target_to_mask_distance,
        mask_to_sample_distance=cfg.mask_to_sample_distance,
        rheed_limit=tuple(cfg.rheed_limit),
        mask_block_position=cfg.mask_block_position,
    )


def _bounds() -> ExperimentBounds:
    b = settings.experiment.bounds
    if b.get("warm_up_current") is None:
        raise RuntimeError(
            "cfg/settings.toml [experiment.bounds] is missing warm_up_current (the heating "
            "current the warm-up from cold raises to; it replaces PLDconfig's LDmin). Copy it "
            "from cfg/settings.example.toml."
        )
    return ExperimentBounds(
        mask_travel_max=b.mask_travel_max,
        temperature_min=b.temperature_min,
        temperature_max=b.temperature_max,
        temperature_pid_engage_threshold=b.temperature_pid_engage_threshold,
        warm_up_current=b.warm_up_current,
        warm_up_step=b.warm_up_step,
        warm_up_current_ramp_rate=b.warm_up_current_ramp_rate,
        warm_up_wait_interval=b.warm_up_wait_interval,
        warm_up_max_waittime=b.warm_up_max_waittime,
        motor_ready_timeout=b.get("motor_ready_timeout", 60.0),
        heating_laser_off_max_temperature=b.get("heating_laser_off_max_temperature", 165.0),
    )


def _rheed_gun() -> RheedGunSettings:
    """[experiment.rheed]; a key left out keeps RheedGunSettings' default."""
    return RheedGunSettings.from_settings(dict(settings.experiment.get("rheed", {}) or {}))


async def main(args: argparse.Namespace) -> None:
    node = EquipmentNode(
        EXPERIMENT,
        amqp_url=f"amqp://{args.user}:{args.password}@{args.host}/",
        instance_id=args.instance,
    )

    growth_db = GrowthDB(args.db_path or settings.experiment.growth_db_path)
    await growth_db.connect()
    await growth_db.create_database()
    interrupted = await growth_db.interrupt_running_growths()
    if interrupted:
        log.warning("%d growth(s) were open when the node last stopped: marked interrupted", interrupted)

    # The handler needs clients, and the clients need the node's channel, so it is
    # mounted with empty sources and filled in once the node is connected -- same
    # two-step wiring nodes/storage.py uses.
    # Measurement attachments sit beside growth.db unless settings put them elsewhere:
    # the index and the bytes are one record.
    files_root = settings.experiment.get("measurement_files_path") or str(
        Path(growth_db.db_path).parent / "measurement_files")
    if settings.experiment.get("pressure_by_hand") is None:
        raise RuntimeError(
            "cfg/settings.toml [experiment] is missing pressure_by_hand (true on the real "
            "chamber under --use-legacy-mi-mode: set_pressure_setpoint asks a person; pld-service "
            "sets it itself). Copy it from cfg/settings.example.toml."
        )
    handler = ExperimentHandler(
        sources={}, growth_db=growth_db, pld_config=_pld_config(), bounds=_bounds(),
        rheed_gun=_rheed_gun(),
        target_mapper=dict(settings.experiment.target_mapper), registry_client=None,
        file_store=MeasurementFileStore(
            files_root,
            max_bytes=int(settings.experiment.get("measurement_file_max_bytes", 15 * 1024 * 1024)),
        ),
        snapshot_store=MeasurementFileStore(
            settings.experiment.get("snapshots_path") or str(Path(growth_db.db_path).parent / "snapshots"),
            max_bytes=int(settings.experiment.get("snapshot_max_bytes", SNAPSHOT_MAX_BYTES)),
            limit_setting="experiment.snapshot_max_bytes",
        ),
        maintenance_store=MeasurementFileStore(
            settings.experiment.get("maintenance_files_path")
            or str(Path(growth_db.db_path).parent / "maintenance_files"),
            max_bytes=int(settings.experiment.get("maintenance_file_max_bytes", 15 * 1024 * 1024)),
            limit_setting="experiment.maintenance_file_max_bytes",
        ),
        pressure_by_hand=bool(settings.experiment.pressure_by_hand),
    )
    await handler.load_calibration()

    # The step journal has to exist before node.start(), which is where the capability
    # servers are built and where each one picks up its handler's journal. Opening the
    # session here is what makes "this chamber run" a thing steps can chain within.
    handler.journal = StepJournal(
        growth_db,
        node_instance=node.instance_id,
        sample_resolver=handler.current_sample_id,
    )
    await handler.journal.open_session()

    node.mount("driver", handler)
    await node.start()

    channel = node.channel
    assert channel is not None

    chamber_x = await channel.declare_exchange(
        CHAMBER.exchange, ExchangeType(CHAMBER.exchange_type), durable=True
    )
    rheed_x = await channel.declare_exchange(
        RHEED.exchange, ExchangeType(RHEED.exchange_type), durable=True
    )
    storage_x = await channel.declare_exchange(
        STORAGE_NODE.exchange, ExchangeType(STORAGE_NODE.exchange_type), durable=True
    )
    system_x = await channel.declare_exchange(
        SYSTEM.exchange, ExchangeType(SYSTEM.exchange_type), durable=True
    )

    # The chamber driver: pld-service through chamber.pld by default, PLD Controller's MI
    # mode only when asked for. The chamber node has to run the same one; the other
    # refuses every op with a message naming the flag.
    if args.use_legacy_mi_mode:
        driver_client = ChamberMiModeClient(channel, chamber_x)
        # 0 (or negative) means "no deadline": the script finishes when it finishes. See the
        # setting's comment in cfg/settings.example.toml for what that gives up.
        mi_timeout = args.mi_timeout if args.mi_timeout is not None else float(settings.experiment.mi_command_timeout)
        if mi_timeout <= 0:
            mi_timeout = None
            log.warning("MI completion waits are unbounded -- a lost update will hang the op that is waiting")
        raise_on_abort = not (args.ignore_mi_abort or bool(settings.get("experiment.mi_ignore_abort", False)))
        if not raise_on_abort:
            log.warning(
                "MI abort reports are being ignored (--ignore-mi-abort / experiment.mi_ignore_abort) -- "
                "an aborted script will not fail its op; confirm the physical result against the chamber log"
            )
        chamber_log = ChamberLogClient(channel, chamber_x)
        chamber = MiChamber(MiCommandRunner(driver_client, timeout=mi_timeout, raise_on_abort=raise_on_abort),
                            chamber_log)
        log.info("chamber driver: legacy MI mode (--use-legacy-mi-mode)")
    else:
        driver_client = ChamberPldClient(channel, chamber_x)
        chamber_log = ChamberLogClient(channel, chamber_x)
        chamber = PldChamber(driver_client)
        log.info("chamber driver: pld-service (chamber.pld)")
    sources = {
        "chamber": chamber,
        "chamber_log": chamber_log,
        "chamber_config": ChamberConfigClient(channel, chamber_x),
        "chamber_fiducial": ChamberFiducialClient(channel, chamber_x),
        "chamber_camera": ChamberCameraClient(channel, chamber_x),
        "rheed_camera": RheedCameraClient(channel, rheed_x),
        # Boxes an agent draws (add_rheed_box); the operator's are the Deck's.
        "rheed_integrator": RheedIntegratorClient(channel, rheed_x),
        "rheed_stft": RheedStftClient(channel, rheed_x),
        "storage": StorageStorageClient(channel, storage_x),
    }
    registry = SystemRegistryClient(channel, system_x)

    # The backend is not itself a CapabilityClient -- start the client it wraps.
    startable = [c for c in sources.values() if c is not chamber]
    startable.append(driver_client)
    for client in (*startable, registry):
        await client.start()

    handler.sources = sources
    handler.registry = registry
    handler.build_manager()
    # Fires made on the chamber outside Lumi's ops are on record too (a 'manual' growth).
    handler.manager.growth.start_watching()

    async def watch_deps() -> None:
        while True:
            await handler.refresh_deps()
            try:
                if await handler.sync_rheed_boxes():
                    await handler._push()
            except Exception:
                log.exception("putting the agent RHEED boxes back failed")
            await asyncio.sleep(5.0)

    deps_task = asyncio.create_task(watch_deps(), name="experiment-deps")

    async def stop_clients() -> None:
        deps_task.cancel()
        await handler.manager.growth.stop_watching()
        await handler.manager.growth.close("the experiment node stopped")
        for client in (*startable, registry):
            await client.stop()
        await handler.journal.close_session()
        await growth_db.close()

    node.on_drain(stop_clients)

    log.info("experiment node up; sources: %s", ", ".join(sources))
    try:
        await node._shutdown.wait()
    finally:
        await node.drain()


def cli() -> None:
    parser = argparse.ArgumentParser(prog="lumi-experiment", description="PLD experiment driver node")
    parser.add_argument("--host", default=settings.rabbitmq.host)
    parser.add_argument("--user", default="guest")
    parser.add_argument("--password", default="guest")
    parser.add_argument("--instance", default=None)
    parser.add_argument("--db-path", default=None,
                        help="growth database path (defaults to experiment.growth_db_path)")
    parser.add_argument("--use-legacy-mi-mode", action="store_true",
                        help="drive the chamber through PLD Controller's MI mode (chamber.mi_mode) "
                             "instead of pld-service (chamber.pld). The chamber node must run "
                             "with the same flag")
    parser.add_argument("--mi-timeout", type=float, default=None,
                        help="--use-legacy-mi-mode: seconds to wait for an MI script to "
                             "finish; 0 = wait forever (defaults to experiment.mi_command_timeout)")
    parser.add_argument("--ignore-mi-abort", action="store_true",
                        help="do not fail an op when the chamber reports its MI script "
                             "aborted -- PASCAL raises spurious aborts for scripts that "
                             "ran. Verify results against the chamber log. Defaults from "
                             "experiment.mi_ignore_abort.")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    asyncio.run(main(args))


if __name__ == "__main__":
    cli()
