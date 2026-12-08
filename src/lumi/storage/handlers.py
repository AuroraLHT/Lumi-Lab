"""Storage handler: records the other nodes' streams into HDF5 (format v2).

Storage is the odd node out -- an "equipment" with no equipment. It is a *consumer* of
RHEED and the chamber, which has two consequences the old design papered over:

1. It can be perfectly healthy and still unable to record, because a source is down.
   It asks the monitor first, and reports `deps_available` in its own state.

2. Its metadata comes from other nodes' states, which are typed.

A recording is a lumi.storage.v2 file. At start it snapshots what every source says
about itself (camera settings, integration boxes, the detector and its crop, the
chamber's full state, the experiment context the caller passes) into /meta; while it
runs it adds what changes to /events -- chamber events, camera settings, the detection
crop, and whatever the experiment driver reports with add_recording_event.

The HDF5 writes run on one worker thread: h5py serialises every call anyway, and
one thread keeps the writes in arrival order while the event loop stays free.

Disk space (lumi.storage.tiering) is watched here too, because a full disk in the
middle of a deposition is the one way storage can lose a growth on its own. A
recording that would not fit is refused before its file exists; one already running
when the disk gets near full gives up its camera frames -- by far the bulk -- and keeps
the events, log, integration traces and detections; and a write that fails for lack
of space is counted and dropped, never fatal. The file being written is locked
(tiering.FileLock) until its checksum is written, so nothing moves it meanwhile.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import errno
import logging
import threading
import time
from pathlib import Path

import cv2
import numpy as np

from lumi.config import settings
from lumi.contracts.payloads.common import Empty
from lumi.contracts.payloads.pld import PldActivityQuery, PldEventQuery
from lumi.contracts.payloads.storage import (
    ArchiveReadout,
    DiskSpace,
    ListRecordings,
    RecordingDetection,
    RecordingDetectionQuery,
    RecordingDetections,
    RecordingDetectionsQuery,
    FrameInterval,
    RecordingEventIn,
    RecordingEvents,
    RecordingEventsQuery,
    RecordingFrameMeta,
    RecordingFrameQuery,
    RecordingInfo,
    RecordingIntegration,
    RecordingIntegrationQuery,
    RecordingJpegMeta,
    RecordingJpegQuery,
    RecordingList,
    RecordingLog,
    RecordingLogQuery,
    RecordingName,
    RecordingSummary,
    StorageReadout,
    StorageRequest,
    StorageStatus,
    TieringStatus,
)
from lumi.storage.archive import RecordingArchive, iso
from lumi.storage.record import SpeedLimiter
from lumi.storage.tiering import (LEVELS, FileLock, Tiering, TieringConfig, checksum_recording,
                                  disk_usage, estimate_bytes, low_priority_executor)
from lumi.storage.v2 import DetectionSchema, LogSchema, RecordingWriter

log = logging.getLogger(__name__)

def default_energy_kev() -> float:
    """The lab's usual RHEED beam energy (`rheed.energy_kev`); 25 keV if unset."""
    return float(settings.get("rheed.energy_kev", 25.0) or 25.0)


def beam_energy(requested: float | None, pld) -> dict:
    """The recording's RHEED beam energy and where it came from: the gun's HV readback
    when it is on (`gun`), else what start_recording was asked (`request`), else the
    lab's usual (`default`). A gun that is off, or reads other than asked, is noted."""
    r = getattr(pld, "rheed", None)
    hv = r.hv_readback_kv if r is not None and r.present and r.hv_on else None
    if hv is not None and hv > 0:
        out = {"rheed_energy_kev": float(hv), "rheed_energy_source": "gun"}
        if requested and abs(requested - hv) > 0.5:
            out["rheed_energy_warning"] = (f"asked for {requested:g} keV but the gun's HV read "
                                           f"{hv:g} kV at the start; the gun's is kept")
        return out
    out = ({"rheed_energy_kev": float(requested), "rheed_energy_source": "request"} if requested
           else {"rheed_energy_kev": default_energy_kev(), "rheed_energy_source": "default"})
    if r is not None and r.present:
        out["rheed_energy_warning"] = "the RHEED gun's HV was off at the start"
    return out


#: What each save option needs to be up before a recording can start.
DEPENDENCIES = {
    "save_frame": "rheed",
    "save_integration": "rheed",
    "save_ai": "detection",
    "save_log": "chamber",
}

#: Frames and detections kept per second. The camera runs at 5-30 fps; a growth is
#: judged on seconds, and every frame kept is 0.4 MB.
FRAME_RATE_LIMIT = 5.0
DETECTION_RATE_LIMIT = 5.0
#: Writes queued behind the worker past which frames and detections are dropped (and
#: counted) rather than queued. Log rows, integrations and events are never dropped.
MAX_PENDING = 64
#: How often buffered rows are pushed to the file, so a live reader -- and a crash --
#: sees them.
FLUSH_EVERY_S = 1.0
#: How often the sources are asked what changed while recording.
WATCH_EVERY_S = 2.0
#: A snapshot query that takes longer is left out of the metadata.
SNAPSHOT_TIMEOUT_S = 3.0
#: pld events asked for per look: all pld-service keeps (PldEventQuery's maximum).
PLD_EVENTS_LIMIT = 1000
#: A RHEED gun X move smaller than this is not an event, mm.
RHEED_GUN_X_TOLERANCE_MM = 0.05
#: Log rows the stream replays from before the start, older than this, are not kept, s.
LOG_BACKLOG_SLACK_S = 1.0
#: While the disk is below `low_free`, it is checked at least this often, s.
DISK_CHECK_LOW_S = 10.0


def is_disk_full(exc: BaseException) -> bool:
    """A write that failed because the disk (or the user's quota) is full. h5py does
    not always set errno; its message carries HDF5's own "errno = 28"."""
    if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT):
        return True
    text = str(exc)
    return "No space left on device" in text or "errno = 28" in text or "Disk quota exceeded" in text


