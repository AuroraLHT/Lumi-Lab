"""ExperimentHandler: the wire adapter between the `experiment` contract's ops and
`lumi.experiment.manager`'s ported driving logic.

Follows storage/handlers.py's pattern: constructed with empty `sources`, wired up by
nodes/experiment.py once the node is connected (the handler needs clients, and the
clients need the node's channel). `sources` holds the generated clients this node
depends on (chamber's mi_mode/log/config, rheed's camera, storage) -- experiment is,
like storage, a *consumer* with no equipment of its own, so `deps_available` in its
state says which of those are actually up rather than failing opaquely mid-growth.

Every op method here is thin: unpack the request, call the matching manager.py
method, translate the result. The two mechanisms manager.py can't provide by itself
live here instead, because they are shared machinery across every op that needs
them, not particular to any one of them:

- Long-running ops (to_temperature, cool_down, perform_preablation,
  perform_deposition, anneal) are fired as a background task and tracked via
  `state.current_task` -- a handler method is one inline `await` on the server side
  (see CapabilityServer._handle_request), so nothing that can take minutes may sit
  inside an op and still expect the caller's RPC timeout to hold.
- Gated ops track `state.pending_confirmation`, with the `id` existing so a stale
  confirm can't resolve a gate that has since moved on.

Both are pushed on the `driver` capability's update channel via `next_update()`, so a
connected client does not have to poll state in a loop to notice a transition.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import logging
import time
import uuid
from pathlib import Path
from typing import Any

import numpy as np

from lumi.base.mq.context import current_actor, current_source
from lumi.contracts.payloads.camera import CameraConfig
from lumi.contracts.payloads.chamber import LogEntry
from lumi.contracts.payloads.common import Ack, Empty
from lumi.contracts.payloads.experiment import (
    ConfirmLaserTest,
    GrowthId,
    GrowthInfo,
    GrowthLayerInfo,
    GrowthList,
    GrowthTrainInfo,
    ListGrowths,
    RetireGrowth,
    UpdateGrowth,
    LaserTest,
    LaserTestList,
    ListLaserTests,
    ListSequences,
    GetSequence,
    SaveSequence,
    SequenceInfo,
    SequenceList,
    RunSequence,
    SequenceLayer,
    SequenceRecording,
    SequenceRef,
    SequenceRun,
    SetTargetPreablation,
    TargetPreablation,
    TargetPreablationList,
    AddMeasurement,
    CheckMiMode,
    CurrentTarget,
    MiModeStatus,
    TurnOffHeatingLaser,
    Anneal,
    AttachMeasurementFile,
    AddMaintenance,
    AttachMaintenanceFile,
    ListMaintenance,
    MaintenanceFileId,
    MaintenanceFileInfo,
    MaintenanceId,
    MaintenanceInfo,
    MaintenanceList,
    MaintenanceRef,
    RetireMaintenance,
    RetireMaintenanceFile,
    UpdateMaintenance,
    AutoAlignMaskCenter,
    BeginSetLaserPower,
    LaserPowerSet,
    CenterMaskPos,
    CheckLogging,
    ConfirmCenterMask,
    ConfirmLaserPower,
    ConfirmMaskCenter,
    ConfirmProceed,
    CoolDown,
    CurrentSubstrateResponse,
    CurrentTask,
    FinishedTask,
    EndStorage,
    ExperimentId,
    ExperimentInfo,
    ExperimentList,
    ExperimentReadout,
    ExperimentRecordId,
    FinishCurrentPixel,
    FinishExperimentRecord,
    LaserPowerResult,
    LaserSettings,
    LayerInfo,
    ListExperiments,
    ListMeasurements,
    ListQuery,
    ListRecords,
    ListSamples,
    ListSnapshots,
    ListSteps,
    ListSubstrates,
    LoggingAlive,
    LoggingStatus,
    MaskPosition,
    MeasurementFileId,
    MeasurementFileInfo,
    MeasurementId,
    MeasurementInfo,
    MeasurementList,
    MeasurementSeries,
    MfcQuery,
    MfcStatus,
    MotorFree,
    MoveMask,
    MoveTo,
    AddRheedBox,
    FinishRheedOn,
    RemoveRheedBox,
    RheedBoxInfo,
    RheedBoxResult,
    RheedGunResult,
    RheedSearch,
    RheedOn,
    RheedStandby,
    RheedStandbyInfo,
    SetStorageFrameInterval,
    PageInfo,
    PendingConfirmation,
    PendingStatus,
    PerformDeposition,
    PerformPreablation,
    PixelCheckStatus,
    PixelIndex,
    PixelMoveResult,
    PressureControlResult,
    PixelPosition,
    PressureReading,
    ProjectId,
    ProjectInfo,
    ProjectList,
    PumpStatus,
    RecordId,
    RecordInfo,
    RecordList,
    RegisterProject,
    RegisterSubstrate,
    ReopenPosition,
    ReopenResult,
    ResolvePixelCheck,
    ResumeSubstrate,
    RetireExperiment,
    RetireMeasurement,
    RetireMeasurementFile,
    RetireProject,
    RetireRecord,
    RetireSnapshot,
    RetireSubstrate,
    SampleAngle,
    SampleDetail,
    SampleId,
    SampleInfo,
    SampleList,
    SetLaserEnergy,
    SetLaserHv,
    SetMfcControl,
    SetMfcFlow,
    SetPressureControl,
    SetPressureSetpoint,
    SetRheedGain,
    SetTarget,
    SnapshotId,
    SnapshotInfo,
    SnapshotList,
    StartMiLogging,
    StartStorage,
    StepInfo,
    StepList,
    CancelTask,
    CancelTaskResult,
    StopDeposition,
    StopDepositionResult,
    StorageResult,
    SubstrateId,
    SubstrateInfo,
    SubstrateList,
    SubstrateSummary,
    TakeSnapshot,
    TargetId,
    TargetMap,
    TargetName,
    TaskAck,
    TaskEvent,
    TemperatureReading,
    ToTemperature,
    UpdateExperiment,
    UpdateMeasurement,
    UpdateProject,
    UpdateRecord,
    UpdateSample,
    UpdateSubstrate,
    ValveStatus,
)
from lumi.experiment.chamber import MiChamber, PldStopped
from lumi.experiment.rheed_gun import RheedGunSettings, emission_table
from lumi.contracts.payloads.rheed import BBox, BBoxId, RegisterBBox

#: Boxes an agent draws (add_rheed_box) take ids from here up; the Deck numbers the
#: operator's from 0, so neither overwrites the other's.
AGENT_BOX_ID_BASE = 1000
from lumi.experiment.db import GrowthDB, column as _column, to_epoch, to_iso
from lumi.experiment.files import MeasurementFileStore, guess_media_type
from lumi.experiment.journal import StepJournal
from lumi.experiment import sequence as seqlib
from lumi.experiment.manager import (
    LASER_TEST_KV, LASER_TEST_PULSES, LASER_TEST_RATE_HZ, ExperimentBounds, PLDChamberConfiguration,
    PixelExperimentManager, SequenceLost, Substrate,
)
from lumi.experiment.snapshots import decode_raw, encode_frame

log = logging.getLogger(__name__)

#: A snapshot's lossless frame. It reached this node as one bus message and goes back
#: out as one (snapshot_frame), so the broker's 16 MiB message limit is the real cap.
SNAPSHOT_MAX_BYTES = 16 * 1024 * 1024

#: What this node needs on the bus before it can drive anything. Same idiom as
#: storage's DEPENDENCIES -- "the monitor did not answer" is deliberately not the
#: same as "the source is down" (see refresh_deps()).
DEPENDENCY_EQUIPMENT = ("chamber", "rheed", "storage")


def _loads(raw) -> dict:
    """A step's params/result and a measurement's detail are stored as JSON text.
    A row written before a column existed, or by an older version, reads back as
    NULL or as something that is not an object -- neither is worth failing a
    listing over."""
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {"value": value}


def _dump_series(series: list[MeasurementSeries]) -> str | None:
    return json.dumps([s.model_dump() for s in series]) if series else None


def _load_series(raw) -> list[MeasurementSeries]:
    """Stored series back to models, skipping any that no longer validate rather than
    failing the whole measurement over one."""
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except (TypeError, ValueError):
        return []
    out = []
    for item in items if isinstance(items, list) else []:
        try:
            out.append(MeasurementSeries.model_validate(item))
        except ValueError:
            log.warning("skipping a stored measurement series that does not validate")
    return out


def _jsonable(value: Any) -> dict:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if isinstance(value, (tuple, list)):
        return {"value": list(value)}
    return {"value": value}


def _laser_settings(excimer) -> LaserSettings:
    return LaserSettings(mode=excimer.mode, hv_kv=excimer.hv, energy_mj=excimer.energy_set)


#: pld-service's per-step 'sequence' events (REA 38ca32e).
_SEQUENCE_STEP_STARTED = re.compile(r"^step (?P<step>\d+) of \d+")
_SEQUENCE_STEP_ENDED = re.compile(r"^step (?P<step>\d+)(?: \(loop (?P<loops>[^)]*)\))? (?P<outcome>done|FAILED)\b")


class ExperimentHandler:
    def __init__(
        self,
        sources: dict,
        growth_db: GrowthDB,
        pld_config: PLDChamberConfiguration,
        bounds: ExperimentBounds,
        target_mapper: dict[str, str],
        registry_client=None,
        file_store: MeasurementFileStore | None = None,
        snapshot_store: MeasurementFileStore | None = None,
        maintenance_store: MeasurementFileStore | None = None,
        pressure_by_hand: bool = True,
        rheed_gun: RheedGunSettings | None = None,
    ) -> None:
        self.sources = sources
        #: The RHEED gun's operating values (`[experiment.rheed]`).
        self.rheed_gun = rheed_gun
        #: Under legacy MI mode the real chamber's pressure is set by a person at the
        #: gauge: set_pressure_setpoint asks them (a `pressure` pending confirmation) instead of
        #: commanding the controller; the simulator sets it directly. pld-service runs
        #: the pressure control itself, so under it this is ignored.
        self.pressure_by_hand = pressure_by_hand
        self.growth_db = growth_db
        #: Measurement attachments. Beside growth.db unless the node says otherwise,
        #: since the two are one record and get backed up together.
        self.file_store = file_store or MeasurementFileStore(
            Path(growth_db.db_path).parent / "measurement_files", max_bytes=15 * 1024 * 1024,
        )
        #: Camera stills (take_snapshot), beside growth.db for the same reason.
        self.snapshot_store = snapshot_store or MeasurementFileStore(
            Path(growth_db.db_path).parent / "snapshots", max_bytes=SNAPSHOT_MAX_BYTES,
            limit_setting="experiment.snapshot_max_bytes",
        )
        #: Files attached to maintenance entries, beside growth.db likewise.
        self.maintenance_store = maintenance_store or MeasurementFileStore(
            Path(growth_db.db_path).parent / "maintenance_files", max_bytes=15 * 1024 * 1024,
            limit_setting="experiment.maintenance_file_max_bytes",
        )
        self.pld_config = pld_config
        self.bounds = bounds
        self.target_mapper = target_mapper
        self.registry = registry_client

        # Built once sources are filled in by nodes/experiment.py (mirrors
        # StorageHandler.sources being set post-connect). PixelExperimentManager's
        # primitives are a superset of SingleDepoExperimentManager's -- a
        # single-position substrate (pixel_spacing=None) drives identically through
        # to_pixel(0)/to_current_pixel, so one manager instance covers both; the
        # "single vs pixel" distinction that mattered was perform_experiment's
        # bookkeeping, which is now client-side (lumi.experiment.recipes), not here.
        self.manager: PixelExperimentManager | None = None

        self._deps: dict[str, bool] = {name: False for name in DEPENDENCY_EQUIPMENT}
        self._pending: PendingConfirmation | None = None
        #: The RHEED boxes agents drew (add_rheed_box), by bbox id.
        self._agent_boxes: dict[int, RheedBoxInfo] = {}
        self._current_task: CurrentTask | None = None
        self._last_task: FinishedTask | None = None
        # The asyncio task running `_current_task`, so stop_deposition can end it, and
        # why it was stopped once it has been.
        self._task_handle: asyncio.Task | None = None
        self._stop_reason: str | None = None
        self._finishing: set[asyncio.Task] = set()
        self._sequence_run: SequenceRun | None = None
        self._updates: asyncio.Queue[TaskEvent] = asyncio.Queue()
        # The op currently moving a motor, if any. Requests are not serialised (the
        # server dispatches each as it arrives), so without this a caller that retried
        # after a timeout would start a second carousel or stage move under the first.
        self._motion: str | None = None

        # Set by nodes/experiment.py once the growth database is open. None in tests
        # and anywhere the journal is not wanted; every call site tolerates that.
        self.journal: StepJournal | None = None

    #: Ops this handler journals itself, so MqServer's dispatch leaves them alone.
    #: These return a TaskAck immediately and finish minutes or hours later --
    #: `_start_task`'s runner is the only place that knows when they really ended.
    journals_own = frozenset({
        "to_temperature", "cool_down", "perform_preablation", "perform_deposition", "anneal",
        "auto_align_center_mask",
    })

    async def current_sample_id(self) -> int | None:
        """The sample the chamber is working on, for StepJournal.sample_resolver.

        Queried rather than cached: register/resume/finish_pixel all move the current
        position, and a cache would be one more thing to keep in step with the
        substrate. None whenever nothing is loaded, which is a normal state --
        alignment, a gas change and a warm-up are real steps that belong to the
        session and to no specimen.

        Once every position is finished there is no current position, but the
        substrate is still on the chamber: the cool-down and its snapshots belong to
        the whole substrate, its root sample (they had sample_id null in the HZO twin
        dry run).
        """
        m = self.manager
        substrate = m.current_substrate if m else None
        if substrate is None or substrate.db_id is None:
            return None
        row = await self.growth_db.find_sample(substrate.db_id, substrate.current_position_id)
        if row is None:
            row = await self.growth_db.find_sample(substrate.db_id, None)
        return row[0] if row else None

    def build_manager(self) -> None:
        """Called once `sources` is filled in."""
        # nodes/experiment.py passes the driver's backend as "chamber"; a bare MI runner
        # under "chamber_mi" (the tests' fakes) is legacy MI mode over the chamber log.
        chamber = self.sources.get("chamber") or MiChamber(self.sources["chamber_mi"], self.sources["chamber_log"])
        self.manager = PixelExperimentManager(
            chamber=chamber,
            chamber_log=self.sources["chamber_log"],
            chamber_config=self.sources["chamber_config"],
            rheed_camera=self.sources["rheed_camera"],
            storage=self.sources["storage"],
            growth_db=self.growth_db,
            pld_config=self.pld_config,
            bounds=self.bounds,
            target_mapper=self.target_mapper,
            chamber_fiducial=self.sources.get("chamber_fiducial"),
            rheed_gun=self.rheed_gun,
        )

    # --- state / updates -----------------------------------------------------

    def readout(self) -> ExperimentReadout:
        m = self.manager
        substrate = m.current_substrate if m else None
        mode = "idle"
        if substrate is not None:
            mode = "pixel" if len(substrate.positions) > 1 else "single"
        return ExperimentReadout(
            mode=mode,
            project_id=m.project_id if m else None,
            project_name=m.project_name if m else None,
            substrate_id=substrate.db_id if substrate else None,
            current_pixel_index=substrate.current_position_id if substrate else None,
            num_pixel_positions=len(substrate.positions) if substrate else None,
            is_recording=bool(m and m.recording_name),
            recording_name=m.recording_name if m else None,
            pending_confirmation=self._pending,
            current_task=self._current_task,
            last_task=self._last_task,
            deps_available=dict(self._deps),
            laser_power_set=m._laser_power_set if m else None,
            laser_power_real=m._laser_power_real if m else None,
            center_mask_pos=self.pld_config.center_mask_pos,
            sequence=self._sequence_run,
            rheed_search=self._rheed_search(),
            rheed_standby=self._rheed_standby(),
            rheed_boxes=dict(self._agent_boxes),
        )

    async def next_update(self) -> TaskEvent | None:
        try:
            return self._updates.get_nowait()
        except asyncio.QueueEmpty:
            return None

    async def _push(self, task_result: dict | None = None, finished_task: CurrentTask | None = None) -> None:
        # Always the whole picture: a client reads each event as the current gate and
        # task, so a push about one must not report the other as cleared.
        await self._updates.put(TaskEvent(
            pending_confirmation=self._pending, current_task=self._current_task,
            task_result=task_result, finished_task=finished_task,
            rheed_search=self._rheed_search(),
            rheed_standby=self._rheed_standby(),
            rheed_boxes=dict(self._agent_boxes),
        ))

    def _rheed_standby(self) -> RheedStandbyInfo | None:
        view = self.manager.rheed_gun.standby_view if self.manager is not None else None
        return RheedStandbyInfo(**view) if view is not None else None

    def _rheed_search(self) -> RheedSearch | None:
        view = self.manager.rheed_gun.search_view() if self.manager is not None else None
        return RheedSearch(**_jsonable(view)) if view is not None else None

    # --- dependency liveness ---------------------------------------------------

    async def refresh_deps(self) -> None:
        """Driven by a loop in nodes/experiment.py, same idiom as storage's."""
        up = await self._equipment_up()
        if up is None:
            return  # monitor unreachable; keep the last known picture rather than lying
        self._deps = {name: name in up for name in self._deps}

    async def _equipment_up(self) -> set[str] | None:
        if self.registry is None:
            return None
        try:
            listing = await self.registry.list_nodes()
        except Exception as exc:
            log.warning("registry unreachable: %s", exc, exc_info=True)
            return None
        return {n.equipment for n in listing.nodes if n.status == "up"}

    # --- motion: one move at a time ------------------------------------------------

    def _claim_motion(self, what: str) -> None:
        """Refuse to start a move while another is still running."""
        if self._motion is not None:
            raise RuntimeError(
                f"{self._motion} is still moving the chamber; wait for it to finish and "
                f"read the position back before {what}"
            )
        self._motion = what

    def _release_motion(self) -> None:
        self._motion = None

    @contextlib.asynccontextmanager
    async def _moving(self, what: str):
        self._claim_motion(what)
        try:
            yield
        finally:
            self._release_motion()

    async def _start_moving_task(self, kind: str, coro, detail: dict | None = None) -> TaskAck:
        """`_start_task` for a task that moves a motor: holds the motion claim until
        the task ends, so nothing else moves under a deposition or an alignment."""
        try:
            self._refuse_if_running(kind)
            self._claim_motion(kind)
        except RuntimeError:
            coro.close()
            raise

        entered = False

        async def moving():
            nonlocal entered
            entered = True
            try:
                return await coro
            finally:
                self._release_motion()

        wrapped = moving()
        try:
            ack = await self._start_task(kind, wrapped, detail)
        except BaseException:
            wrapped.close()
            coro.close()
            self._release_motion()
            raise

        def cancelled_before_start(_) -> None:
            # `moving` never ran, so neither did its finally: the claim is released here.
            if not entered:
                coro.close()
                self._release_motion()

        self._task_handle.add_done_callback(cancelled_before_start)
        return ack

    # --- long-running ops: fire-and-return, tracked via current_task -------------

    def _refuse_if_running(self, kind: str) -> None:
        running = self._current_task
        if running is not None:
            raise RuntimeError(
                f"{running.kind} (task {running.id}) is still running: wait for it to finish (state.last_task), "
                f"or end it with cancel_task, before starting {kind}")

    async def _start_task(self, kind: str, coro, detail: dict | None = None) -> TaskAck:
        """Run `coro` as the one current task. One at a time: a second start is
        refused, not run alongside, since the first would go on with nothing tracking
        it (stop_deposition and cancel_task end only `_current_task`). Replacing a
        task takes an explicit cancel_task first."""
        try:
            self._refuse_if_running(kind)
        except RuntimeError:
            coro.close()
            raise
        task_id = uuid.uuid4().hex
        started_at = time.time()
        task = CurrentTask(id=task_id, kind=kind, started_at=started_at, detail=detail or {})
        self._current_task = task
        await self._push()
        if self.manager is not None:
            await self.manager.add_recording_event(
                "task_started", kind, {"task_id": task_id, "kind": kind, "detail": _jsonable(detail or {})})

        # The journal row is opened here and closed by the runner below, so its
        # duration is the ramp's, not the ack's. `detail` is already the typed
        # request's fields and `task_result` is already the outcome -- the journal
        # stores what this method was computing and discarding anyway.
        step_id = None
        if self.journal is not None:
            step_id = await self.journal.begin(
                kind, params=detail or {}, step_uuid=task_id, started_at=started_at,
                actor=current_actor.get(),
                source=current_source.get() or "experiment.driver",
            )

        started = False
        if self.manager is not None:
            # The trains this task fires point at its journal step.
            self.manager.growth.step_id = step_id

        async def finish(task_result: dict) -> None:
            self._last_task = FinishedTask(task=task, result=task_result, finished_at=time.time())
            self._current_task = None
            self._task_handle = None
            self._stop_reason = None
            if self.journal is not None:
                await self.journal.end(
                    step_id, ok=bool(task_result.get("ok")),
                    result=task_result, error=task_result.get("error"),
                )
            await self._push(task_result=task_result, finished_task=task)
            if self.manager is not None:
                await self.manager.add_recording_event(
                    "task_finished", f"{kind}: {'ok' if task_result.get('ok') else task_result.get('error', 'failed')}",
                    {"task_id": task_id, "kind": kind, "result": task_result,
                     "duration_s": time.time() - started_at})

        def stopped() -> dict:
            reason = self._stop_reason or "the experiment node is shutting down"
            return {"ok": False, "aborted": True, "error": f"stopped by request: {reason}"}

        async def runner() -> None:
            nonlocal started
            started = True
            cancelled = None
            try:
                result = await coro
                task_result = {"ok": True, **_jsonable(result)}
            except asyncio.CancelledError as exc:
                # stop_deposition's, an abort like any other; anything else (the node
                # shutting down) is recorded and then let through.
                if self._stop_reason is None:
                    cancelled = exc
                task_result = stopped()
            except Exception as exc:
                log.exception("experiment task %s (%s) failed", kind, task_id)
                task_result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                if isinstance(exc, PldStopped):  # StopFire from the REA GUI or any client
                    task_result["aborted"] = True
                    if self._stop_reason is not None:  # ours: stop_deposition's StopFire
                        task_result["error"] = f"stopped by request: {self._stop_reason}"
            await finish(task_result)
            if cancelled is not None:
                raise cancelled

        def cancelled_before_start(_) -> None:
            # Cancelled before its first step, runner never ran: nothing would clear
            # the task, and it would refuse every task after it. Cleared here, before
            # the canceller's wait returns; the journal and the update follow.
            if not started:
                coro.close()
                result = stopped()
                # last_task with it: no poll sees the task gone and its result not yet in.
                self._last_task = FinishedTask(task=task, result=result, finished_at=time.time())
                self._current_task = self._task_handle = self._stop_reason = None
                done = asyncio.get_running_loop().create_task(finish(result))
                self._finishing.add(done)  # held until it ends: the loop keeps only weak refs
                done.add_done_callback(self._finishing.discard)

        self._task_handle = asyncio.create_task(runner(), name=f"experiment-task-{kind}")
        self._task_handle.add_done_callback(cancelled_before_start)
        return TaskAck(task_id=task_id)

    #: The tasks that fire the laser, which stop_deposition ends.
    _ABLATING = frozenset({"perform_deposition", "perform_preablation", "fire_laser_test", "run_sequence"})

    async def stop_deposition(self, req: StopDeposition) -> StopDepositionResult:
        """Stop the laser, then end a running deposition or preablation.

        StopFire goes first, so the train is over before task_result says it is. A
        waited fire it cuts short ends the task by itself; the cancel that follows ends
        one still turning the carousel. A fire that task started in between is stopped
        by a second StopFire. Nothing else is undone: the shutter, mask and target spin
        stay as they are, and logging and any recording keep running, so the record
        shows the abort.
        """
        chamber = self.manager.chamber
        if chamber.driver == "legacy-mi":
            raise RuntimeError(
                "legacy MI mode cannot stop a pulse train: press STOP on PASCAL. The "
                "deposition task ends when PASCAL reports the train over")
        task, handle = self._current_task, self._task_handle
        ending = task is not None and task.kind in self._ABLATING and handle is not None
        if ending:
            self._stop_reason = req.reason or "stop_deposition"
        laser = await chamber.stop_fire()
        if ending:
            handle.cancel()
            await asyncio.wait({handle})
            if "not firing" in laser:  # pld-service: "the laser is not firing: nothing sent"
                laser = await chamber.stop_fire()
            return StopDepositionResult(laser=laser, task_id=task.id, task_kind=task.kind)
        return StopDepositionResult(laser=laser)

    #: The tasks that drive the heater, after which cancel_task holds the LD current.
    _HEATING = frozenset({"to_temperature", "cool_down", "anneal"})

    async def cancel_task(self, req: CancelTask) -> CancelTaskResult:
        """End the running task, whatever it is, and leave the chamber steady.

        Cancelling stops this node waiting; what the chamber was doing for the task
        goes on unless stopped: an ablating task is ended as stop_deposition ends it,
        a heating one switches the PID off, leaving the LD at its present current.
        """
        chamber = self.manager.chamber
        if chamber.driver == "legacy-mi":
            raise RuntimeError(
                "legacy MI mode cannot interrupt a PASCAL command: use PASCAL's own STOP")
        task, handle = self._current_task, self._task_handle
        if task is None or handle is None or (req.task_id and req.task_id != task.id):
            return CancelTaskResult(chamber="no task running: nothing done" if task is None
                                    else f"{task.kind} {task.id} is running, not {req.task_id}: nothing done")
        reason = req.reason or "cancel_task"
        if task.kind in self._ABLATING:
            stopped = await self.stop_deposition(StopDeposition(reason=reason))
            return CancelTaskResult(task_id=task.id, task_kind=task.kind, chamber=f"laser: {stopped.laser}")
        self._stop_reason = reason
        handle.cancel()
        await asyncio.wait({handle})
        done = ""
        if task.kind in self._HEATING:
            done = await chamber.hold_current()
        return CancelTaskResult(task_id=task.id, task_kind=task.kind, chamber=done)

    async def _require_heating_laser(self, target_temperature: float | None = None) -> None:
        """The same refusal `manager.to_temperature` makes, hoisted ahead of
        `_start_task`.

        A long-running op reports failure on the update channel, not to its caller --
        `_start_task` returns a TaskAck the moment it spawns the runner. That is fine
        for a client subscribed to `driver.update`, but the MCP server exposes ops and
        nothing else: an agent has no way to read `current_task`, so a refusal raised
        inside the task is invisible to it and the ramp looks like it started. Checked
        here, it comes back as an error on the tool call itself.

        `target_temperature` mirrors `manager.to_temperature`'s sub-threshold branch:
        a setpoint below the PID-engage threshold is either an RT growth (diode
        deliberately off) or a cooldown, and neither needs the diode lit.
        """
        if (
            target_temperature is not None
            and target_temperature < self.manager.bounds.temperature_pid_engage_threshold
        ):
            return
        if not await self.manager.is_heating_laser_on():
            raise RuntimeError(
                "heating laser is off -- call initiate_heating_laser first; ramping "
                "with it off sets a setpoint no current can reach"
            )

    async def to_temperature(self, req: ToTemperature) -> TaskAck:
        self._refuse_if_running("to_temperature")  # first: a busy node is the reason to give
        await self._require_heating_laser(req.temperature)
        # Refused here, not as a failed task.
        await self.manager.check_temperature(req.temperature)
        ramp_rate = self.manager.ramp_rate_for(req.ramp_rate)
        return await self._start_task(
            "to_temperature", self.manager.to_temperature(req.temperature, ramp_rate, req.wait),
            {"temperature": req.temperature, "ramp_rate": ramp_rate, "wait": req.wait},
        )

    async def cool_down(self, req: CoolDown) -> TaskAck:
        ramp_rate = self.manager.ramp_rate_for(req.ramp_rate)
        return await self._start_task("cool_down", self.manager.cool_down(ramp_rate), {"ramp_rate": ramp_rate})

    async def _chamber_conditions(self) -> dict:
        """The chamber state a deposition is actually running at.

        Temperature and pressure are not fields of PerformDeposition -- they are set
        by earlier steps and by hand at the gauge -- so a deposition step that records
        only its request does not say what conditions the film was grown at. That is
        precisely what a GP regresses on, and relying on `finish_experiment_record` to
        supply it later means a growth that was never finalised (a dryrun, an aborted
        run) contributes nothing. Read here so the step stands on its own.
        """
        conditions: dict = {}
        try:
            conditions["temperature"] = (await self.manager.get_current_temperature())
            conditions["pressure"] = (await self.manager.get_current_pressure())[0]
        except Exception:
            log.warning("could not read chamber conditions for the journal", exc_info=True)
        return conditions

    async def _target_material(self, target_id: str) -> str | None:
        """The material in a carousel slot, resolved now rather than at read time.

        The slot-to-material map is chamber config, and it changes whenever targets
        are swapped. A step that recorded only `target_id: "C"` is therefore not a
        durable record of what was deposited -- read back after the next target
        change it names a different material. Resolving here freezes the answer into
        the journal row.
        """
        try:
            return await self.manager.get_target_name_by_id(target_id)
        except Exception:
            log.warning("could not resolve target %r to a material for the journal", target_id)
            return None

    async def perform_preablation(self, req: PerformPreablation) -> TaskAck:
        material = await self._target_material(req.target_id)
        num_pulse, frequency = await self._preablation_amount(material, req)

        async def preablate() -> None:
            await self.manager.perform_preablation(
                req.target_id, num_pulse, frequency, req.is_dryrun, req.move_mask_to_block_position)
            if not req.is_dryrun:  # the next growth record of this material says so
                self.manager.note_preablation(material, num_pulse, frequency)

        return await self._start_moving_task(
            "perform_preablation",
            preablate(),
            {
                "target_id": req.target_id, "num_pulse": num_pulse,
                "target_material": material,
                "frequency": frequency, "is_dryrun": req.is_dryrun,
                "amount_from": "target" if req.num_pulse is None else "request",
            },
        )

    async def _preablation_amount(self, material: str | None, req: PerformPreablation) -> tuple[int, float]:
        """The request's amount if it gives one (the person asked for it this time),
        otherwise the one set for the target's material, which the person was asked
        for once: some targets are damaged by extra pulses (HZO goes oxygen-deficient),
        so there is no lab-wide default to fall back on."""
        setting = await self.growth_db.get_target_preablation(material) if material else None
        if req.num_pulse is not None:
            return req.num_pulse, req.frequency or (setting["frequency"] if setting else 10.0)
        if setting is None:
            raise ValueError(
                f"no pre-ablation amount is set for target {req.target_id} ({material or 'unknown material'}): "
                "ask the person how many pulses (0 = never), then set_target_preablation")
        if setting["num_pulse"] == 0:
            raise ValueError(f"{material} is set to no pre-ablation (0 pulses): skip it")
        return setting["num_pulse"], req.frequency or setting["frequency"]

    @staticmethod
    def _target_preablation(row: dict) -> TargetPreablation:
        return TargetPreablation(
            target_material=row["target_material"], num_pulse=row["num_pulse"],
            frequency=row["frequency"], set_by=row.get("set_by"), set_at=to_epoch(row.get("set_at")))

    async def list_target_preablation(self, req: Empty) -> TargetPreablationList:
        return TargetPreablationList(
            targets=[self._target_preablation(r) for r in await self.growth_db.list_target_preablation()])

    async def set_target_preablation(self, req: SetTargetPreablation) -> TargetPreablation:
        row = await self.growth_db.set_target_preablation(
            req.target_material, req.num_pulse, req.frequency, set_by=current_actor.get())
        log.info("pre-ablation for %s set to %d pulses at %g Hz", req.target_material, req.num_pulse, req.frequency)
        return self._target_preablation(row)

    async def perform_deposition(self, req: PerformDeposition) -> TaskAck:
        return await self._start_moving_task(
            "perform_deposition",
            self.manager.perform_deposition(req.num_pulse, req.laser_repetition_rate, req.target_id, req.is_dryrun,
                                            actor=current_actor.get()),
            {
                "target_id": req.target_id, "num_pulse": req.num_pulse,
                "target_material": await self._target_material(req.target_id),
                "laser_repetition_rate": req.laser_repetition_rate,
                # A dryrun fires no laser, so the step happened but no film was
                # deposited. get_layer_stack still surfaces it (a rehearsal should not
                # vanish from the record) but tags it with this, so a caller can tell
                # a real layer from a rehearsed one.
                "is_dryrun": req.is_dryrun,
                **await self._chamber_conditions(),
            },
        )

    async def anneal(self, req: Anneal) -> TaskAck:
        await self._require_heating_laser()  # every step is a to_temperature
        await self.manager.check_temperature(*(s.temperature for s in req.steps))
        steps = [(s.temperature, self.manager.ramp_rate_for(s.ramp_rate), s.wait_time) for s in req.steps]
        return await self._start_task("anneal", self.manager.anneal(steps), {"n_steps": len(steps)})

    # --- pending-confirmation gates -----------------------------------------------

    async def _set_pending(self, kind: str, message: str) -> None:
        self._pending = PendingConfirmation(id=uuid.uuid4().hex, kind=kind, message=message, requested_at=time.time())
        await self._push()

    async def _clear_pending(self) -> None:
        self._pending = None
        await self._push()

    def _require_pending(self, kind: str) -> None:
        if self._pending is None or self._pending.kind != kind:
            raise ValueError(f"no pending {kind!r} confirmation to resolve")

    # --- bookkeeping -----------------------------------------------------------

    async def register_project(self, req: RegisterProject) -> ProjectInfo:
        project_id = await self.manager.register_project(req.project_name, req.description)
        return ProjectInfo(project_id=project_id, project_name=req.project_name)

    def _substrate_info(self, substrate: Substrate) -> SubstrateInfo:
        positions = []
        for i, p in enumerate(substrate.positions):
            positions.append(PixelPosition(
                index=i, position=p,
                mask_position=self.manager._pixel_to_mask_position(p),
                rheed_position=self.manager._pixel_to_rheed_position(p),
                accessible=p in substrate.accessible_positions,
            ))
        return SubstrateInfo(
            substrate_id=substrate.db_id or 0, substrate_uuid=substrate.uuid,
            materials=substrate.materials, orientation=substrate.orientation,
            width=substrate.width, height=substrate.height or 0.0, thickness=substrate.thickness or 0.0,
            pixel_spacing=substrate.pixel_spacing, positions=positions,
            current_pixel_index=substrate.current_position_id,
            substrate_name=substrate.name, manufacturer=substrate.manufacture,
            manufacture_date=substrate.manufacture_date, state=substrate.state,
            created_at=to_epoch(substrate.created_at),
            created_at_iso=to_iso(substrate.created_at),
        )

    async def register_substrate(self, req: RegisterSubstrate) -> SubstrateInfo:
        substrate = await self.manager.register_substrate(
            materials=req.materials, orientation=req.orientation, width=req.width,
            height=req.height, thickness=req.thickness, pixel_spacing=req.pixel_spacing,
            positions=req.positions or None, manufacturer=req.manufacturer,
            manufacture_date=req.manufacture_date, substrate_name=req.substrate_name,
        )
        return self._substrate_info(substrate)

    async def resume_substrate(self, req: ResumeSubstrate) -> SubstrateInfo:
        substrate = await self.manager.resume_substrate(req.substrate_id)
        return self._substrate_info(substrate)

    async def show_available_targets(self, req: Empty) -> TargetMap:
        return TargetMap(targets=await self.manager.show_available_targets())

    async def get_target_name_by_id(self, req: TargetId) -> TargetName:
        return TargetName(target_name=await self.manager.get_target_name_by_id(req.target_id))

    async def get_target_id_by_name(self, req: TargetName) -> TargetId:
        return TargetId(target_id=await self.manager.get_target_id_by_name(req.target_name))

    async def get_current_target(self, req: Empty) -> CurrentTarget:
        tg_no, target_id, target_name = await self.manager.get_current_target()
        return CurrentTarget(tg_no=tg_no, target_id=target_id, target_name=target_name)

    async def current_substrate(self, req: Empty) -> CurrentSubstrateResponse:
        substrate = self.manager.current_substrate
        return CurrentSubstrateResponse(substrate=self._substrate_info(substrate) if substrate else None)

    async def finish_substrate(self, req: Empty) -> Ack:
        await self.manager.finish_substrate()
        return Ack()

    async def finish_current_pixel(self, req: FinishCurrentPixel) -> Ack:
        await self.manager.finish_current_pixel()
        return Ack()

    # --- bookkeeping corrections -----------------------------------------------

    async def list_substrates(self, req: ListSubstrates) -> SubstrateList:
        filters = {"materials": req.materials}
        rows = await self.manager.list_substrates(**self._query(req, **filters))
        return SubstrateList(
            substrates=[SubstrateSummary(**row) for row in rows],
            page=await self._page("substrate", req, **filters),
        )

    async def get_substrate(self, req: SubstrateId) -> SubstrateInfo:
        row = await self._fetch("substrate", req.substrate_id)
        return self._substrate_info(await self.manager._load_substrate(row))

    async def update_substrate(self, req: UpdateSubstrate) -> SubstrateInfo:
        substrate = await self.manager.update_substrate(
            req.substrate_id,
            materials=req.materials, orientation=req.orientation, thickness=req.thickness,
            substrate_name=req.substrate_name, manufacturer=req.manufacturer,
            manufacture_date=req.manufacture_date, width=req.width, height=req.height,
            pixel_spacing=req.pixel_spacing, positions=req.positions or None,
        )
        return self._substrate_info(substrate)

    async def reopen_position(self, req: ReopenPosition) -> ReopenResult:
        index = await self.manager.reopen_position(req.index, force=req.force)
        substrate = self.manager.current_substrate
        return ReopenResult(
            index=index,
            substrate=self._substrate_info(substrate) if substrate else None,
        )

    async def retire_substrate(self, req: RetireSubstrate) -> SubstrateInfo:
        substrate = await self.manager.retire_substrate(req.substrate_id, retire=req.retire)
        return self._substrate_info(substrate)

    async def unload_substrate(self, req: Empty) -> CurrentSubstrateResponse:
        substrate = self.manager.unload_substrate()
        return CurrentSubstrateResponse(
            substrate=self._substrate_info(substrate) if substrate else None
        )

    # --- chamber reads ---------------------------------------------------------

    async def get_current_log(self, req: Empty) -> LogEntry:
        return await self.manager.get_current_log()

    async def get_current_pressure(self, req: Empty) -> PressureReading:
        pressure, gauge = await self.manager.get_current_pressure()
        return PressureReading(pressure=pressure, gauge=gauge)

    async def get_current_temperature(self, req: Empty) -> TemperatureReading:
        return TemperatureReading(temperature=await self.manager.get_current_temperature())

    async def get_valve_status(self, req: Empty) -> ValveStatus:
        return ValveStatus(valves=await self.manager.get_valve_status())

    async def get_mfc_status(self, req: MfcQuery) -> MfcStatus:
        set_flow, monitor = await self.manager.get_mfc_status(req.mfc_id)
        return MfcStatus(mfc_id=req.mfc_id, set=set_flow, monitor=monitor)

    async def get_pump_status(self, req: Empty) -> PumpStatus:
        return PumpStatus(pumps=await self.manager.get_pump_status())

    async def is_motor_free(self, req: Empty) -> MotorFree:
        return MotorFree(free=await self.manager.is_motor_free())

    async def get_current_mask_position(self, req: Empty) -> MaskPosition:
        return MaskPosition(position=await self.manager.get_current_mask_position())

    async def check_logging_alive(self, req: CheckLogging) -> LoggingAlive:
        alive, waited, last_stamp = await self.manager.check_logging_alive(req.timeout_s)
        return LoggingAlive(alive=alive, waited_s=waited, last_stamp=last_stamp)

    async def check_mi_mode(self, req: CheckMiMode) -> MiModeStatus:
        status, message = await self.manager.check_mi_mode(req.timeout_s)
        return MiModeStatus(status=status, message=message)

    # --- fast hardware control ---------------------------------------------------

    async def set_target(self, req: SetTarget) -> Ack:
        async with self._moving("set_target"):
            await self.manager.set_target(req.target_id)
        return Ack()

    async def start_mi_logging(self, req: StartMiLogging) -> LoggingStatus:
        file_name, interval_s = await self.manager.start_mi_logging(req.interval_s, req.file_name or None)
        return LoggingStatus(file_name=file_name, interval_s=interval_s)

    async def stop_mi_logging(self, req: Empty) -> Ack:
        await self.manager.stop_mi_logging()
        return Ack()

    async def move_mask_to_position(self, req: MoveMask) -> Ack:
        async with self._moving("move_mask_to_position"):
            await self.manager.move_mask_to_position(req.position, req.speed_mm_s, req.accel_mm_s_per_ms)
        return Ack()

    async def rheed_on(self, req: RheedOn) -> RheedGunResult:
        judge = req.judge or self.manager.rheed_gun.settings.filament_judge
        if self._pending is not None and judge == "person":
            raise RuntimeError(f"a {self._pending.kind!r} confirmation is open: resolve it first")
        return await self._rheed_op(self.manager.rheed_on(**req.model_dump()))

    async def rheed_emission_step_up(self, req: Empty) -> RheedGunResult:
        return await self._rheed_op(self.manager.rheed_step_up())

    async def finish_rheed_on(self, req: FinishRheedOn) -> RheedGunResult:
        return await self._rheed_op(self.manager.rheed_finish(req.filament_ma))

    async def rheed_standby(self, req: RheedStandby) -> RheedGunResult:
        return await self._rheed_op(self.manager.rheed_standby(req.filament_ma))

    async def rheed_resume(self, req: Empty) -> RheedGunResult:
        return await self._rheed_op(self.manager.rheed_resume())

    async def rheed_off(self, req: Empty) -> RheedGunResult:
        return await self._rheed_op(self.manager.rheed_off())

    async def _rheed_op(self, op) -> RheedGunResult:
        """Run a gun op, then publish where the emission search stands (`rheed_search`,
        also on a failure): only a person's search is a pending confirmation."""
        try:
            result = RheedGunResult(**_jsonable(await op))
        finally:
            search = self.manager.rheed_gun.search_view()
            if search is not None and search["judge"] == "person":
                table = emission_table(search["steps"])
                self._pending = PendingConfirmation(
                    id=self._pending.id if self._pending is not None
                    and self._pending.kind == "rheed_emission" else uuid.uuid4().hex,
                    kind="rheed_emission", requested_at=time.time(),
                    message=("RHEED emission search: say up for the next 50 mA filament step, or "
                             f"stop (at this step or an earlier one). {search['saturation']}\n{table}"))
            elif self._pending is not None and self._pending.kind == "rheed_emission":
                self._pending = None
            await self._push()
        return result

    # --- RHEED integration boxes an agent draws ------------------------------------

    async def _rheed_boxes(self, message: str, bbox_id: int | None = None) -> RheedBoxResult:
        listing = await self.sources["rheed_integrator"].bboxes()
        await self._push()  # rheed_boxes in the update channel
        return RheedBoxResult(
            message=message, bbox_id=bbox_id,
            bboxes={i: b.model_dump() for i, b in listing.bboxes.items()},
            labels={i: box.label for i, box in self._agent_boxes.items()})

    async def _register_box(self, bbox_id: int, box: RheedBoxInfo) -> None:
        bbox = BBox(x=box.x, y=box.y, width=box.width, height=box.height)
        await self.sources["rheed_integrator"].register(RegisterBBox(bbox_id=bbox_id, bbox=bbox))
        if box.stft:
            await self.sources["rheed_stft"].register(RegisterBBox(bbox_id=bbox_id, bbox=bbox))

    async def add_rheed_box(self, req: AddRheedBox) -> RheedBoxResult:
        integrator = self.sources.get("rheed_integrator")
        if integrator is None:
            raise RuntimeError("no RHEED integrator client: the experiment node runs without the rheed node")
        _, frame = await self.sources["rheed_camera"].image()
        height, width = frame.shape[:2]
        if req.x + req.width > width or req.y + req.height > height:
            raise ValueError(f"the box ({req.x}, {req.y}, {req.width} x {req.height}) runs past the "
                             f"RHEED frame, {width} x {height} px")
        existing = (await integrator.bboxes()).bboxes
        bbox_id = max([AGENT_BOX_ID_BASE - 1, *existing, *self._agent_boxes]) + 1
        box = RheedBoxInfo(label=req.label, stft=req.stft, x=req.x, y=req.y,
                           width=req.width, height=req.height)
        await self._register_box(bbox_id, box)
        self._agent_boxes[bbox_id] = box
        what = (f"RHEED box {bbox_id}{f' ({req.label})' if req.label else ''} at x {req.x}, y {req.y}, "
                f"{req.width} x {req.height} px{', with STFT' if req.stft else ''}")
        if self.manager is not None:
            await self.manager.add_recording_event(
                "rheed_box_added", what, {"bbox_id": bbox_id, **box.model_dump()})
        return await self._rheed_boxes(what, bbox_id)

    async def remove_rheed_box(self, req: RemoveRheedBox) -> RheedBoxResult:
        if req.bbox_id < AGENT_BOX_ID_BASE:
            raise ValueError(f"box {req.bbox_id} is the operator's (agent boxes are {AGENT_BOX_ID_BASE} "
                             "and up): ask them to remove it in the Deck")
        if self.manager is not None and self.manager.recording_name:
            raise RuntimeError(f"recording {self.manager.recording_name!r}: removing box "
                               f"{req.bbox_id} now would cut its trace; remove it after end_storage")
        integrator = self.sources["rheed_integrator"]
        on_integrator = req.bbox_id in (await integrator.bboxes()).bboxes
        if not on_integrator and req.bbox_id not in self._agent_boxes:
            raise KeyError(f"box {req.bbox_id} is not on the integrator")
        if on_integrator:
            if self.sources.get("rheed_stft") is not None:
                await self.sources["rheed_stft"].remove(BBoxId(bbox_id=req.bbox_id))
            await integrator.remove(BBoxId(bbox_id=req.bbox_id))
        self._agent_boxes.pop(req.bbox_id, None)
        return await self._rheed_boxes(f"RHEED box {req.bbox_id} removed", req.bbox_id)

    async def sync_rheed_boxes(self) -> list[int]:
        """Re-register the agent boxes the integrator no longer has (a rheed node
        restart drops every box): driven by the node's deps loop. Returns the ids put
        back; a box whose id now holds other geometry is left to whoever drew it."""
        integrator = self.sources.get("rheed_integrator")
        if integrator is None or not self._agent_boxes:
            return []
        try:
            existing = (await integrator.bboxes()).bboxes
        except Exception:
            return []  # the rheed node is down: try again next time
        restored = [i for i in self._agent_boxes if i not in existing]
        for bbox_id in restored:
            box = self._agent_boxes[bbox_id]
            await self._register_box(bbox_id, box)
            log.warning("RHEED box %d (%s) was gone from the integrator: registered again", bbox_id, box.label)
            if self.manager is not None:
                await self.manager.add_recording_event(
                    "rheed_box_restored", f"RHEED box {bbox_id} registered again (the rheed node "
                    "had dropped it): its trace has a gap", {"bbox_id": bbox_id, **box.model_dump()})
        return restored

    async def move_rheed_to_position(self, req: MoveTo) -> Ack:
        async with self._moving("move_rheed_to_position"):
            await self.manager.move_rheed_to_position(req.position)
        return Ack()

    async def rotate_sample_to(self, req: SampleAngle) -> Ack:
        async with self._moving("rotate_sample_to"):
            await self.manager.rotate_sample_to(req.angle)
        return Ack()

    async def rotate_sample_by(self, req: SampleAngle) -> Ack:
        async with self._moving("rotate_sample_by"):
            await self.manager.rotate_sample_by(req.angle)
        return Ack()

    async def to_pixel(self, req: PixelIndex) -> PixelMoveResult:
        async with self._moving("to_pixel"):
            result = await self.manager.to_pixel(req.index)
        if result is None:
            raise ValueError(f"pixel index {req.index} is out of range")
        mask_position, rheed_position = result
        return PixelMoveResult(index=req.index, mask_position=mask_position, rheed_position=rheed_position)

    async def to_current_pixel(self, req: Empty) -> PixelMoveResult:
        async with self._moving("to_current_pixel"):
            result = await self.manager.to_current_pixel()
        if result is None:
            raise ValueError("no current pixel to move to (no substrate registered, or positions exhausted)")
        mask_position, rheed_position = result
        return PixelMoveResult(
            index=self.manager.current_substrate.current_position_id,
            mask_position=mask_position, rheed_position=rheed_position,
        )

    async def set_mfc_flow(self, req: SetMfcFlow) -> Ack:
        await self.manager.set_mfc_flow(req.mfc_id, req.flow)
        return Ack()

    async def set_mfc_control(self, req: SetMfcControl) -> Ack:
        await self.manager.set_mfc_control(req.enabled)
        return Ack()

    async def set_pressure_setpoint(self, req: SetPressureSetpoint) -> PressureControlResult:
        if self.pressure_by_hand and self.manager.chamber.driver == "legacy-mi":
            message = f"Set the chamber pressure to {req.pressure:.3g} Torr by hand, then confirm"
            await self._set_pending("pressure", message)
            return PressureControlResult(state="unknown", setpoint=req.pressure, message=message)
        return PressureControlResult(**await self.manager.set_pressure_setpoint(
            req.pressure, wait=req.wait, tolerance=req.tolerance, wait_timeout_s=req.wait_timeout_s))

    async def set_pressure_control(self, req: SetPressureControl) -> PressureControlResult:
        return PressureControlResult(**await self.manager.set_pressure_control(req.on))

    async def initiate_heating_laser(self, req: Empty) -> Ack:
        await self.manager.initiate_heating_laser()
        return Ack()

    async def turn_off_heating_laser(self, req: TurnOffHeatingLaser) -> Ack:
        await self.manager.turn_off_heating_laser(force=req.force)
        return Ack()

    async def start_storage(self, req: StartStorage) -> StorageResult:
        result = await self.manager.start_storage(
            req.project_name, req.is_dryrun,
            save_frame=req.save_frame, save_ai=req.save_ai, save_log=req.save_log,
            save_integration=req.save_integration, force_rewrite=req.force_rewrite,
            rheed_energy_kev=req.rheed_energy_kev, note=req.note,
            operator=req.operator or current_actor.get(), frame_interval_s=req.frame_interval_s,
        )
        return StorageResult(**result)

    async def pause_storage(self, req: Empty) -> StorageResult:
        return StorageResult(**await self.manager.pause_storage())

    async def resume_storage(self, req: Empty) -> StorageResult:
        return StorageResult(**await self.manager.resume_storage())

    async def set_storage_frame_interval(self, req: SetStorageFrameInterval) -> StorageResult:
        return StorageResult(**await self.manager.set_storage_frame_interval(req.interval_s))

    async def end_storage(self, req: EndStorage) -> StorageResult:
        result = await self.manager.end_storage(req.is_dryrun)
        return StorageResult(ok=result["ok"], message=result["message"])

    async def finish_experiment_record(self, req: FinishExperimentRecord) -> ExperimentRecordId:
        experiment_id = await self.manager.finish_experiment_record(
            substrate_id=req.substrate_id, project_id=req.project_id, experiment_uuid=req.experiment_uuid,
            temperature=req.temperature, pressure=req.pressure, laser_power=req.laser_power,
            laser_repetition_rate=req.laser_repetition_rate, target_material=req.target_material,
            num_pulse=req.num_pulse, is_pixel=req.is_pixel, pixel_index=req.pixel_index,
            storage_name=req.storage_name, record_uuid=req.record_uuid,
        )
        return ExperimentRecordId(experiment_id=experiment_id)

    # --- growth.db as data: list / get / update / retire ---------------------------
    # Everything below reads and writes the database directly rather than going
    # through the manager: none of it touches the chamber, and routing record-keeping
    # through the object that owns the hardware is what made `substrates` a stack you
    # could not correct. The manager still owns the substrate ops, because those move
    # what is loaded on the chamber.

    def _query(self, req: ListQuery, **filters) -> dict:
        """A ListQuery plus this op's own filters, as kwargs for GrowthDB.list_rows."""
        return dict(
            filters=filters, since=req.since, until=req.until, limit=req.limit,
            offset=req.offset, order=req.order, search=req.search,
            include_retired=req.include_retired,
        )

    async def _page(self, table: str, req: ListQuery, **filters) -> PageInfo:
        total = await self.growth_db.count_rows(
            table, filters=filters, since=req.since, until=req.until,
            search=req.search, include_retired=req.include_retired,
        )
        return PageInfo(
            total=total, limit=req.limit, offset=req.offset,
            has_more=req.offset + req.limit < total,
        )

    async def _fetch(self, table: str, row_id: int):
        row = await self.growth_db.get_row(table, row_id)
        if row is None:
            raise ValueError(f"no {table} with id {row_id}")
        return row

    @staticmethod
    def _set_fields(req, *names) -> dict:
        """The fields a caller actually set. Every update_* payload is all-optional so
        that a request carrying one field writes one column; None means 'leave it', not
        'set it to null'."""
        return {n: getattr(req, n) for n in names if getattr(req, n) is not None}

    async def _retire(self, table: str, row_id: int, retire: bool):
        await self.growth_db.set_row_state(table, row_id, "retired" if retire else "active")
        return await self._fetch(table, row_id)

    # --- project -------------------------------------------------------------------

    @staticmethod
    def _project_info(row) -> ProjectInfo:
        at = _column(row, "project_created_at")
        return ProjectInfo(
            project_id=row["project_id"], project_name=row["project_name"],
            description=_column(row, "description"),
            created_at=to_epoch(at), created_at_iso=to_iso(at),
            state=_column(row, "state") or "active",
        )

    async def list_projects(self, req: ListQuery) -> ProjectList:
        rows = await self.growth_db.list_rows("project", **self._query(req))
        return ProjectList(
            projects=[self._project_info(r) for r in rows],
            page=await self._page("project", req),
        )

    async def get_project(self, req: ProjectId) -> ProjectInfo:
        return self._project_info(await self._fetch("project", req.project_id))

    async def update_project(self, req: UpdateProject) -> ProjectInfo:
        await self._fetch("project", req.project_id)
        fields = self._set_fields(req, "project_name", "description")
        await self.growth_db.update_row("project", req.project_id, **fields)
        return self._project_info(await self._fetch("project", req.project_id))

    async def retire_project(self, req: RetireProject) -> ProjectInfo:
        return self._project_info(await self._retire("project", req.project_id, req.retire))

    # --- experiment ----------------------------------------------------------------

    @staticmethod
    def _experiment_info(row) -> ExperimentInfo:
        at = _column(row, "experiment_created_at")
        return ExperimentInfo(
            experiment_id=row["experiment_id"], experiment_uuid=_column(row, "experiment_uuid"),
            substrate_id=_column(row, "substrate_id"), project_id=_column(row, "project_id"),
            is_pixel=bool(_column(row, "is_pixel")),
            pixel_location=_column(row, "pixel_location"),
            temperature=_column(row, "temperature"), pressure=_column(row, "pressure"),
            laser_power=_column(row, "laser_power"),
            laser_pulse_rate=_column(row, "laser_pulse_rate"),
            target_material=_column(row, "target_material"),
            num_pulse=_column(row, "num_pulse"),
            do_preablation=bool(_column(row, "do_preablation")),
            preablation_pulse=_column(row, "preablation_pulse"),
            preablation_frequency=_column(row, "preablation_frequency"),
            before_experiment_waittime=_column(row, "before_experiment_waittime"),
            after_experiment_waittime=_column(row, "after_experiment_waittime"),
            ramp_rate=_column(row, "ramp_rate"),
            pyrometer_emissivity=_column(row, "pyrometer_emissivity"),
            laser_source_energy=_column(row, "laser_source_energy"),
            laser_meter_ratio=_column(row, "laser_meter_ratio"),
            sequence_name=_column(row, "sequence_name"),
            sequence_version=_column(row, "sequence_version"),
            sequence_hash=_column(row, "sequence_hash"),
            sequence_run_id=_column(row, "sequence_run_id"),
            created_at=to_epoch(at), created_at_iso=to_iso(at),
            state=_column(row, "state") or "active",
        )

    async def list_experiments(self, req: ListExperiments) -> ExperimentList:
        filters = {"substrate_id": req.substrate_id, "project_id": req.project_id}
        rows = await self.growth_db.list_rows("experiment", **self._query(req, **filters))
        return ExperimentList(
            experiments=[self._experiment_info(r) for r in rows],
            page=await self._page("experiment", req, **filters),
        )

    async def get_experiment(self, req: ExperimentId) -> ExperimentInfo:
        return self._experiment_info(await self._fetch("experiment", req.experiment_id))

    async def update_experiment(self, req: UpdateExperiment) -> ExperimentInfo:
        await self._fetch("experiment", req.experiment_id)
        fields = self._set_fields(
            req, "project_id", "temperature", "pressure", "laser_power",
            "laser_pulse_rate", "target_material", "num_pulse", "ramp_rate", "pyrometer_emissivity",
        )
        await self.growth_db.update_row("experiment", req.experiment_id, **fields)
        return self._experiment_info(await self._fetch("experiment", req.experiment_id))

    async def retire_experiment(self, req: RetireExperiment) -> ExperimentInfo:
        row = await self._retire("experiment", req.experiment_id, req.retire)
        # Retiring a growth hands its pixel back, but only the database knows that so
        # far -- a substrate already loaded is holding the old progress in memory.
        substrate = self.manager.current_substrate if self.manager else None
        if substrate is not None and substrate.db_id == _column(row, "substrate_id"):
            substrate.restore_progress(
                await self.growth_db.get_used_pixel_indices(substrate.db_id)
            )
        return self._experiment_info(row)

    # --- growth --------------------------------------------------------------------

    @staticmethod
    def _growth_info(row, *, layers=(), trains=(), recordings=(), n_trains=None) -> GrowthInfo:
        g = dict(row)
        request = _loads(g.get("request"))
        layer_infos = [GrowthLayerInfo(**{k: v for k, v in l.items() if k in GrowthLayerInfo.model_fields},
                                       started_at_iso=to_iso(l.get("started_at"))) for l in layers]
        return GrowthInfo(
            **{k: v for k, v in g.items() if k in GrowthInfo.model_fields
               and k not in ("request", "is_dryrun", "no_sample", "layers", "trains", "recordings")
               and v is not None},
            request=request if isinstance(request, dict) else {"ops": request or []},
            is_dryrun=bool(g.get("is_dryrun")), no_sample=bool(g.get("no_sample")),
            started_at_iso=to_iso(g.get("started_at")), ended_at_iso=to_iso(g.get("ended_at")),
            total_pulses=sum(l.num_pulse for l in layer_infos),
            recordings=[r if isinstance(r, str) else r["record_name"] for r in recordings],
            layers=layer_infos,
            n_trains=len(trains) if n_trains is None else n_trains,
            trains=[GrowthTrainInfo(**{k: (bool(v) if k == "ok" else v) for k, v in t.items()
                                       if k in GrowthTrainInfo.model_fields and v is not None})
                    for t in trains],
        )

    @staticmethod
    def _maintenance_since(growth: GrowthInfo, entries) -> GrowthInfo:
        """`growth` with the maintenance entries done after it started."""
        if growth.started_at is not None:
            growth.maintenance_since = [
                MaintenanceRef(maintenance_id=m["maintenance_id"], equipment=m["equipment"],
                               kind=m["kind"], occurred_at=m["occurred_at"],
                               occurred_at_iso=to_iso(m["occurred_at"]), title=_column(m, "title"))
                for m in entries if m["occurred_at"] > growth.started_at]
        return growth

    async def _full_growth(self, growth_id: int) -> GrowthInfo:
        g = await self.growth_db.get_growth(growth_id)
        if g is None:
            raise ValueError(f"no growth with id {growth_id}")
        info = self._growth_info(g, layers=g["layers"], trains=g["trains"], recordings=g["recordings"])
        return self._maintenance_since(info, await self.growth_db.maintenance_after(info.started_at))

    async def list_growths(self, req: ListGrowths) -> GrowthList:
        filters = {"sample_id": req.sample_id, "substrate_id": req.substrate_id,
                   "project_id": req.project_id, "kind": req.kind, "run_id": req.run_id,
                   "outcome": req.outcome}
        rows = await self.growth_db.list_rows("growth", **self._query(req, **filters))
        more = await self.growth_db.growth_summaries([r["growth_id"] for r in rows])
        # The history is short (a few entries a month): one read serves the page.
        maintenance = await self.growth_db.maintenance_after(None)
        return GrowthList(
            growths=[self._maintenance_since(
                self._growth_info(r, layers=more[r["growth_id"]]["layers"],
                                  recordings=more[r["growth_id"]]["recordings"],
                                  n_trains=more[r["growth_id"]]["n_trains"]), maintenance)
                for r in rows],
            page=await self._page("growth", req, **filters),
        )

    async def get_growth(self, req: GrowthId) -> GrowthInfo:
        return await self._full_growth(req.growth_id)

    async def update_growth(self, req: UpdateGrowth) -> GrowthInfo:
        await self._fetch("growth", req.growth_id)
        fields = self._set_fields(req, "project_id", "notes", "pyrometer_emissivity")
        await self.growth_db.update_row("growth", req.growth_id, **fields)
        return await self._full_growth(req.growth_id)

    async def retire_growth(self, req: RetireGrowth) -> GrowthInfo:
        row = await self._retire("growth", req.growth_id, req.retire)
        substrate = self.manager.current_substrate if self.manager else None
        if substrate is not None and substrate.db_id == _column(row, "substrate_id"):
            substrate.restore_progress(await self.growth_db.get_used_pixel_indices(substrate.db_id))
        return await self._full_growth(req.growth_id)

    # --- record --------------------------------------------------------------------

    @staticmethod
    def _record_info(row) -> RecordInfo:
        at = _column(row, "record_created_at")
        return RecordInfo(
            record_id=row["record_id"], record_uuid=_column(row, "record_uuid"),
            experiment_id=_column(row, "experiment_id"),
            record_name=_column(row, "record_name"),
            created_at=to_epoch(at), created_at_iso=to_iso(at),
            state=_column(row, "state") or "active",
        )

    async def list_records(self, req: ListRecords) -> RecordList:
        filters = {"experiment_id": req.experiment_id}
        rows = await self.growth_db.list_rows("record", **self._query(req, **filters))
        return RecordList(
            records=[self._record_info(r) for r in rows],
            page=await self._page("record", req, **filters),
        )

    async def get_record(self, req: RecordId) -> RecordInfo:
        return self._record_info(await self._fetch("record", req.record_id))

    async def update_record(self, req: UpdateRecord) -> RecordInfo:
        await self._fetch("record", req.record_id)
        fields = self._set_fields(req, "record_name", "experiment_id")
        await self.growth_db.update_row("record", req.record_id, **fields)
        return self._record_info(await self._fetch("record", req.record_id))

    async def retire_record(self, req: RetireRecord) -> RecordInfo:
        return self._record_info(await self._retire("record", req.record_id, req.retire))

    # --- sample tracking -----------------------------------------------------------

    @staticmethod
    def _sample_info(row) -> SampleInfo:
        at = _column(row, "created_at")
        return SampleInfo(
            sample_id=row["sample_id"], sample_uuid=_column(row, "sample_uuid") or "",
            parent_sample_id=_column(row, "parent_sample_id"),
            substrate_id=row["substrate_id"], kind=_column(row, "kind") or "position",
            pixel_index=_column(row, "pixel_index"), position_mm=_column(row, "position_mm"),
            sample_name=_column(row, "sample_name"), state=_column(row, "state") or "planned",
            notes=_column(row, "notes"),
            created_at=to_epoch(at), created_at_iso=to_iso(at),
        )

    async def list_samples(self, req: ListSamples) -> SampleList:
        # No substrate_id means every substrate, not the current one: a history view's
        # "all substrates" (and a search across them) depends on it.
        filters = {"substrate_id": req.substrate_id, "kind": req.kind, "state": req.state}
        rows = await self.growth_db.list_rows("sample", **self._query(req, **filters))
        return SampleList(
            samples=[self._sample_info(r) for r in rows],
            page=await self._page("sample", req, **filters),
        )

    async def get_sample(self, req: SampleId) -> SampleDetail:
        row = await self.growth_db.get_sample(req.sample_id)
        if row is None:
            return SampleDetail(sample=None, layers=[])
        layers = await self.growth_db.get_layer_stack(req.sample_id)
        return SampleDetail(
            sample=self._sample_info(row),
            layers=[
                LayerInfo(
                    seq=l["seq"], material=l["material"], num_pulse=l["num_pulse"],
                    step_id=l["step_id"], started_at=l["started_at"],
                    started_at_iso=to_iso(l["started_at"]), is_dryrun=l["is_dryrun"],
                    growth_id=l.get("growth_id"), layer_id=l.get("layer_id"), layer_seq=l.get("layer_seq"),
                )
                for l in layers
            ],
        )

    async def update_sample(self, req: UpdateSample) -> SampleInfo:
        await self._fetch("sample", req.sample_id)
        fields = self._set_fields(req, "sample_name", "notes", "state", "position_mm")
        await self.growth_db.update_row("sample", req.sample_id, **fields)
        return self._sample_info(await self._fetch("sample", req.sample_id))

    async def sample_history(self, req: ListSteps) -> StepList:
        filters = {"sample_id": req.sample_id, "session_id": req.session_id,
                   "kind": req.kind}
        # The journal reads oldest-first unless asked otherwise: a step chain is a
        # narrative, and `order` is there for a UI that wants the tail.
        rows = await self.growth_db.list_rows(
            "step", **{**self._query(req, **filters), "order": req.order or "asc"}
        )
        return StepList(
            steps=[
                StepInfo(
                    step_id=r["step_id"], parent_step_id=_column(r, "parent_step_id"),
                    sample_id=_column(r, "sample_id"), kind=r["kind"],
                    params=_loads(_column(r, "params")), result=_loads(_column(r, "result")),
                    ok=None if _column(r, "ok") is None else bool(r["ok"]),
                    error=_column(r, "error"), actor=_column(r, "actor"),
                    source=_column(r, "source"),
                    started_at=_column(r, "started_at") or 0.0,
                    started_at_iso=to_iso(_column(r, "started_at")),
                    ended_at=_column(r, "ended_at"),
                    ended_at_iso=to_iso(_column(r, "ended_at")),
                )
                for r in rows
            ],
            page=await self._page("step", req, **filters),
        )

    async def add_measurement(self, req: AddMeasurement) -> MeasurementId:
        growth_id, layer_id = req.growth_id, req.layer_id
        if layer_id is not None and growth_id is None:
            layer = await self.growth_db.get_layer(layer_id)
            if layer is None:
                raise ValueError(f"no growth layer with id {layer_id}")
            growth_id = layer["growth_id"]
        if growth_id is None:
            # A measurement of a sample measures the film its latest growth left.
            latest = await self.growth_db.latest_growth_for_sample(req.sample_id)
            growth_id = latest["growth_id"] if latest else None
        measurement_id = await self.growth_db.add_measurement(
            req.sample_id, req.kind, value=req.value,
            detail=json.dumps(req.detail) if req.detail else None,
            series=_dump_series(req.series),
            source=req.source, step_id=req.step_id, record_id=req.record_id,
            growth_id=growth_id, layer_id=layer_id,
        )
        return MeasurementId(measurement_id=measurement_id)

    async def _measurement_infos(self, rows, *, include_series: bool = True) -> list[MeasurementInfo]:
        files = await self.growth_db.get_measurement_files([r["measurement_id"] for r in rows])
        out = []
        for row in rows:
            at = _column(row, "created_at")
            series = _load_series(_column(row, "series"))
            out.append(MeasurementInfo(
                measurement_id=row["measurement_id"], sample_id=row["sample_id"],
                kind=row["kind"], value=_column(row, "value"),
                detail=_loads(_column(row, "detail")), source=_column(row, "source"),
                series=series if include_series else [], n_series=len(series),
                growth_id=_column(row, "growth_id"), layer_id=_column(row, "layer_id"),
                files=[self._file_info(f) for f in files[row["measurement_id"]]],
                created_at=to_epoch(at), created_at_iso=to_iso(at),
                state=_column(row, "state") or "active",
                conditions=await self.growth_db.growth_conditions(row["sample_id"]),
            ))
        return out

    async def _measurement_info(self, row) -> MeasurementInfo:
        return (await self._measurement_infos([row]))[0]

    async def list_measurements(self, req: ListMeasurements) -> MeasurementList:
        # substrate_id is not a column on `measurement` -- it resolves through the
        # sample tree, so that filter stays in query_measurements and the shared
        # list/page path handles the rest.
        if req.substrate_id is not None:
            rows = await self.growth_db.query_measurements(
                sample_id=req.sample_id, kind=req.kind, substrate_id=req.substrate_id
            )
            if not req.include_retired:
                rows = [r for r in rows if (_column(r, "state") or "active") != "retired"]
            total = len(rows)  # the whole match, before this page is cut out of it
            page = rows[req.offset:req.offset + req.limit]
            return MeasurementList(
                measurements=await self._measurement_infos(page, include_series=req.include_series),
                page=PageInfo(total=total, limit=req.limit, offset=req.offset,
                              has_more=req.offset + req.limit < total),
            )
        filters = {"sample_id": req.sample_id, "kind": req.kind}
        rows = await self.growth_db.list_rows("measurement", **self._query(req, **filters))
        return MeasurementList(
            measurements=await self._measurement_infos(rows, include_series=req.include_series),
            page=await self._page("measurement", req, **filters),
        )

    async def get_measurement(self, req: MeasurementId) -> MeasurementInfo:
        return await self._measurement_info(
            await self._fetch("measurement", req.measurement_id)
        )

    async def update_measurement(self, req: UpdateMeasurement) -> MeasurementInfo:
        await self._fetch("measurement", req.measurement_id)
        fields = self._set_fields(req, "kind", "value", "source")
        if req.detail is not None:
            fields["detail"] = json.dumps(req.detail)
        if req.series is not None:
            fields["series"] = _dump_series(req.series)
        await self.growth_db.update_row("measurement", req.measurement_id, **fields)
        return await self._measurement_info(
            await self._fetch("measurement", req.measurement_id)
        )

    async def retire_measurement(self, req: RetireMeasurement) -> MeasurementInfo:
        return await self._measurement_info(
            await self._retire("measurement", req.measurement_id, req.retire)
        )

    # --- measurement files ---------------------------------------------------------

    @staticmethod
    def _file_info(row) -> MeasurementFileInfo:
        at = _column(row, "created_at")
        return MeasurementFileInfo(
            file_id=row["file_id"], measurement_id=row["measurement_id"],
            file_name=row["file_name"], media_type=_column(row, "media_type") or "application/octet-stream",
            size_bytes=row["size_bytes"], sha256=row["sha256"], role=_column(row, "role") or "raw",
            description=_column(row, "description"), meta=_loads(_column(row, "meta")),
            created_at=to_epoch(at), created_at_iso=to_iso(at),
            state=_column(row, "state") or "active",
        )

    async def _file_row(self, file_id: int):
        row = await self.growth_db.get_measurement_file(file_id)
        if row is None:
            raise ValueError(f"no measurement file with id {file_id}")
        return row

    async def attach_measurement_file(self, req: AttachMeasurementFile, data: bytes) -> MeasurementFileInfo:
        await self._fetch("measurement", req.measurement_id)
        stored = await asyncio.to_thread(self.file_store.save, bytes(data), req.file_name)
        file_id = await self.growth_db.add_measurement_file(
            req.measurement_id, file_uuid=stored.file_uuid, file_name=req.file_name,
            media_type=req.media_type or guess_media_type(req.file_name),
            size_bytes=stored.size_bytes, sha256=stored.sha256, stored_path=stored.stored_path,
            role=req.role, description=req.description,
            meta=json.dumps(req.meta) if req.meta else None,
        )
        log.info("attached %s (%d bytes) to measurement %s as file %s",
                 req.file_name, stored.size_bytes, req.measurement_id, file_id)
        return self._file_info(await self._file_row(file_id))

    async def measurement_file(self, req: MeasurementFileId) -> tuple[MeasurementFileInfo, bytes]:
        row = await self._file_row(req.file_id)
        data = await asyncio.to_thread(self.file_store.read, row["stored_path"])
        return self._file_info(row), data

    async def retire_measurement_file(self, req: RetireMeasurementFile) -> MeasurementFileInfo:
        await self._file_row(req.file_id)
        # The bytes stay on disk: retiring hides a mistaken upload, it does not destroy
        # what might turn out to be the only copy of a measurement.
        await self.growth_db.set_measurement_file_state(req.file_id, "retired" if req.retire else "active")
        return self._file_info(await self._file_row(req.file_id))

    # --- chamber maintenance history -----------------------------------------------

    @staticmethod
    def _maintenance_file_info(row) -> MaintenanceFileInfo:
        at = _column(row, "created_at")
        return MaintenanceFileInfo(
            file_id=row["file_id"], maintenance_id=row["maintenance_id"],
            file_name=row["file_name"], media_type=_column(row, "media_type") or "application/octet-stream",
            size_bytes=row["size_bytes"], sha256=row["sha256"], role=_column(row, "role") or "data",
            description=_column(row, "description"), meta=_loads(_column(row, "meta")),
            created_at=to_epoch(at), created_at_iso=to_iso(at),
            state=_column(row, "state") or "active",
        )

    async def _maintenance_infos(self, rows) -> list[MaintenanceInfo]:
        files = await self.growth_db.get_maintenance_files([r["maintenance_id"] for r in rows])
        return [MaintenanceInfo(
            maintenance_id=r["maintenance_id"], maintenance_uuid=r["maintenance_uuid"],
            equipment=r["equipment"], kind=r["kind"],
            occurred_at=r["occurred_at"], occurred_at_iso=to_iso(r["occurred_at"]),
            title=_column(r, "title"), notes=_column(r, "notes"), detail=_loads(_column(r, "detail")),
            actor=_column(r, "actor"),
            files=[self._maintenance_file_info(f) for f in files[r["maintenance_id"]]],
            created_at=r["created_at"], created_at_iso=to_iso(r["created_at"]),
            state=_column(r, "state") or "active",
        ) for r in rows]

    async def _maintenance_info(self, maintenance_id: int) -> MaintenanceInfo:
        return (await self._maintenance_infos([await self._fetch("maintenance_event", maintenance_id)]))[0]

    async def add_maintenance(self, req: AddMaintenance) -> MaintenanceInfo:
        maintenance_id = await self.growth_db.add_maintenance(
            req.equipment.strip(), req.kind.strip(), occurred_at=req.occurred_at,
            title=req.title, notes=req.notes,
            detail=json.dumps(req.detail) if req.detail else None, actor=current_actor.get(),
        )
        log.info("maintenance %s logged: %s %s", maintenance_id, req.equipment, req.kind)
        return await self._maintenance_info(maintenance_id)

    async def get_maintenance(self, req: MaintenanceId) -> MaintenanceInfo:
        return await self._maintenance_info(req.maintenance_id)

    async def list_maintenance(self, req: ListMaintenance) -> MaintenanceList:
        filters = {"equipment": req.equipment, "kind": req.kind}
        rows = await self.growth_db.list_rows("maintenance_event", **self._query(req, **filters))
        return MaintenanceList(entries=await self._maintenance_infos(rows),
                               page=await self._page("maintenance_event", req, **filters))

    async def update_maintenance(self, req: UpdateMaintenance) -> MaintenanceInfo:
        await self._fetch("maintenance_event", req.maintenance_id)
        fields = self._set_fields(req, "title", "notes", "occurred_at")
        if req.detail is not None:
            fields["detail"] = json.dumps(req.detail)
        await self.growth_db.update_row("maintenance_event", req.maintenance_id, **fields)
        return await self._maintenance_info(req.maintenance_id)

    async def retire_maintenance(self, req: RetireMaintenance) -> MaintenanceInfo:
        await self._retire("maintenance_event", req.maintenance_id, req.retire)
        return await self._maintenance_info(req.maintenance_id)

    async def _maintenance_file_row(self, file_id: int):
        row = await self.growth_db.get_maintenance_file(file_id)
        if row is None:
            raise ValueError(f"no maintenance file with id {file_id}")
        return row

    async def attach_maintenance_file(self, req: AttachMaintenanceFile, data: bytes) -> MaintenanceFileInfo:
        await self._fetch("maintenance_event", req.maintenance_id)
        stored = await asyncio.to_thread(self.maintenance_store.save, bytes(data), req.file_name)
        file_id = await self.growth_db.add_maintenance_file(
            req.maintenance_id, file_uuid=stored.file_uuid, file_name=req.file_name,
            media_type=req.media_type or guess_media_type(req.file_name),
            size_bytes=stored.size_bytes, sha256=stored.sha256, stored_path=stored.stored_path,
            role=req.role, description=req.description,
            meta=json.dumps(req.meta) if req.meta else None,
        )
        log.info("attached %s (%d bytes) to maintenance %s as file %s",
                 req.file_name, stored.size_bytes, req.maintenance_id, file_id)
        return self._maintenance_file_info(await self._maintenance_file_row(file_id))

    async def maintenance_file(self, req: MaintenanceFileId) -> tuple[MaintenanceFileInfo, bytes]:
        row = await self._maintenance_file_row(req.file_id)
        data = await asyncio.to_thread(self.maintenance_store.read, row["stored_path"])
        return self._maintenance_file_info(row), data

    async def retire_maintenance_file(self, req: RetireMaintenanceFile) -> MaintenanceFileInfo:
        await self._maintenance_file_row(req.file_id)
        await self.growth_db.set_maintenance_file_state(req.file_id, "retired" if req.retire else "active")
        return self._maintenance_file_info(await self._maintenance_file_row(req.file_id))

    # --- snapshots -----------------------------------------------------------------

    @staticmethod
    def _snapshot_info(row) -> SnapshotInfo:
        at = row["taken_at"]
        return SnapshotInfo(
            snapshot_id=row["snapshot_id"], camera=row["camera"], stage=row["stage"],
            note=row["note"], sample_id=row["sample_id"], session_id=row["session_id"],
            width=row["width"], height=row["height"], dtype=row["dtype"], channels=row["channels"],
            pixel_min=row["pixel_min"], pixel_max=row["pixel_max"],
            raw_bytes=row["raw_bytes"], jpeg_bytes=row["jpeg_bytes"],
            taken_at=to_epoch(at), taken_at_iso=to_iso(at), state=row["state"],
        )

    async def _snapshot_row(self, snapshot_id: int):
        row = await self.growth_db.get_snapshot(snapshot_id)
        if row is None:
            raise ValueError(f"no snapshot with id {snapshot_id}")
        return row

    async def take_snapshot(self, req: TakeSnapshot) -> SnapshotInfo:
        source = f"{req.camera}_camera"
        camera = self.sources.get(source)
        if camera is None:
            raise RuntimeError(f"no {req.camera} camera client on this node ({source})")
        _, frame = await camera.image()
        encoded = await asyncio.to_thread(encode_frame, frame)

        def save():
            raw = self.snapshot_store.save(encoded.raw, f"{req.stage}.npy")
            jpeg = self.snapshot_store.save(encoded.jpeg, f"{req.stage}.jpg", file_uuid=raw.file_uuid)
            return raw, jpeg

        raw, jpeg = await asyncio.to_thread(save)
        snapshot_id = await self.growth_db.add_snapshot(
            snapshot_uuid=raw.file_uuid,
            session_id=self.journal.session_id if self.journal else None,
            sample_id=await self.current_sample_id(),
            camera=req.camera, stage=req.stage, note=req.note,
            width=encoded.width, height=encoded.height, dtype=encoded.dtype, channels=encoded.channels,
            pixel_min=encoded.pixel_min, pixel_max=encoded.pixel_max,
            raw_path=raw.stored_path, raw_bytes=raw.size_bytes, raw_sha256=raw.sha256,
            jpeg_path=jpeg.stored_path, jpeg_bytes=jpeg.size_bytes,
        )
        log.info("snapshot %s: %s camera at %s", snapshot_id, req.camera, req.stage)
        return self._snapshot_info(await self._snapshot_row(snapshot_id))

    async def list_snapshots(self, req: ListSnapshots) -> SnapshotList:
        rows = await self.growth_db.list_snapshots(
            sample_id=req.sample_id, session_id=req.session_id, camera=req.camera, stage=req.stage,
            include_retired=req.include_retired, limit=req.limit,
        )
        return SnapshotList(snapshots=[self._snapshot_info(r) for r in rows])

    async def snapshot_jpeg(self, req: SnapshotId) -> tuple[SnapshotInfo, bytes]:
        row = await self._snapshot_row(req.snapshot_id)
        return self._snapshot_info(row), await asyncio.to_thread(self.snapshot_store.read, row["jpeg_path"])

    async def snapshot_frame(self, req: SnapshotId) -> tuple[SnapshotInfo, np.ndarray]:
        row = await self._snapshot_row(req.snapshot_id)
        data = await asyncio.to_thread(self.snapshot_store.read, row["raw_path"])
        return self._snapshot_info(row), decode_raw(data)

    async def retire_snapshot(self, req: RetireSnapshot) -> SnapshotInfo:
        await self._snapshot_row(req.snapshot_id)
        await self.growth_db.set_snapshot_state(req.snapshot_id, "retired" if req.retire else "active")
        return self._snapshot_info(await self._snapshot_row(req.snapshot_id))

    # --- gated: laser pulse energy --------------------------------------------------------

    async def begin_set_laser_power(self, req: BeginSetLaserPower) -> LaserPowerSet:
        async with self._moving("begin_set_laser_power"):
            already_satisfied, _ = await self.manager.begin_set_laser_power(req.laser_power, req.force)
        if not already_satisfied:
            what = f"Set the laser pulse energy to {req.laser_power:.1f} mJ and read the energy meter at the exit port"
            await self._set_pending("laser_power", what)
            return LaserPowerSet(message=f"waiting for the meter: {what}", pending=True)
        return LaserPowerSet(message=self.manager.laser_power_note)

    async def set_laser_energy(self, req: SetLaserEnergy) -> LaserSettings:
        async with self._moving("set_laser_energy"):
            return _laser_settings(await self.manager.set_laser_energy(req.mj))

    async def set_laser_hv(self, req: SetLaserHv) -> LaserSettings:
        async with self._moving("set_laser_hv"):
            return _laser_settings(await self.manager.set_laser_hv(req.kv))

    async def confirm_laser_power(self, req: ConfirmLaserPower) -> LaserPowerResult:
        self._require_pending("laser_power")
        measured = await self.manager.confirm_laser_power(req.measured_power)
        await self._clear_pending()
        return LaserPowerResult(measured_power=measured)

    # --- gated: the daily laser test -----------------------------------------------

    async def begin_laser_test(self, req: Empty) -> Ack:
        async with self._moving("begin_laser_test"):
            await self.manager.begin_laser_test()
        await self._set_pending(
            "laser_test",
            f"Daily laser test: the excimer is at {LASER_TEST_KV:g} kV (HV mode) on Clear, shutter "
            f"closed. Say yes and Lumi fires {LASER_TEST_PULSES} pulses at {LASER_TEST_RATE_HZ:g} Hz, "
            "or fire the laser yourself; then enter the energy meter's average. Read the laser's "
            "own energy display while it fires too: it is asked for if the laser does not report "
            "a measured energy")
        return Ack()

    async def fire_laser_test(self, req: Empty) -> TaskAck:
        self._require_pending("laser_test")
        # Refused here, not in the task: an excimer that is off fails the call itself.
        await self.manager.require_excimer_on("fire_laser_test")
        return await self._start_moving_task("fire_laser_test", self.manager.fire_laser_test(), {})

    async def confirm_laser_test(self, req: ConfirmLaserTest) -> LaserTest:
        self._require_pending("laser_test")
        if self._current_task is not None and self._current_task.kind == "fire_laser_test":
            raise RuntimeError("the test train is still firing: confirm once fire_laser_test has finished "
                               "(state.last_task), with the meter's average over the whole train")
        row = await self.manager.confirm_laser_test(req.meter_mj, req.source_mj, actor=current_actor.get())
        await self._clear_pending()
        return LaserTest(**row, today=True)

    async def list_laser_tests(self, req: ListLaserTests) -> LaserTestList:
        today = await self.manager.todays_laser_test()
        rows = await self.growth_db.list_laser_tests(req.limit)
        return LaserTestList(tests=[
            LaserTest(**r, today=today is not None and r["test_id"] == today["test_id"]) for r in rows])

    # --- sequences: step lists pld-service runs ------------------------------------

    #: Journal rows per run, at most: one per step, loops multiplied out, can be 1e6.
    SEQUENCE_JOURNAL_MAX = 5000

    def _sequence_info(self, row: dict, *, latest: bool, steps: bool = False) -> SequenceInfo:
        parsed = json.loads(row["steps_json"])
        vetted = seqlib.check(parsed)
        return SequenceInfo(
            sequence_id=row["sequence_id"], name=row["name"], version=row["version"],
            content_hash=row["content_hash"], description=row["description"],
            num_steps=vetted["num_steps"], num_operations=vetted["num_operations"],
            fires=vetted["fires"], sets_energy=vetted["sets_energy"],
            saved_by=row["saved_by"], saved_at=row["saved_at"],
            approved_by=row["approved_by"], approved_at=row["approved_at"],
            latest=latest, steps=parsed if steps else None)

    async def _sequence_row(self, req: SequenceRef) -> dict:
        row = await self.growth_db.get_sequence(req.name, req.version)
        if row is None:
            raise ValueError(f"no sequence {req.name!r} version {req.version}")
        if req.content_hash is not None and req.content_hash != row["content_hash"]:
            raise ValueError(
                f"{req.name!r} version {req.version} is {row['content_hash']}, not {req.content_hash}: "
                "look at it again before approving or running it")
        return row

    async def _is_latest(self, row: dict) -> bool:
        latest = await self.growth_db.get_sequence(row["name"])
        return latest is not None and latest["version"] == row["version"]

    async def save_sequence(self, req: SaveSequence) -> SequenceInfo:
        vetted = seqlib.check(req.steps)
        row = await self.growth_db.save_sequence(
            req.name, vetted["steps_json"], vetted["content_hash"], req.description, current_actor.get())
        return self._sequence_info(row, latest=True)

    async def list_sequences(self, req: ListSequences) -> SequenceList:
        rows = await self.growth_db.list_sequences(req.name)
        seen: set[str] = set()
        out = []
        for row in rows:  # by name, newest version first
            out.append(self._sequence_info(row, latest=row["name"] not in seen))
            seen.add(row["name"])
        return SequenceList(sequences=out)

    async def get_sequence(self, req: GetSequence) -> SequenceInfo:
        row = await self.growth_db.get_sequence(req.name, req.version)
        if row is None:
            raise ValueError(f"no sequence {req.name!r}" + (f" version {req.version}" if req.version else ""))
        return self._sequence_info(row, latest=await self._is_latest(row), steps=True)

    async def approve_sequence(self, req: SequenceRef) -> SequenceInfo:
        actor = current_actor.get()
        if not actor or actor.startswith("mcp:"):
            raise PermissionError(
                "a person approves a sequence, once, after reading its steps: show them "
                f"get_sequence({req.name!r}, {req.version}) and ask them to approve it in the Deck")
        row = await self._sequence_row(req)
        if row["approved_at"] is None:
            row = await self.growth_db.approve_sequence(req.name, req.version, actor)
        return self._sequence_info(row, latest=await self._is_latest(row))

    async def run_sequence(self, req: RunSequence) -> TaskAck:
        m = self.manager
        if m.chamber.driver != "pld":
            raise RuntimeError("sequences need pld-service: not under --use-legacy-mi-mode")
        row = await self._sequence_row(req)
        if row["approved_at"] is None:
            raise PermissionError(
                f"{req.name!r} version {req.version} is not approved: a person reviews it once "
                "(approve_sequence, in the Deck) before it runs")
        if seqlib.expected_materials(json.loads(row["steps_json"])):
            seqlib.check_materials(json.loads(row["steps_json"]), await m.target_names())
        seqlib.check_ramps(json.loads(row["steps_json"]), *m.ramp_limit())
        if seqlib.METER_ENERGY in row["steps_json"] and await m.todays_laser_test() is None:
            raise RuntimeError("no laser test today: run the daily test (begin_laser_test) first; "
                               "this sequence sets the energy at the meter")
        substrate = m.current_substrate
        if not req.no_sample and (substrate is None or substrate.db_id is None):
            raise RuntimeError("no substrate loaded: register_substrate or resume_substrate first, so "
                               "the layers it grows have a sample (no_sample=true for a rehearsal)")
        if not req.no_sample and req.record is not None:
            # Its recording names the project, and starting it would make that the
            # project anyway (start_storage): the growth records need it from step 1.
            if m.project_name != req.record.project_name or m.project_id is None:
                await m.register_project(req.record.project_name)
        if not req.no_sample and m.project_id is None:
            raise RuntimeError("no project: register_project first, or run it with record (its "
                               "project_name), so the run's growth records have one "
                               "(no_sample=true for a rehearsal)")
        run = SequenceRun(
            run_id=uuid.uuid4().hex, name=row["name"], version=row["version"],
            content_hash=row["content_hash"], started_at=time.time(), no_sample=req.no_sample,
            substrate_id=None if req.no_sample else substrate.db_id,
            pixel_index=None if req.no_sample else substrate.current_position_id,
            sample_name=None if req.no_sample else await m._current_sample_name())
        # Shown only once it has started: a run refused here (another still moving)
        # must not hide the one that is.
        previous, self._sequence_run = self._sequence_run, run
        try:
            return await self._start_moving_task("run_sequence", self._follow_sequence(row, run, req.record), {
                "name": row["name"], "version": row["version"], "content_hash": row["content_hash"],
                "run_id": run.run_id, "no_sample": req.no_sample, "substrate_id": run.substrate_id,
                "pixel_index": run.pixel_index, "record": req.record.model_dump() if req.record else None})
        except BaseException:
            self._sequence_run = previous
            raise

    async def _follow_sequence(self, row: dict, run: SequenceRun, record: SequenceRecording | None) -> dict:
        m = self.manager
        journaled = 0
        test = await m.todays_laser_test()
        ratio = test["ratio"] if test else None
        state = await m.chamber.state()
        tracker = seqlib.RunTracker(json.loads(row["steps_json"]), target=state.motion.target or "",
                                    shutter_away=state.sample_shutter_away)
        ref = {"name": row["name"], "version": row["version"], "content_hash": row["content_hash"],
               "run_id": run.run_id}
        storage: dict = {}
        paused_at: dict | None = None
        growth = m.growth
        #: The chamber as each fire step started, by step: the start of its train.
        fire_before: dict[int, dict] = {}

        async def journal(kind: str, params: dict, *, ok: bool = True, result: dict | None = None,
                          error: str | None = None, started_at: float | None = None) -> int | None:
            if self.journal is None:
                return None
            step_id = await self.journal.begin(kind, params=params, actor=current_actor.get(),
                                               source="experiment.driver", started_at=started_at)
            await self.journal.end(step_id, ok=ok, result=result or {}, error=error)
            return step_id

        async def record_fire(step: int, did: dict, ok: bool) -> None:
            """A fire step (or the part of one before a pause) ended: its train."""
            fired = int(did.get("pulses_fired") or 0)
            target = did.get("target")
            if did.get("deposition"):
                kind = "deposition"
            elif fired > 0 and target not in (None, "", "Clear"):
                kind = "preablation"
            else:
                return
            spec = tracker.steps[step - 1] if 1 <= step <= len(tracker.steps) else {}
            meter = tracker.meter_mj
            layer_id = await growth.sequence_fire(
                kind=kind, target_id=target, material=await self._target_material(target),
                requested=(spec.get("fire_laser") or {}).get("pulses"), fired=fired,
                rate_hz=did.get("rate_hz") or 0.0, started_at=tracker.fire_started.get(step),
                before=fire_before.pop(step, {}), meter_mj=meter,
                source_mj=meter / ratio if meter is not None and ratio else None, ok=ok)
            if layer_id is not None and kind == "deposition" and tracker.layer is not None:
                tracker.layer["layer_id"] = layer_id

        async def where() -> dict:
            s = await m.chamber.state()
            return {"target": s.motion.target, "sample_angle": s.motion.sample_angle,
                    "mask_position": s.motion.mask_position, "shutter_away": s.sample_shutter_away}

        async def close_layer(layer: dict | None) -> None:
            if layer is None or run.no_sample:
                return
            layer["target_material"] = await self._target_material(layer["target_id"])
            layer_id = layer.get("layer_id")
            stored = await self.growth_db.get_layer(layer_id) if layer_id is not None else None
            experiment_id = await m.record_sequence_layer(
                layer, sequence=ref, temperature=layer.get("temperature"), pressure=layer.get("pressure"),
                ratio=ratio, storage_name=storage.get("storage_name"), record_uuid=storage.get("record_uuid"),
                layer_id=layer_id)
            links = {"growth_id": stored["growth_id"], "layer_seq": stored["seq"]} if stored else {}
            step_id = await journal("sequence_layer", {
                **{k: ref[k] for k in ("run_id", "content_hash")}, "sequence": ref["name"],
                "version": ref["version"], "target_id": layer["target_id"],
                "target_material": layer["target_material"], "num_pulse": layer["num_pulse"],
                "laser_repetition_rate": layer["laser_repetition_rate"], "meter_mj": layer.get("meter_mj"),
                "is_dryrun": False, **links}, result={"experiment_id": experiment_id, **links},
                # When its first fire started, not now: the sample's layer list is in this order.
                started_at=layer.get("started_at"))
            if layer_id is not None and step_id is not None:
                await self.growth_db.set_layer_step(layer_id, step_id)
            run.layers.append(SequenceLayer(
                target_id=layer["target_id"], target_material=layer["target_material"],
                num_pulse=layer["num_pulse"], laser_repetition_rate=layer["laser_repetition_rate"],
                meter_mj=layer.get("meter_mj"), experiment_id=experiment_id, **links))
            await self._push()

        async def on_status(status) -> None:
            nonlocal paused_at
            fields = {k: getattr(status, k) for k in
                      ("state", "step", "steps", "label", "loops", "done", "total", "message")}
            if fields == {k: getattr(run, k) for k in fields}:
                return
            was = run.state
            for k, v in fields.items():
                setattr(run, k, v)
            # Paused, the controller may operate (pld-service's design): note what moved.
            if status.state == "paused" and was != "paused":
                paused_at = await where()
            elif was == "paused" and status.state != "paused" and paused_at is not None:
                now = await where()
                moved = {k: [paused_at[k], now[k]] for k in now if now[k] != paused_at[k]}
                if moved:
                    await journal("sequence_event", {"run_id": run.run_id, "sequence": run.name,
                                                     "version": run.version, "moved_during_pause": moved})
                    await m.add_recording_event("sequence", "moved during the pause", {"moved": moved})
                paused_at = None
            await self._push()

        async def on_event(event) -> None:
            # pld-service: "step 5 of 10 (loop 1/2): sweep out" as a step starts, "step 5
            # (loop 1/2) done: ..." or "... FAILED: ..." as it ends; and "pause asked by",
            # "paused before ...", "resumed by", "sequence finished: ...".
            nonlocal journaled
            started = _SEQUENCE_STEP_STARTED.match(event.message)
            if started:
                step = int(event.detail.get("step") or started["step"])
                spec = tracker.steps[step - 1] if 1 <= step <= len(tracker.steps) else {}
                if "fire_laser" in spec:
                    fire_before[step] = await growth.conditions()
                await close_layer(tracker.started(step, time.time()))
                return
            ended = _SEQUENCE_STEP_ENDED.match(event.message)
            params = {"run_id": run.run_id, "sequence": run.name, "version": run.version,
                      "step": int(event.detail.get("step") or (ended["step"] if ended else 0))}
            if ended is None and event.detail.get("part") == "paused":
                # A waited fire paused mid-train (REA): this part's pulses; the step's
                # final event carries the rest.
                did, closed = tracker.ended(params["step"], True, event.message, dict(event.detail))
                await record_fire(params["step"], did, True)
                await close_layer(closed)
                params.update(did)
            if ended is None:
                await m.add_recording_event("sequence", event.message, {"run_id": run.run_id})
            else:
                failed = event.detail.get("ok", "").lower() == "false" if "ok" in event.detail \
                    else ended["outcome"] == "FAILED"
                did, closed = tracker.ended(params["step"], not failed, event.message, dict(event.detail))
                await record_fire(params["step"], did, not failed)
                await close_layer(closed)
                if did.get("deposition") and tracker.layer is not None and tracker.layer.get("new"):
                    t = await m.get_current_temperature()
                    p, _ = await m.get_current_pressure()
                    tracker.layer.update(temperature=t, pressure=p, new=False)
                params.update(loops=ended["loops"] or "", **did)
            journaled += 1
            if journaled > self.SEQUENCE_JOURNAL_MAX:
                if journaled == self.SEQUENCE_JOURNAL_MAX + 1:
                    log.info("sequence %s: more than %d steps, the rest are not journaled",
                             run.name, self.SEQUENCE_JOURNAL_MAX)
                return
            failed = ended is not None and ended["outcome"] == "FAILED"
            await journal("sequence_step" if ended else "sequence_event", params, ok=not failed,
                          result={"message": event.message}, error=event.message if failed else None)

        # A sequence is a growth of its own: end the open one before the recording
        # starts, which would otherwise join it (recordings do not end a growth).
        await growth.close("a sequence started")
        if record is not None:
            started = await m.start_storage(
                record.project_name, save_frame=record.save_frame, save_ai=record.save_ai,
                save_integration=record.save_integration, note=record.note,
                operator=current_actor.get())
            if not started["ok"]:
                raise RuntimeError(f"the recording did not start: {started['message']}")
            storage.update(storage_name=started["storage_name"], record_uuid=started["record_uuid"])
            run.recording_name = started["storage_name"]
            await self._push()
        run.growth_id = await growth.begin_sequence(
            {**ref, "sequence_id": row.get("sequence_id")}, no_sample=run.no_sample,
            actor=current_actor.get(),
            request={"op": "run_sequence", **{k: ref[k] for k in ("name", "version", "content_hash")},
                     "no_sample": run.no_sample, "record": record.model_dump() if record else None})
        try:
            result = await m.run_sequence(row, on_status, on_event)
            await close_layer(tracker.finish())
            return {**result, "layers": [layer.model_dump() for layer in run.layers],
                    "recording_name": run.recording_name}
        except asyncio.CancelledError:
            run.state = "cancelled"
            raise
        except SequenceLost as exc:
            run.state, run.message = "unknown", str(exc)
            raise
        except Exception as exc:
            if run.state not in ("finished", "failed", "cancelled"):
                run.state, run.message = "failed", str(exc)
            raise
        finally:
            # What was fired was deposited, however the run ended.
            try:
                await close_layer(tracker.finish())
            except Exception:
                log.exception("sequence %s: could not record its last layer", run.name)
            outcome = {"finished": "ok", "cancelled": "cancelled"}.get(run.state, "failed")
            await growth.end_sequence(outcome, run.message or run.state)
            if record is not None:
                try:
                    await m.end_storage()
                except Exception:
                    log.exception("sequence %s: could not end its recording", run.name)
            await self._push()

    async def _sequence_control(self, what: str) -> Ack:
        chamber = self.manager.chamber
        if chamber.driver != "pld":
            raise RuntimeError("sequences need pld-service: not under --use-legacy-mi-mode")
        await getattr(chamber, f"{what}_sequence")()
        return Ack()

    async def pause_sequence(self, req: Empty) -> Ack:
        return await self._sequence_control("pause")

    async def resume_sequence(self, req: Empty) -> Ack:
        return await self._sequence_control("resume")

    async def cancel_sequence(self, req: Empty) -> Ack:
        return await self._sequence_control("cancel")

    # --- gated: mask-center calibration --------------------------------------------

    async def begin_align_center_mask(self, req: Empty) -> Ack:
        async with self._moving("begin_align_center_mask"):
            await self.manager.begin_align_center_mask()
        await self._set_pending(
            "mask_center_alignment",
            "Align the mask center to the RHEED cathode luminescence center, then confirm the position",
        )
        return Ack()

    async def confirm_center_mask(self, req: ConfirmCenterMask) -> Ack:
        self._require_pending("mask_center_alignment")
        async with self._moving("confirm_center_mask"):
            await self.manager.confirm_center_mask(req.position)
        await self._clear_pending()
        return Ack()

    async def set_center_mask_pos(self, req: CenterMaskPos) -> Ack:
        """Store a calibration without moving anything -- e.g. a report-only
        auto-align result the operator decided to keep."""
        if req.position >= self.bounds.mask_travel_max:
            raise ValueError(
                f"{req.position:.3f} mm is past the mask's travel [0, {self.bounds.mask_travel_max})"
            )
        await self.manager.set_center_mask_pos(req.position, source="set_center_mask_pos")
        return Ack()

    async def load_calibration(self) -> None:
        """Take the calibration saved by the last run over settings' starting value.
        Called once at node start, after the growth db is open."""
        saved = await self.growth_db.get_calibration("center_mask_pos")
        if saved is not None:
            log.info("center_mask_pos %.3f mm from growth.db (settings say %.3f)",
                     saved, self.pld_config.center_mask_pos)
            self.pld_config.center_mask_pos = saved

    async def auto_align_center_mask(self, req: AutoAlignMaskCenter) -> TaskAck:
        params = req.model_dump(exclude={"role_wait_timeout_s"})

        async def run() -> dict:
            await self._await_mask_center_role(req.role_wait_timeout_s)
            return await self.manager.auto_align_center_mask(**params)

        return await self._start_moving_task("auto_align_center_mask", run(), req.model_dump())

    async def _await_mask_center_role(self, timeout_s: float, poll: float = 1.0) -> None:
        """Hold the alignment until a marker is tagged `mask-center`, asking for it
        through a `fiducial_role` pending confirmation rather than failing outright --
        the operator tags the marker (chamber.fiducial.set_role, from any client) and
        the task carries on by itself. Resolving the confirmation with `confirm`
        instead cancels the alignment; so does `timeout_s` running out. A timeout of 0
        fails straight away, for an unattended caller with nobody to ask."""
        marker_id, problem = await self.manager.find_mask_center_marker()
        if marker_id is not None:
            return
        if timeout_s <= 0:
            raise RuntimeError(problem)

        await self._set_pending("fiducial_role", f"{problem}; mask auto-alignment continues once it is set")
        pending_id = self._pending.id
        deadline = time.monotonic() + timeout_s
        try:
            while True:
                await asyncio.sleep(poll)
                if self._pending is None or self._pending.id != pending_id:
                    raise RuntimeError("mask auto-alignment cancelled while waiting for the mask-center marker")
                marker_id, problem = await self.manager.find_mask_center_marker()
                if marker_id is not None:
                    log.info("mask-center role set to %r -- continuing auto-alignment", marker_id)
                    return
                if time.monotonic() > deadline:
                    raise RuntimeError(f"gave up after {timeout_s:.0f}s waiting: {problem}")
        finally:
            if self._pending is not None and self._pending.id == pending_id:
                await self._clear_pending()

    # --- gated: mask-center check loop ----------------------------------------------

    async def begin_check_mask_center(self, req: Empty) -> Ack:
        async with self._moving("begin_check_mask_center"):
            await self.manager.begin_check_mask_center()
        await self._set_pending("mask_center_check", "Is the mask centered on camera?")
        return Ack()

    async def confirm_mask_center(self, req: ConfirmMaskCenter) -> PendingStatus:
        self._require_pending("mask_center_check")
        async with self._moving("confirm_mask_center"):
            still_pending = await self.manager.confirm_mask_center(req.aligned, req.corrected_position)
        if still_pending:
            await self._push()
            return PendingStatus(pending=self._pending)
        await self._clear_pending()
        return PendingStatus(pending=None)

    # --- gated: RHEED gain tuning ------------------------------------------------

    async def begin_adjust_rheed_gain(self, req: Empty) -> Ack:
        config = await self.manager.begin_adjust_rheed_gain()
        await self._set_pending(
            "rheed_gain",
            f"Tune gain 0-240 (current: {config.gain}); view via rheed.camera, "
            "set_rheed_gain to try a value, confirm_rheed_gain when good",
        )
        return Ack()

    async def set_rheed_gain(self, req: SetRheedGain) -> Ack:
        self._require_pending("rheed_gain")
        await self.manager.set_rheed_gain(req.gain)
        return Ack()

    async def confirm_rheed_gain(self, req: Empty) -> Ack:
        self._require_pending("rheed_gain")
        await self.manager.confirm_rheed_gain()
        await self._clear_pending()
        return Ack()

    # --- gated: per-pixel keep/drop ---------------------------------------------

    async def begin_check_rheed_pixels(self, req: Empty) -> PixelCheckStatus:
        status = await self.manager.begin_check_rheed_pixels()
        if status["done"]:
            return PixelCheckStatus(**status)
        await self._set_pending("pixel_check", "Keep this pixel position? (visual RHEED check)")
        return PixelCheckStatus(**status)

    async def resolve_pixel_check(self, req: ResolvePixelCheck) -> PixelCheckStatus:
        self._require_pending("pixel_check")
        status = await self.manager.resolve_pixel_check(req.keep)
        if status["done"]:
            await self._clear_pending()
        else:
            await self._push()
        return PixelCheckStatus(**status)

    # --- generic confirm -----------------------------------------------------------

    async def confirm(self, req: ConfirmProceed) -> Ack:
        if self._pending is None or self._pending.id != req.confirmation_id:
            raise ValueError("no matching pending confirmation")
        if self._pending.kind == "rheed_emission":
            # Dismissing would leave the gun on with the search open: it ends by a choice.
            raise ValueError("the rheed_emission search ends with finish_rheed_on (stop at a step) "
                             "or rheed_off (abort), not confirm")
        await self._clear_pending()
        return Ack()
