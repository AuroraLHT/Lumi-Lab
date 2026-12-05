"""Storage payloads.

StorageRequest previously existed in three hand-maintained copies that had already
drifted: the pydantic model in api/models.py (no force_rewrite), the
StorageMessageQueueClient.start_storage signature (has it), and the dict the
server destructured -- which had to defensively backfill missing keys. One model now.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from .chamber import LogSeries
from .common import ServerStateBase


class StorageRequest(BaseModel):
    #: The recording's name: the file is `<project_name>.hdf5`. The experiment driver
    #: passes "<sample>_<project>_<uuid>" and the project itself in `context`; the
    #: file's /meta/request keeps this as `recording_name` and the project as
    #: `project_name`.
    project_name: str
    save_frame: bool = False
    save_ai: bool = False
    save_log: bool = False
    save_integration: bool = False
    force_rewrite: bool = False
    #: The RHEED beam energy for this recording, keV, stored in the file. Nothing reads
    #: it off the gun, so it is whatever the caller says; None = the lab's usual
    #: (`rheed.energy_kev` in settings).
    rheed_energy_kev: float | None = Field(default=None, gt=0, le=200)
    #: Free text kept with the recording ("second try, new target"), and who ran it.
    note: str | None = Field(default=None, max_length=4000)
    operator: str | None = Field(default=None, max_length=200)
    #: How long the caller expects to record, s. Only sizes the free-space check at
    #: start (a recording is refused if it would leave the disk under
    #: storage.tiering.start_floor); nothing stops at this time. None = the configured
    #: default (storage.tiering.default_expected_duration_s, 2 h).
    expected_duration_s: float | None = Field(default=None, gt=0, le=7 * 86400)
    #: Time-lapse: keep one camera frame (and detection pattern) every this many
    #: seconds; 0 = every frame up to the 5 fps cap. Changed during the recording by
    #: set_frame_interval.
    frame_interval_s: float = Field(default=0.0, ge=0, le=3600)
    #: What the caller knows that storage cannot ask anyone for: the experiment
    #: driver puts the project, substrate, sample, pixel and task here. Stored as JSON
    #: in /meta/experiment.
    context: dict = {}


class FrameInterval(BaseModel):
    interval_s: float = Field(
        ge=0, le=3600, description="Keep one camera frame (and detection pattern) every this many "
                                   "seconds (time-lapse, e.g. 600 for one every 10 min); 0 = every "
                                   "frame up to the 5 fps cap")


class RecordingEventIn(BaseModel):
    """Something that happened during a recording, kept in its /events."""

    kind: str = Field(min_length=1, max_length=64,
                      description="task_started, task_finished, note, ... -- a short tag")
    message: str = Field(default="", max_length=4000)
    detail: dict = {}
    #: Epoch seconds; None = when storage receives it.
    time: float | None = None


class StorageStatus(BaseModel):
    ok: bool
    message: str = ""
    project_name: str | None = None
    path: str | None = None


class DiskSpace(BaseModel):
    """Free space on the disk new recordings are written to.

    Measured every storage.tiering.check_every_s (60 s), not per heartbeat, and
    rounded -- bytes to the GB, the fraction to 0.1 % -- so the state changes a few
    times an hour while recording instead of every heartbeat (see StorageReadout).
    """

    folder: str | None = None
    free_bytes: int | None = None
    total_bytes: int | None = None
    free_fraction: float | None = None
    #: ok; low = under storage.tiering.low_free (10 %): old recordings are moved off
    #: if tiering is enabled; critical = under start_floor (5 %): no new recording
    #: starts; frames_off = under frames_off (2 %): a recording keeps everything but
    #: its camera frames. unknown = not measured yet.
    level: Literal["ok", "low", "critical", "frames_off", "unknown"] = "unknown"


class TieringStatus(BaseModel):
    """The node's mover: recordings going from the hot folder to the archive."""

    #: storage.tiering.enabled: the node moves recordings on its own.
    enabled: bool = False
    state: Literal["idle", "moving"] = "idle"
    #: routine (older than age_days, once a day) or low_space, while moving.
    pass_kind: str | None = None
    #: The file being copied now.
    moving: str | None = None
    #: "<name>: moved <from> -> <to> (<GB>, <s>)", and when.
    last_move: str | None = None
    last_move_time: float | None = None
    last_error: str | None = None
    #: The local date of the last completed routine pass, ISO.
    last_routine: str | None = None