class StorageHandler:
    def __init__(self, sources, registry_client=None, *, root_folder: str | None = None,
                 tiering: TieringConfig | None = None, usage=None) -> None:
        """`sources` holds the generated clients this node records from. `tiering`
        defaults to [storage.tiering] in settings; `usage(path) -> (free, total)` to the
        real disk (tests pass a fake)."""
        self.sources = sources
        self.registry = registry_client
        self.root_folder = root_folder or settings.storage.hdf5_recorder.database_path
        self.tiering_cfg = tiering if tiering is not None else TieringConfig.from_settings()
        self.usage = usage or disk_usage
        self.tiering = Tiering(self.tiering_cfg, live_name=lambda: self.project_name, usage=self.usage)
        self.disk = DiskSpace(folder=str(self.root_folder))
        #: Camera frames are not being kept: the disk is under frames_off, or full.
        self.frames_paused = False
        #: A write in this recording failed for lack of space.
        self.disk_full = False
        #: pause_recording: frames, detections and integrations not kept.
        self.paused = False
        #: Time-lapse: a frame (and a detection pattern) kept every this many s; 0 = all.
        self.frame_interval_s = 0.0
        self._last_frame_kept: float | None = None
        self._last_pattern_kept: float | None = None
        self._file_lock: FileLock | None = None
        self._checksum_executor: concurrent.futures.ThreadPoolExecutor | None = None
        self._checksums: list[concurrent.futures.Future] = []

        self.writer: RecordingWriter | None = None
        self.project_name: str | None = None
        self.path: str | None = None
        self._subscribed: list = []
        self._tasks: list[asyncio.Task] = []
        self._executor: concurrent.futures.ThreadPoolExecutor | None = None
        self._pending = 0
        self._pending_lock = threading.Lock()
        self.dropped = {"frames": 0, "detections": 0}
        self._crop = None
        self._frame_limit: SpeedLimiter | None = None
        self._detection_limit: SpeedLimiter | None = None
        #: When the recording in progress started; what the watch loop compares to.
        self._started_at: float | None = None
        self._watch_meta: dict | None = None
        self._watch_last: dict | None = None
        #: Last known liveness of each source, refreshed from the registry. readout()
        #: is synchronous (the heartbeat calls it), so it cannot query the bus itself.
        self._deps: dict[str, bool] = {name: False for name in set(DEPENDENCIES.values())}

    # --- ops ---------------------------------------------------------------

    async def start_recording(self, req: StorageRequest) -> StorageStatus:
        if self.writer is not None:
            return StorageStatus(
                ok=False,
                message=f"already recording {self.project_name!r}; call stop_recording first",
            )

        missing = await self._missing_dependencies(req)
        if missing:
            # Say *why* rather than failing opaquely halfway through a growth.
            return StorageStatus(
                ok=False,
                message=f"cannot record: {', '.join(missing)} not available on the bus",
            )

        self._started_at = time.time()
        try:
            config = await self._build_config(req)
        except Exception as exc:
            log.exception("could not assemble the recording's layout")
            return StorageStatus(ok=False, message=f"metadata error: {exc}")

        refusal = await asyncio.to_thread(self._space_refusal, req, config)
        if refusal:
            log.warning("not recording %s: %s", req.project_name, refusal)
            return StorageStatus(ok=False, message=refusal, project_name=req.project_name)

        path = Path(self.root_folder) / f"{req.project_name}.hdf5"
        lock = None
        try:
            if path.exists() and not req.force_rewrite:
                raise FileExistsError(f"recording {path} already exists")
            path.parent.mkdir(parents=True, exist_ok=True)
            # Taken before the file exists and held until its checksum is written, so a
            # mover (this node's or lumi-archive-move) never copies a file being written.
            lock = FileLock(path)
            if not lock.acquire() and self._checksums:
                await self.wait_checksums()  # the last recording of this name, being hashed
            if not lock.acquire():
                lock = None
                return StorageStatus(ok=False, project_name=req.project_name,
                                     message=f"{path.name} is in use (being moved to the archive?)")
            self.writer = await asyncio.to_thread(
                RecordingWriter, path, overwrite=req.force_rewrite, **config)
        except FileExistsError as exc:
            if lock is not None:
                lock.release()
            return StorageStatus(
                ok=False,
                message=f"{exc}. Pass force_rewrite=true to overwrite.",
                project_name=req.project_name,
            )
        except Exception as exc:
            if lock is not None:
                lock.release()
            log.exception("could not create %s", path)
            return StorageStatus(ok=False, message=f"could not create the recording: {exc}",
                                 project_name=req.project_name)
        self._file_lock = lock

        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="storage-write")
        self._pending = 0
        self.dropped = {"frames": 0, "detections": 0, "frames_paused": 0, "disk_full": 0}
        self.frames_paused = False
        self.disk_full = False
        self.paused = False
        self.frame_interval_s = float(req.frame_interval_s or 0.0)
        self._last_frame_kept = self._last_pattern_kept = None
        self._frame_limit = SpeedLimiter(FRAME_RATE_LIMIT)
        self._detection_limit = SpeedLimiter(DETECTION_RATE_LIMIT)
        self.project_name = req.project_name
        self.path = str(path)
        self._write(self.writer.add_event, time.time(), "recording_started",
                    f"recording {req.project_name}",
                    {k: getattr(req, k) for k in ("save_frame", "save_ai", "save_log", "save_integration",
                                                  "frame_interval_s")})

        self._watch_meta = config["meta"]
        await self._subscribe(req)
        self._tasks = [asyncio.create_task(self._flush_loop(), name="storage-flush"),
                       asyncio.create_task(self._watch_loop(config["meta"]), name="storage-watch")]
        log.info("recording %s", self.project_name)
        return StorageStatus(ok=True, message="recording", project_name=self.project_name, path=self.path)

    async def stop_recording(self, req: Empty) -> StorageStatus:
        if self.writer is None:
            return StorageStatus(ok=False, message="not recording")

        await self._unsubscribe()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
        # One last look, so what happened since the last pass (a ramp down that
        # ended just now) is in the file.
        if self._watch_meta is not None:
            try:
                await self._watch_once(self._watch_meta, self._watch_last or self._watch_start(self._watch_meta))
            except Exception:
                log.warning("the last look at the sources failed", exc_info=True)
        self._watch_meta = self._watch_last = None

        name, writer, executor = self.project_name, self.writer, self._executor
        dropped = dict(self.dropped)
        if any(dropped.values()):
            # frames/detections: writes fell behind; frames_paused: the disk was nearly
            # full; disk_full: writes that failed for lack of space.
            self._write(writer.add_event, time.time(), "dropped",
                        "not everything was kept: these were dropped", dropped)
        self._write(writer.add_event, time.time(), "recording_stopped", f"recording {name}")
        # Every queued write lands before the file is closed.
        executor.shutdown(wait=True)
        message = "stopped"
        try:
            await asyncio.to_thread(writer.close)
        except Exception as exc:
            # A full disk can fail the last flush. Whatever reached the file is
            # readable; the node goes on.
            log.error("closing %s failed: %s", name, exc, exc_info=True)
            message = f"stopped, but the file could not be closed cleanly: {exc}"
        self.writer = None
        self._executor = None
        self.project_name = None
        self.frames_paused = False
        self.paused = False
        self.frame_interval_s = 0.0
        lock, self._file_lock = self._file_lock, None
        self._start_checksum(Path(self.path), lock)

        log.info("stopped recording %s (%s)", name, writer.counts())
        return StorageStatus(ok=True, message=message, project_name=name, path=self.path)

    async def add_recording_event(self, req: RecordingEventIn) -> StorageStatus:
        if self.writer is None:
            return StorageStatus(ok=False, message="not recording")
        self._write(self.writer.add_event, req.time if req.time is not None else time.time(),
                    req.kind, req.message, req.detail)
        return StorageStatus(ok=True, message="event added", project_name=self.project_name,
                             path=self.path)

    async def pause_recording(self, req: Empty) -> StorageStatus:
        if self.writer is None:
            return StorageStatus(ok=False, message="not recording")
        if self.paused:
            return StorageStatus(ok=True, message="already paused", project_name=self.project_name,
                                 path=self.path)
        self.paused = True
        self._write(self.writer.add_event, time.time(), "recording_paused",
                    "paused: no frames, detections or integrations kept; events and the log are")
        return StorageStatus(ok=True, message="paused", project_name=self.project_name, path=self.path)

    async def resume_recording(self, req: Empty) -> StorageStatus:
        if self.writer is None:
            return StorageStatus(ok=False, message="not recording")
        if not self.paused:
            return StorageStatus(ok=True, message="not paused", project_name=self.project_name,
                                 path=self.path)
        self.paused = False
        self._last_frame_kept = self._last_pattern_kept = None  # the first frame after is kept
        self._write(self.writer.add_event, time.time(), "recording_resumed", "resumed")
        return StorageStatus(ok=True, message="resumed", project_name=self.project_name, path=self.path)

    async def set_frame_interval(self, req: FrameInterval) -> StorageStatus:
        if self.writer is None:
            return StorageStatus(ok=False, message="not recording")
        self.frame_interval_s = float(req.interval_s)
        what = (f"a frame every {req.interval_s:g} s" if req.interval_s > 0
                else f"every frame (up to {FRAME_RATE_LIMIT:g} fps)")
        self._write(self.writer.add_event, time.time(), "frame_interval", f"keeping {what}",
                    {"interval_s": self.frame_interval_s})
        return StorageStatus(ok=True, message=f"keeping {what}", project_name=self.project_name,
                             path=self.path)

    def _interval_due(self, last: float | None, now: float) -> bool:
        """Time-lapse: whether a frame (pattern) taken at `now` is due after `last`."""
        return not self.frame_interval_s or last is None or now - last >= self.frame_interval_s

    def readout(self) -> StorageReadout:
        t = self.tiering
        return StorageReadout(
            is_storing=self.writer is not None,
            project_name=self.project_name,
            path=self.path,
            deps_available=dict(self._deps),
            disk=self.disk,
            tiering=TieringStatus(
                enabled=self.tiering_cfg.enabled, state=t.state, pass_kind=t.pass_kind,
                moving=t.moving, last_move=t.last_move, last_move_time=t.last_move_time,
                last_error=t.last_error,
                last_routine=t.last_routine.isoformat() if t.last_routine else None),
            frames_paused=self.frames_paused,
            disk_full=self.disk_full,
            paused=self.paused,
            frame_interval_s=self.frame_interval_s,
        )

    # --- disk space -----------------------------------------------------------

    def _space_refusal(self, req: StorageRequest, config: dict) -> str | None:
        """Why this recording must not start for lack of space, or None. Its size is
        estimated from what it will keep (tiering.estimate_bytes): the frame size at
        the rate frames are kept, the detection patterns, and the rest at a flat rate,
        over expected_duration_s or the configured default."""
        cfg = self.tiering_cfg
        if not cfg.guard:
            return None
        try:
            free, total = self.usage(Path(self.root_folder))
        except OSError as exc:
            log.warning("cannot measure free space at %s: %s", self.root_folder, exc)
            return None  # an unmeasurable disk is no reason to lose a growth
        if total <= 0:
            return None
        camera = ((config.get("meta") or {}).get("camera") or {}).get("state") or {}
        detection = config.get("detection")
        estimate = estimate_bytes(
            cfg, duration_s=req.expected_duration_s, frame_shape=config.get("frame_shape"),
            fps=camera.get("fps"),
            frame_rate_limit=(min(FRAME_RATE_LIMIT, 1.0 / req.frame_interval_s) if req.frame_interval_s
                              else FRAME_RATE_LIMIT),
            pattern_shape=getattr(detection, "pattern_shape", None),
            detection_rate=DETECTION_RATE_LIMIT if detection is not None else 0.0)
        after = (free - estimate) / total
        if after >= cfg.start_floor:
            return None
        hours = (req.expected_duration_s or cfg.default_expected_duration_s) / 3600.0
        return (f"not enough disk space to record: {free / 1e9:.1f} GB free of {total / 1e9:.0f} GB "
                f"({free / total:.1%}) at {self.root_folder}; this recording is estimated at "
                f"{estimate / 1e9:.1f} GB ({hours:g} h"
                f"{'' if req.expected_duration_s else ', the default'}), which would leave "
                f"{max(after, 0.0):.1%}, under the {cfg.start_floor:.0%} floor. Move old "
                "recordings to the archive (lumi-archive-move) or give a shorter "
                "expected_duration_s.")

    async def check_disk(self) -> None:
        """Measure free space, warn on a change of level, pause or resume frames, and
        let the mover start a pass. Driven by a loop in nodes/storage.py."""
        try:
            free, total = await asyncio.to_thread(self.usage, Path(self.root_folder))
        except OSError as exc:
            log.warning("cannot measure free space at %s: %s", self.root_folder, exc)
            return
        self.update_disk(free, total)
        try:
            started = await asyncio.to_thread(self.tiering.tick, recording=self.writer is not None)
        except Exception:
            log.exception("the archive mover could not start")
            return
        if started == "low_space":
            self._disk_event("disk_space", "moving the oldest recordings to the archive to free space")

    def disk_check_interval(self) -> float:
        """check_every_s, or more often while the disk is low and things can change fast."""
        every = self.tiering_cfg.check_every_s
        return every if self.disk.level in ("ok", "unknown") else min(every, DISK_CHECK_LOW_S)

    def update_disk(self, free: int, total: int) -> None:
        """Take a measurement: the readout, a warning on a change of level, frames off
        below frames_off and back on above frames_on (the gap keeps them from
        flapping on a disk hovering at the line)."""
        cfg = self.tiering_cfg
        fraction = free / total if total > 0 else None
        before = self.disk.level
        level = cfg.level(fraction)
        # Rounded so the heartbeat's state changes a few times an hour, not every beat.
        self.disk = DiskSpace(folder=str(self.root_folder), free_bytes=int(free // 10**9 * 10**9),
                              total_bytes=int(total),
                              free_fraction=round(fraction, 3) if fraction is not None else None,
                              level=level)
        if not cfg.guard or fraction is None:
            return
        if level != before and level in LEVELS and not (level == "ok" and before == "unknown"):
            worse = before not in LEVELS or LEVELS.index(level) > LEVELS.index(before)
            text = {"ok": "disk space recovered", "low": "disk space low",
                    "critical": "disk space critical: no new recording can start",
                    "frames_off": "disk nearly full: recordings stop keeping camera frames"}[level]
            message = f"{text}: {free / 1e9:.1f} GB free ({fraction:.1%}) at {self.root_folder}"
            log.log(logging.INFO if not worse else
                    logging.WARNING if level == "low" else logging.ERROR, "%s", message)
            self._disk_event("disk_space", message)
        if self.writer is None:
            return
        if not self.frames_paused and fraction < cfg.frames_off:
            self.frames_paused = True
            self._disk_event("frames_paused", f"camera frames are no longer kept: {fraction:.1%} "
                             f"free, under {cfg.frames_off:.0%}; events, log, integrations and "
                             "detections still are")
            log.error("frames paused in %s: %.1f%% free", self.project_name, fraction * 100)
        elif self.frames_paused and fraction >= cfg.frames_on:
            self.frames_paused = False
            self._disk_event("frames_resumed", f"camera frames kept again: {fraction:.1%} free")
            log.warning("frames resumed in %s: %.1f%% free", self.project_name, fraction * 100)

    def _disk_event(self, kind: str, message: str) -> None:
        if self.writer is not None:
            self._write(self.writer.add_event, time.time(), kind, message,
                        {k: v for k, v in self.disk.model_dump().items() if v is not None})

    def _on_disk_full(self, what: str) -> None:
        """A write failed for lack of space (called on the writer thread). Its data is
        gone; the rest goes on. Frames, the bulk, stop until free space recovers."""
        self.dropped["disk_full"] = self.dropped.get("disk_full", 0) + 1
        self.frames_paused = True
        if self.disk_full:
            n = self.dropped["disk_full"]
            if n in (10, 100, 1000) or n % 10000 == 0:
                log.error("disk full: %d writes lost so far in %s", n, self.project_name)
            return
        self.disk_full = True
        log.error("disk full while recording %s: a %s write was lost; frames paused, the "
                  "recording goes on", self.project_name, what)
        writer = self.writer
        if writer is not None:
            try:  # on the writer thread already: write it now, if there is room for it
                writer.add_event(time.time(), "disk_full",
                                 f"the disk filled up: a {what} write was lost; frames paused",
                                 {"folder": str(self.root_folder)})
            except Exception:
                pass

    # --- checksums ---------------------------------------------------------------

    def _start_checksum(self, path: Path, lock: FileLock | None) -> None:
        """sha256 the closed recording into `<name>.hdf5.sha256`, on a low-priority
        thread of its own: never on the event loop, never holding up the stop's reply.
        The file stays locked until it is done, so no mover copies it meanwhile."""
        if self._checksum_executor is None:
            self._checksum_executor = low_priority_executor("storage-sha256")

        def job() -> None:
            try:
                checksum_recording(path)
            except Exception as exc:
                log.warning("no checksum for %s: %s", path.name, exc)
            finally:
                if lock is not None:
                    lock.release()

        self._checksums = [f for f in self._checksums if not f.done()]
        self._checksums.append(self._checksum_executor.submit(job))

    async def wait_checksums(self) -> None:
        """Until every checksum started so far is written; for tests and shutdown."""
        pending, self._checksums = self._checksums, []
        await asyncio.gather(*(asyncio.wrap_future(f) for f in pending))

    async def close(self) -> None:
        """At shutdown: let a checksum finish, stop a move at its next chunk (the
        source is kept, the partial copy removed)."""
        await self.wait_checksums()
        await asyncio.to_thread(self.tiering.close)
        if self._checksum_executor is not None:
            self._checksum_executor.shutdown(wait=False)
            self._checksum_executor = None

    # --- dependencies -------------------------------------------------------

    async def refresh_deps(self) -> None:
        """Update which sources are on the bus. Driven by a loop in nodes/storage.py."""
        up = await self._equipment_up()
        if up is None:
            return  # monitor unreachable; keep the last known picture rather than lying
        self._deps = {name: name in up for name in self._deps}

    async def _equipment_up(self) -> set[str] | None:
        """The set of live equipment, or None if the monitor did not answer."""
        if self.registry is None:
            return None

        try:
            # codegen drops the request argument for ops whose request type is Empty,
            # so this takes no payload. Passing one raised a TypeError that the except
            # below swallowed, which made every dependency look permanently down.
            listing = await self.registry.list_nodes()
        except Exception as exc:
            log.warning("registry unreachable: %s", exc, exc_info=True)
            return None
        return {n.equipment for n in listing.nodes if n.status == "up"}

    async def _missing_dependencies(self, req: StorageRequest) -> list[str]:
        """Which of the sources this request needs are not on the bus.

        Crucially, "the monitor did not answer" is NOT the same as "the sources are
        down". If the monitor is unreachable we proceed and say so: a dead monitor must
        never be the reason a growth goes unrecorded. The monitor is an observer, not
        an authority.
        """
        if self.registry is None:
            return []

        needed = {
            equipment
            for option, equipment in DEPENDENCIES.items()
            if getattr(req, option, False)
        }
        if not needed:
            return []

        up = await self._equipment_up()
        if up is None:
            log.warning(
                "the monitor did not answer -- recording anyway rather than letting a "
                "dead monitor stop the experiment"
            )
            return []

        self._deps = {name: name in up for name in self._deps}
        return sorted(needed - up)

    # --- layout and metadata --------------------------------------------------

    async def _ask(self, source: str, op: str, *args):
        """One query to a source for the metadata, or None: a snapshot that cannot be
        had is left out rather than stopping the recording."""
        client = self.sources.get(source)
        if client is None:
            return None
        try:
            return await asyncio.wait_for(getattr(client, op)(*args), SNAPSHOT_TIMEOUT_S)
        except Exception as exc:
            log.info("no %s.%s for the recording's metadata: %s", source, op, exc)
            return None

    async def _build_config(self, req: StorageRequest) -> dict:
        """RecordingWriter's arguments: which streams, their layout, the snapshots."""
        frame_shape = None
        log_schema = None
        detection = None
        # The request's project_name is the recording's name (the file is <it>.hdf5):
        # the experiment driver passes "<sample>_<project>_<uuid>" there. Kept under
        # that meaning, with the project itself beside it when the context has one.
        request = req.model_dump(exclude={"context", "project_name"})
        request["recording_name"] = req.project_name
        request["project_name"] = (req.context or {}).get("project_name") or req.project_name
        meta: dict = {"request": request}
        if req.context:
            meta["experiment"] = req.context

        camera = None
        if req.save_frame:
            camera = await self.sources["camera"].get_state()  # frames need it: let it raise
        elif req.save_ai:
            camera = await self._ask("camera", "get_state")  # only sizes the pattern
        if camera is not None:
            meta["camera"] = {"state": _dump(camera),
                              "config": _dump(await self._ask("camera", "get_camera_config"))}
        if req.save_frame:
            frame_shape = camera.frame_dims
            if not frame_shape or len(frame_shape) < 2:
                raise ValueError(f"the camera reports an unusable frame size: {frame_shape}")

        if req.save_log:
            chamber = await self.sources["log"].get_state()
            columns = list(getattr(chamber, "columns", []) or [])
            latest = await self._ask("log", "log")
            sample = latest.entries[-1].values if latest is not None and latest.entries else {}
            if not columns:
                columns = list(sample)
            log_schema = LogSchema.from_sample(columns, sample)
            meta["log"] = {"state": _dump(chamber), "columns": log_schema.columns,
                           "text_columns": sorted(log_schema.text)}

        pld = await self._ask("pld", "chamber_state")
        if pld is not None:
            meta["chamber"] = _dump(pld)

        if req.save_integration:
            meta["integrator"] = {"state": _dump(await self._ask("integrator", "get_state")),
                                  "bboxes": _dump(await self._ask("integrator", "bboxes"))}

        if req.save_ai:
            state = await self.sources["detection"].get_state()
            meta["detection"] = _dump(state)
            dims = (camera.frame_dims if camera is not None and camera.frame_dims else None)
            if not dims and state.crop is not None:
                dims = [state.crop.height, state.crop.width]
            detection = DetectionSchema(
                classes=list(state.classifier_classes or []),
                detector_classes=list(getattr(state, "detector_classes", []) or []),
                pattern_shape=tuple(dims[:2]) if dims else None,
            )

        return {
            "frame_shape": tuple(frame_shape[:2]) if frame_shape else None,
            "log": log_schema,
            "integration": req.save_integration,
            "detection": detection,
            "meta": meta,
            "attrs": {**beam_energy(req.rheed_energy_kev, pld),
                      # What every temperature in this file was read at (lumi.experiment.pyrometer).
                      **({"pyrometer_emissivity": float(emissivity)}
                         if (emissivity := (req.context or {}).get("pyrometer_emissivity")) else {})},
        }

    # --- writing -------------------------------------------------------------

    def _write(self, fn, *args, droppable: str | None = None) -> None:
        """Queue one write on the worker. A droppable write (a frame, a detection) is
        dropped and counted when the worker is behind."""
        executor = self._executor
        if executor is None:
            return
        with self._pending_lock:
            if droppable is not None and self._pending >= MAX_PENDING:
                self.dropped[droppable] += 1
                n = self.dropped[droppable]
                if n in (1, 100, 1000) or n % 10000 == 0:
                    log.warning("storage is behind: %d %s dropped so far", n, droppable)
                return
            self._pending += 1

        def run():
            try:
                fn(*args)
            except Exception as exc:
                if is_disk_full(exc):
                    self._on_disk_full(droppable or getattr(fn, "__name__", "storage"))
                else:
                    log.exception("a %s write failed", getattr(fn, "__name__", "storage"))
            finally:
                with self._pending_lock:
                    self._pending -= 1
        try:
            executor.submit(run)
        except RuntimeError:  # shut down while this was on its way in
            with self._pending_lock:
                self._pending -= 1

    async def _flush_loop(self) -> None:
        while True:
            await asyncio.sleep(FLUSH_EVERY_S)
            if self.writer is not None:
                self._write(self.writer.flush)

    def _watch_start(self, meta: dict) -> dict:
        """What `_watch_once` compares against: the sources as the recording started."""
        chamber = meta.get("chamber") or {}
        return {"camera": (meta.get("camera") or {}).get("config"),
                "crop": (meta.get("detection") or {}).get("crop"),
                "bboxes": (meta.get("integrator") or {}).get("bboxes"),
                "rheed_gun_x": (chamber.get("motion") or {}).get("rheed_gun_x"),
                "laser": ((chamber.get("laser") or {}).get("status"),
                          (chamber.get("laser") or {}).get("pulses_fired")),
                "shutter_open": chamber.get("sample_shutter_away"),
                "since": self._started_at}

    async def _watch_loop(self, meta: dict) -> None:
        """Turn what changes on the sources into events, every WATCH_EVERY_S."""
        last = self._watch_last = self._watch_last or self._watch_start(meta)
        while True:
            await asyncio.sleep(WATCH_EVERY_S)
            if self.writer is None:
                return
            await self._watch_once(meta, last)

    async def _watch_once(self, meta: dict, last: dict) -> None:
        """One pass: chamber events, the RHEED gun's position, camera settings, the
        detector's crop, the integration boxes."""
        writer = self.writer
        if writer is None:
            return
        # Every pld event since the last pass, by time. The service keeps the newest
        # PLD_EVENTS_LIMIT; a focus ramp alone makes one per 0.2 s step, so ask for all
        # of them and say so if some were already gone.
        events = await self._ask("pld", "recent_events", PldEventQuery(limit=PLD_EVENTS_LIMIT))
        if events is not None:
            new = [e for e in events.events if e.time > last["since"]]
            if new and len(new) == len(events.events) == PLD_EVENTS_LIMIT:
                self._write(writer.add_event, new[0].time, "chamber_events_gap",
                            f"more than {PLD_EVENTS_LIMIT} chamber events since the last look: "
                            "some before this were not kept", {"since": last["since"]})
            for e in new:
                self._write(writer.add_event, e.time, f"chamber.{e.kind}", e.message, e.detail)
            if new:
                last["since"] = max(e.time for e in new)
        # The gun's position is a motor, not a gun event: pld emits no event for it.
        if "chamber" in meta:
            state = await self._ask("pld", "chamber_state")
            x = state.motion.rheed_gun_x if state is not None else None
            if x is not None and (last["rheed_gun_x"] is None
                                  or abs(x - last["rheed_gun_x"]) > RHEED_GUN_X_TOLERANCE_MM):
                self._write(writer.add_event, state.time or time.time(), "rheed_gun_x",
                            f"RHEED gun X {x:g} mm", {"before": last["rheed_gun_x"], "after": x})
                last["rheed_gun_x"] = x
            if state is not None:
                shutter_move = fire = None
                if last.get("shutter_open") is not None and state.sample_shutter_away != last["shutter_open"]:
                    away = state.sample_shutter_away
                    shutter_move = await self._activity(
                        "set_sample_shutter", last, lambda a: a.params.get("in_front") is (not away))
                if self._new_train(state, last):
                    requested = state.laser.pulses_requested
                    fire = await self._activity(
                        "fire_laser", last, lambda a: not requested or a.params.get("pulses") == requested)
                self._watch_laser(writer, state, last, shutter_move, fire)
        for key, source, op, kind in (("camera", "camera", "get_camera_config", "camera_config"),
                                      ("bboxes", "integrator", "bboxes", "integration_boxes")):
            if key == "camera" and "camera" not in meta:
                continue
            if key == "bboxes" and "integrator" not in meta:
                continue
            now = _dump(await self._ask(source, op))
            if now is not None and now != last[key]:
                self._write(writer.add_event, time.time(), kind, f"{kind} changed",
                            {"before": last[key], "after": now})
                last[key] = now
        if "detection" in meta:
            state = await self._ask("detection", "get_state")
            crop = _dump(state.crop) if state is not None and state.crop is not None else None
            if state is not None and crop != last["crop"]:
                self._write(writer.add_event, time.time(), "detection_crop", "detection crop changed",
                            {"before": last["crop"], "after": crop})
                last["crop"] = crop

    async def _activity(self, op: str, last: dict, match):
        """The newest `op` since the last look that `match`es, from pld-service's
        activity log (ops sent through Lumi's chamber.pld), or None: a shutter moved from
        the REA GUI or a train a sequence step fired is not in it."""
        activity = await self._ask("pld", "recent_activity", PldActivityQuery(limit=50))
        if activity is None:
            return None
        since = last.get("looked_at") or self._started_at or 0.0
        found = [a for a in activity.entries
                 if a.op == op and a.ok is not False and match(a)
                 and a.time + (a.duration_s or 0.0) >= since]
        return found[-1] if found else None

    @staticmethod
    def _new_train(state, last: dict) -> bool:
        """A laser train begun since the last look: firing now and not then, a count
        that went back (a new train), or one begun and done in between."""
        status, fired = state.laser.status, state.laser.pulses_fired
        last_status, last_fired = last.get("laser") or (None, None)
        firing = status == "firing"
        if firing and last.get("train_due") and (last_fired is None or fired >= last_fired):
            return False  # the train already counted when its count went back, now firing
        return ((firing and last_status != "firing")
                or (last_fired is not None and fired < last_fired)
                or (not firing and last_status != "firing" and last_fired is not None
                    and fired != last_fired and fired > 0))

    def _watch_laser(self, writer, state, last: dict, shutter_move=None, fire=None) -> None:
        """A laser train starting and the sample shutter moving, which pld emits no
        event for (only laser_done), so a trace can be lined up with the pulses. A
        train's start is put back to where its count says it began (pulses fired over
        the rate), not at this look; a train begun and done between two looks still
        gets one."""
        now = state.time or time.time()
        laser = state.laser
        status, fired = laser.status, laser.pulses_fired
        started = self._new_train(state, last)
        if started:
            rate = laser.rate_hz
            detail = {"pulses_requested": laser.pulses_requested, "rate_hz": rate,
                      "pulses_fired_at_look": fired, "shutter_open": state.sample_shutter_away}
            if fire is not None:
                # When pld-service took the fire command, not counted back from this look.
                began = fire.time
                detail.update(time_from="pld activity", actor=fire.actor)
            else:
                began = now - fired / rate if rate > 0 else now
                detail["time_from"] = "pulse count" if rate > 0 else "look"
            self._write(writer.add_event, began, "laser_started",
                        f"laser train: {laser.pulses_requested} pulses at {rate:g} Hz, sample "
                        f"shutter {'open' if state.sample_shutter_away else 'in front'}", detail)
        # pld-service zeroes the count a look before the status reads firing (DRY-FULL-02):
        # a train counted on its count going back is due, and the look that then sees it
        # firing is the same train, not another.
        last["train_due"] = (status != "firing" and fired < laser.pulses_requested
                             and bool(started or last.get("train_due")))
        last["laser"] = (status, fired)
        shutter = state.sample_shutter_away
        if last.get("shutter_open") is not None and shutter != last["shutter_open"]:
            detail = {"before": last["shutter_open"], "after": shutter}
            if shutter_move is not None:
                # When the move finished, as pld-service logged the command, not this look.
                at = shutter_move.time + (shutter_move.duration_s or 0.0)
                detail.update(time_from="pld activity", commanded_at=shutter_move.time,
                              actor=shutter_move.actor)
            else:
                at = now
                detail.update(time_from="look", within_s=WATCH_EVERY_S)
            self._write(writer.add_event, at, "sample_shutter",
                        "sample shutter open (deposition)" if shutter else "sample shutter in front",
                        detail)
        last["shutter_open"] = shutter
        last["looked_at"] = now

    # --- subscriptions ------------------------------------------------------

    async def _subscribe(self, req: StorageRequest) -> None:
        writer = self.writer
        if req.save_frame:
            camera = self.sources["camera"]

            async def on_frame(meta, frame) -> None:
                if self.paused or not self._interval_due(self._last_frame_kept, meta.time):
                    return  # asked for: not a drop
                if self._frame_limit is not None and not self._frame_limit.throttle():
                    return
                if self.frames_paused:
                    self.dropped["frames_paused"] += 1
                    return
                self._last_frame_kept = meta.time
                self._write(writer.add_frame, frame, meta.time, meta.frame_idx, droppable="frames")

            await camera.on_frame(on_frame)
            await self._ensure_streaming(camera)
            self._subscribed.append(camera)

        if req.save_log:
            chamber_log = self.sources["log"]

            started = self._started_at or 0.0

            async def on_log(entry, _payload) -> None:
                # The stream replays its backlog on subscribing: rows from before the
                # recording are not part of it.
                if entry.time < started - LOG_BACKLOG_SLACK_S:
                    return
                self._write(writer.add_log, entry.time, entry.values)

            await chamber_log.on_log(on_log)
            await self._ensure_streaming(chamber_log)
            self._subscribed.append(chamber_log)

        if req.save_integration:
            integrator = self.sources["integrator"]

            async def on_integration(sample, _payload) -> None:
                if self.paused:
                    return
                self._write(writer.add_integration, sample.header.time,
                            {k: v.model_dump() for k, v in sample.results.items()})

            await integrator.on_integration(on_integration)
            await self._ensure_streaming(integrator)
            self._subscribed.append(integrator)

        if req.save_ai:
            detection = self.sources["detection"]
            crop = None
            state = await self._ask("detection", "get_state")
            if state is not None and state.crop is not None:
                crop = (state.crop.x, state.crop.y, state.crop.width, state.crop.height)
            self._crop = crop

            async def on_detection(result, arrays) -> None:
                if self.paused:
                    return
                if self._detection_limit is not None and not self._detection_limit.throttle():
                    return
                args = _detection_args(result, arrays, self._crop)
                now = time.time()
                if not self._interval_due(self._last_pattern_kept, now):
                    # Time-lapse: the boxes and scores at their rate, the pattern (a
                    # frame's worth of bytes) at the frames'.
                    args = (*args[:4], None, *args[5:])
                elif not self.frames_paused:
                    self._last_pattern_kept = now
                if self.frames_paused:
                    # The pattern is a frame's worth of bytes; the boxes and scores are not.
                    args = (*args[:4], None, *args[5:])
                self._write(writer.add_detection, *args, droppable="detections")

            await detection.on_detection(on_detection)
            await self._ensure_streaming(detection)
            self._subscribed.append(detection)

    async def _ensure_streaming(self, client) -> None:
        """The stream flag is global to the server, so only ask if it is not already on."""
        try:
            state = await client.get_state()
            if not getattr(state, "is_streaming", False):
                await client.start_streaming()
        except Exception:
            log.warning("could not start streaming on %s", client.target, exc_info=True)

    async def _unsubscribe(self) -> None:
        for client in self._subscribed:
            try:
                await client.unsubscribe_stream()
            except Exception:
                log.debug("unsubscribe failed for %s", client.target, exc_info=True)
        self._subscribed.clear()


def _dump(model):
    """A payload (or None) -> plain JSON-able data for /meta and /events."""
    if model is None:
        return None
    return model.model_dump(mode="json") if hasattr(model, "model_dump") else model


def _detection_args(result, arrays: dict[str, np.ndarray], crop) -> tuple:
    """The detection contract -> RecordingWriter.add_detection's arguments.

    The arrays arrive as a named NPZ archive beside the JSON: the pattern under
    `pattern_ref`, each box's mask under its `mask_ref`.
    """
    boxes = [{"bbox_id": b.bbox_id, "x": b.x, "y": b.y, "width": b.width, "height": b.height,
              "score": b.score, "label": b.label} for b in result.boxes]
    masks = {b.bbox_id: arrays[b.mask_ref] for b in result.boxes if b.mask_ref and b.mask_ref in arrays}
    tracks = {int(k): int(v) for k, v in (result.region2tracks or {}).items()}
    pattern = arrays.get(result.pattern_ref) if result.pattern_ref else None
    return (result.time, result.uuid, boxes, result.classification, pattern, masks, tracks, crop)


class ArchiveHandler:
    """Serves `storage.archive`: finished recordings, read back.

    Every op runs its h5py work in a thread. A frame read is milliseconds, but a
    summary of a long recording or a full integration trace is not, and the node's
    event loop also carries the live recording's traffic.
    """

    def __init__(self, archive: RecordingArchive) -> None:
        self.archive = archive

    async def list_recordings(self, req: ListRecordings) -> RecordingList:
        names = self.archive.names()
        if req.search:
            needle = req.search.lower()
            names = [n for n in names if needle in n.lower()]
        page = names[req.offset:req.offset + req.limit]
        summaries = await asyncio.to_thread(lambda: [self.archive.summary(n) for n in page])
        return RecordingList(recordings=[_summary(RecordingSummary, s) for s in summaries],
                             total=len(names))

    async def recording_info(self, req: RecordingName) -> RecordingInfo:
        return _summary(RecordingInfo, await asyncio.to_thread(self.archive.info, req.name))

    async def recording_frame(self, req: RecordingFrameQuery) -> tuple[RecordingFrameMeta, np.ndarray]:
        meta, image = await asyncio.to_thread(self.archive.frame, req.name, req.index)
        return RecordingFrameMeta(**meta), image

    async def recording_frame_jpeg(self, req: RecordingJpegQuery) -> tuple[RecordingJpegMeta, bytes]:
        def work():
            meta, image = self.archive.frame(req.name, req.index)
            if req.low is None or req.high is None:
                low, high = self.archive.frame_scale(req.name)
            low = req.low if req.low is not None else low
            high = req.high if req.high is not None else high
            if high <= low:
                raise ValueError(f"high ({high}) must be above low ({low})")
            if image.ndim == 3:
                image = image[..., 0]
            scaled = np.clip((image.astype(np.float32) - low) / (high - low), 0.0, 1.0)
            if req.gamma != 1.0:
                scaled **= 1.0 / req.gamma
            pixels = (scaled * 255.0).astype(np.uint8)
            if req.max_width and pixels.shape[1] > req.max_width:
                height = max(1, round(pixels.shape[0] * req.max_width / pixels.shape[1]))
                pixels = cv2.resize(pixels, (req.max_width, height), interpolation=cv2.INTER_AREA)
            ok, buf = cv2.imencode(".jpg", pixels, [int(cv2.IMWRITE_JPEG_QUALITY), req.quality])
            if not ok:
                raise RuntimeError("cv2.imencode rejected the frame")
            return RecordingJpegMeta(
                name=req.name, index=req.index, n_frames=meta["n_frames"],
                time=meta.get("time"), time_stamp=meta.get("time_stamp"),
                width=pixels.shape[1], height=pixels.shape[0], low=low, high=high,
            ), buf.tobytes()
        return await asyncio.to_thread(work)

    async def recording_integration(self, req: RecordingIntegrationQuery) -> RecordingIntegration:
        out = await asyncio.to_thread(self.archive.integration, req.name,
                                      set(req.bbox_ids) if req.bbox_ids is not None else None,
                                      req.since, req.until, req.max_points)
        return RecordingIntegration(**out)

    async def recording_log(self, req: RecordingLogQuery) -> RecordingLog:
        out = await asyncio.to_thread(self.archive.log, req.name, req.columns,
                                      req.since, req.until, req.max_points)
        return RecordingLog(**out)

    async def recording_events(self, req: RecordingEventsQuery) -> RecordingEvents:
        out = await asyncio.to_thread(self.archive.events, req.name,
                                      set(req.kinds) if req.kinds else None,
                                      req.since, req.until, req.limit)
        return RecordingEvents(**out)

    async def recording_detections(self, req: RecordingDetectionsQuery) -> RecordingDetections:
        out = await asyncio.to_thread(self.archive.detections, req.name, req.since, req.until,
                                      req.max_points)
        return RecordingDetections(**out)

    async def recording_detection(self, req: RecordingDetectionQuery) -> RecordingDetection:
        return RecordingDetection(**await asyncio.to_thread(self.archive.detection, req.name, req.index))

    def readout(self) -> ArchiveReadout:
        return ArchiveReadout(root_folder=str(self.archive.root),
                              folders=[str(r) for r in self.archive.roots],
                              n_recordings=len(self.archive.names()))


def _summary(model, data: dict):
    """A summary dict -> its payload, with the `_iso` twins of each time filled in."""
    return model(**data, **{f"{k}_iso": iso(data.get(k)) for k in ("modified", "start", "end")
                            if f"{k}_iso" in model.model_fields})