class StorageReadout(BaseModel):
    is_storing: bool = False
    #: The format new recordings are written in (lumi.storage.v2).
    format_version: int = 2
    project_name: str | None = None
    path: str | None = None
    # Storage is a consumer of the other nodes, so it can be up but unable to
    # record because a source is down. Surface that rather than failing opaquely.
    deps_available: dict[str, bool] = {}
    disk: DiskSpace = DiskSpace()
    tiering: TieringStatus = TieringStatus()
    #: The recording in progress is not keeping camera frames: the disk is under
    #: storage.tiering.frames_off (or filled up). Back on above frames_on.
    frames_paused: bool = False
    #: A write in the recording in progress failed for lack of space; that data is
    #: lost, the recording goes on.
    disk_full: bool = False
    #: The recording in progress is paused (pause_recording): no frames, detections
    #: or integrations kept; events and the chamber log still are.
    paused: bool = False
    #: The recording in progress keeps a frame every this many seconds (0 = all).
    frame_interval_s: float = 0.0
    # There is deliberately no frame counter here. `n_frames` used to be declared and
    # never assigned, so every heartbeat advertised a number that was always null and
    # every client had to write code for a value that never arrived.
    #
    # A progress count is still wanted, but not on this model: capability state rides
    # the 2s heartbeat, and `NodeRegistry.on_heartbeat` emits `state_changed` whenever
    # the blob differs from the previous one. Every field here is stable for the
    # duration of a recording, so events fire on real transitions only. A value that
    # ticks every 2s would turn the registry into a 0.5 Hz event pump, waking every
    # connected client for the length of a growth. When the counter is built it should
    # ride the getState() control call and be polled by whoever is actually looking.


class StorageState(StorageReadout, ServerStateBase):
    # Wire state = server lifecycle (ServerStateBase) + the recorder's readout.
    pass


# --- archive: reading finished recordings back ---------------------------------------
# A recording is named by its file stem, which is exactly `record.record_name` in
# growth.db -- so a history view goes list_records (experiment node) -> the name ->
# these. Every time is epoch seconds with an `_iso` twin, as in the growth.db payloads.


class ListRecordings(BaseModel):
    search: str | None = None
    limit: int = Field(default=100, ge=1, le=1000)
    offset: int = Field(default=0, ge=0)


class RecordingSummary(BaseModel):
    name: str
    size_bytes: int
    modified: float
    modified_iso: str | None = None
    #: The file the storage node is writing right now. Its contents cannot be read back
    #: until the recording stops, so the counts below are absent for it.
    recording: bool = False
    #: Rows actually written. A dataset is pre-allocated in blocks, so its shape
    #: over-counts; these are the recorder's own `size` counters.
    n_frames: int | None = None
    n_log_rows: int | None = None
    n_integrations: int | None = None
    #: First and last frame (or log row, for a recording without frames).
    start: float | None = None
    end: float | None = None
    start_iso: str | None = None
    end_iso: str | None = None
    #: Why the file could not be summarised, if it could not -- a crashed recording
    #: can leave one the HDF5 library refuses to open. Listed rather than hidden.
    error: str | None = None
    #: The RHEED beam energy, keV. Stored in the file since recordings began keeping it;
    #: for an older file it is the lab's configured default, and `rheed_energy_recorded`
    #: is false to say so.
    rheed_energy_kev: float | None = None
    rheed_energy_recorded: bool = False
    #: 1 = the text-celled layout written before November 2026; 2 = lumi.storage.v2.
    format_version: int | None = None
    n_detections: int | None = None
    #: v2 only below. `complete` is false for a recording that was interrupted (or is
    #: still being written) -- everything flushed before that point is readable.
    n_events: int | None = None
    complete: bool | None = None
    note: str | None = None
    operator: str | None = None
    #: Where the file is: "hot" (the folder recordings are written to) or "archive" (a
    #: folder old ones were moved to), and that folder.
    location: str | None = None
    folder: str | None = None


class RecordingList(BaseModel):
    recordings: list[RecordingSummary] = []
    total: int = 0


class RecordingName(BaseModel):
    name: str


class IntegrationBox(BaseModel):
    bbox_id: int
    center_x: float
    center_y: float
    width: float
    height: float


class IntegrationBoxSpan(IntegrationBox):
    """One geometry a box had, and when: boxes can be moved or added mid-recording."""

    t_from: float
    #: None = it kept this geometry to the end.
    t_to: float | None = None


class RecordingInfo(RecordingSummary):
    frame_shape: list[int] | None = None
    frame_dtype: str | None = None
    #: One entry per frame, so a scrubber can map a time to a frame index.
    frame_times: list[float] = []
    log_columns: list[str] = []
    #: Each box's first geometry; `box_history` has every change.
    boxes: list[IntegrationBox] = []
    box_history: list[IntegrationBoxSpan] = []
    #: Every dataset in the file -> rows written, for anything not covered above.
    datasets: dict[str, int] = {}
    #: v2: the snapshots taken at start, by source -- request, experiment, chamber,
    #: camera, integrator, detection. Each is that node's own state, as JSON.
    meta: dict = {}
    #: The file's root attributes: format, provenance (lumi_commit, contract_hash,
    #: host, h5py, hdf5), rheed_energy_kev, start/end/closed and the counts.
    attrs: dict[str, str | int | float | bool] = {}
    detection_classes: list[str] = []


class RecordingFrameQuery(BaseModel):
    name: str
    index: int = Field(ge=0)


class RecordingFrameMeta(BaseModel):
    """Headers for a recorded frame. The body is the np.save buffer (Codec.NPY)."""

    name: str
    index: int
    n_frames: int
    time: float | None = None
    time_stamp: str | None = None
    dtype: str | None = None
    shape: list[int] | None = None


class RecordingJpegQuery(RecordingFrameQuery):
    """A recorded frame as a JPEG, for looking at.

    The frames are 12-bit; a JPEG is 8. `low`/`high` are the raw values mapped to black
    and white. Left out, they are fixed per recording (sampled once across its frames),
    not per frame -- per-frame scaling makes the pattern flicker while scrubbing and
    hides exactly the intensity changes a growth is judged by.
    """

    low: float | None = None
    high: float | None = None
    gamma: float = Field(default=1.0, gt=0)
    #: Downscale to at most this width, e.g. for a thumbnail strip.
    max_width: int | None = Field(default=None, ge=16)
    quality: int = Field(default=85, ge=10, le=100)


class RecordingJpegMeta(BaseModel):
    """Headers for a recorded frame as JPEG. The body is the JFIF buffer (Codec.RAW)."""

    name: str
    index: int
    n_frames: int
    time: float | None = None
    time_stamp: str | None = None
    width: int
    height: int
    #: The mapping actually applied, so a UI can show it and hold it steady.
    low: float
    high: float


class RecordingIntegrationQuery(BaseModel):
    name: str
    #: None means every box.
    bbox_ids: list[int] | None = None
    since: float | None = None
    until: float | None = None
    max_points: int = Field(default=4000, ge=2, le=200_000)


class IntegrationTrace(IntegrationBox):
    """One box's intensity over the recording -- where the RHEED oscillations are."""

    time: list[float] = []
    mean: list[float] = []
    max: list[float] = []
    min: list[float] = []
    n_points: int = 0
    stride: int = 1


class RecordingIntegration(BaseModel):
    name: str
    traces: list[IntegrationTrace] = []


class RecordingLogQuery(BaseModel):
    name: str
    #: Log column names; None means lumi.contracts.payloads.chamber.DEFAULT_LOG_COLUMNS.
    columns: list[str] | None = None
    since: float | None = None
    until: float | None = None
    max_points: int = Field(default=2000, ge=2, le=100_000)


class RecordingLog(LogSeries):
    name: str


class RecordingEventsQuery(BaseModel):
    name: str
    #: Only these kinds; None = all.
    kinds: list[str] | None = None
    since: float | None = None
    until: float | None = None
    #: The last `limit` that match.
    limit: int = Field(default=1000, ge=1, le=100_000)


class RecordingEvent(BaseModel):
    time: float
    time_iso: str | None = None
    kind: str
    message: str = ""
    detail: dict = {}


class RecordingEvents(BaseModel):
    name: str
    #: How many matched, before `limit`.
    total: int = 0
    events: list[RecordingEvent] = []


class RecordingDetectionsQuery(BaseModel):
    name: str
    since: float | None = None
    until: float | None = None
    max_points: int = Field(default=4000, ge=2, le=200_000)


class RecordingDetections(BaseModel):
    """The detector's output over the recording: per detection, its time, how many
    boxes it found and the classifier's score for each class."""

    name: str
    n_detections: int = 0
    stride: int = 1
    #: Detection index in the file, for recording_detection.
    index: list[int] = []
    time: list[float] = []
    n_boxes: list[int] = []
    classes: list[str] = []
    classification: dict[str, list[float | None]] = {}


class RecordingDetectionQuery(BaseModel):
    name: str
    index: int = Field(ge=0)


class RecordedBox(BaseModel):
    """A detected box, in pattern coordinates: add the crop's x/y for the frame."""

    bbox_id: int
    x0: float
    y0: float
    x1: float
    y1: float
    label: int
    score: float
    #: The tracker's id for this streak; -1 if none (and always in v1 files).
    track: int = -1


class RecordedCrop(BaseModel):
    x: int
    y: int
    width: int
    height: int


class RecordingDetection(BaseModel):
    name: str
    index: int
    n_detections: int
    time: float | None = None
    uuid: str = ""
    #: The part of the frame the detector saw; None in v1 files.
    crop: RecordedCrop | None = None
    classification: dict[str, float | None] = {}
    boxes: list[RecordedBox] = []


class ArchiveReadout(BaseModel):
    #: Where new recordings are written, searched first.
    root_folder: str | None = None
    #: Every folder searched, root_folder first, then the archive folders.
    folders: list[str] = []
    n_recordings: int | None = None


class ArchiveState(ArchiveReadout, ServerStateBase):
    # Wire state = server lifecycle (ServerStateBase) + the archive's readout.
    pass
