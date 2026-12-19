"""Experiment-driver payloads: PLD deposition sequencing, substrate/pixel
bookkeeping, and the growth database.

Ported from ~/Projects/OperationsNotebooks/src/manager.py (BaseExperimentManager /
SingleDepoExperimentManager / PixelExperimentManager), which drove real growths from
a notebook against a since-retired client API and blocked on real terminal input for
anything a human had to physically do or read. Here that becomes two mechanisms
instead of a monolithic `perform_experiment` RPC:

- Ops that can run long (a temperature ramp, a deposition) return immediately and
  are tracked via `state.current_task`, exactly like CHAMBER.MI_MODE already does
  for a submitted command script -- a handler is one inline `await`, so nothing that
  can take minutes may sit inside an op and still expect its caller's RPC timeout to
  hold.
- Ops that need a human to act or read something physical (laser energy meter,
  substrate swap, camera gain, a visual pixel-position check) are split into a
  `begin_*` that returns immediately and sets `state.pending_confirmation`, and a
  `confirm_*` (or the generic `confirm`) that resolves it once the value/decision is
  in. The `id` on PendingConfirmation exists so a stale confirm can't resolve a gate
  that has since moved on.

The canned recipes (`perform_experiment` and friends) are deliberately NOT ops here --
they are plain client-side Python in `lumi.experiment.recipes`, composed from these
primitives, so a notebook user can edit/recombine them freely rather than being stuck
with one fixed server-side sequence.
"""

from __future__ import annotations

from typing import Literal

from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator
from lumi.contracts.payloads.pld import LASER_RATE_MAX_HZ

from .chamber import LogEntry
from .common import ServerStateBase

# Request payloads reject unknown fields: a mistyped argument
# (`start_mi_logging(filename=...)` for `file_name`) is silently dropped by
# pydantic's default and the op then runs with the default value and no error.
# Forbidding extras turns that into a ValidationError at the call site.
_STRICT = ConfigDict(extra="forbid")

# Ack/Empty are reused from .common, not redefined here -- every other contract
# (chamber, storage, rheed) imports the same two models rather than growing its own.


# --- pending confirmation / task tracking -----------------------------------


class PendingConfirmation(BaseModel):
    id: str
    kind: str  # "proceed" | "laser_power" | "mask_center_alignment" | "mask_center_check"
    # | "rheed_gain" | "rheed_emission" | "pixel_check" | "fiducial_role" | "pressure"
    message: str
    requested_at: float


class CurrentTask(BaseModel):
    id: str
    kind: str  # "to_temperature" | "cool_down" | "perform_deposition" | "perform_preablation" | "anneal"
    # | "auto_align_center_mask"
    started_at: float
    detail: dict = {}


class FinishedTask(BaseModel):
    """The last long-running op to finish, and how: TaskEvent's `finished_task` and
    `task_result`, kept in the readout for a client that polls state rather than
    reading the update channel (an MCP agent)."""

    task: CurrentTask
    #: `ok`, and `error` / `aborted` when not ok; otherwise the op's own result
    #: (fire_laser_test's meter average and source_mj, ...).
    result: dict
    finished_at: float


class RheedStandbyInfo(BaseModel):
    """The RHEED gun in standby (rheed_standby): what a UI shows with Resume."""

    filament_ma: float
    emission_ua: float | None = None
    #: The working filament current rheed_resume returns to, and its emission then.
    working_ma: float | None = None
    working_emission_ua: float | None = None
    #: Epoch s it went to standby.
    since: float


class RheedSearch(BaseModel):
    """rheed_on's open emission search, whoever judges it: what a UI shows with Stop
    here (finish_rheed_on at a step) and Abort (rheed_off)."""

    judge: str  # "agent" | "person"
    started_at: float
    #: Each step tried: filament_ma, emission_ua, and with a RHEED camera the image's
    #: pixel statistics (rheed_signal, rheed_noise, rheed_headroom, ...: frame_intensity).
    steps: list[dict] = Field(default_factory=list)
    #: What the last step did to the emission and the intensity (a hint, not the decision).
    saturation: str | None = None
    filament_max_ma: float | None = None


class RheedBoxInfo(BaseModel):
    """An integration box an agent drew (add_rheed_box). Its trace is rheed.integrator's."""

    label: str = ""
    stft: bool = False
    x: int
    y: int
    width: int
    height: int


class TaskEvent(BaseModel):
    """Pushed on the update channel whenever pending_confirmation, current_task or
    rheed_search changes -- a client that is already connected does not have to poll state in a
    loop to notice a gate opened or a long-running op finished.

    `pending_confirmation`, `current_task` and `rheed_search` are always a full
    snapshot as of this event, so None means there is none, not "unchanged". `task_result` is
    set only on the one event of a long-running op finishing, with `finished_task`
    naming the op."""

    pending_confirmation: PendingConfirmation | None = None
    current_task: CurrentTask | None = None
    task_result: dict | None = None
    #: The task `task_result` belongs to, set alongside it -- `current_task` is
    #: already None by then.
    finished_task: CurrentTask | None = None
    rheed_search: RheedSearch | None = None
    #: The RHEED gun's standby (rheed_standby), else None: full as of this event.
    rheed_standby: RheedStandbyInfo | None = None
    #: The RHEED boxes agents drew (ids from 1000): the full set as of this event.
    rheed_boxes: dict[int, RheedBoxInfo] = Field(default_factory=dict)


class TaskAck(BaseModel):
    """Acknowledges a long-running op was started. Its completion is observed via
    state.current_task clearing (the outcome is then state.last_task, with this id),
    or a TaskEvent with task_result set."""

    ok: bool = True
    task_id: str


# --- browsing growth.db: one query shape, one page shape ---------------------
#
# Every list_* request inherits ListQuery and every list_* response carries a
# PageInfo, so a data-management client learns the paging and filtering rules once
# instead of per entity. Timestamps are epoch seconds on the wire, and each one is
# accompanied by an `_iso` twin: both are renderings of a single stored column, so a
# UI gets something sortable and something printable without parsing, and there is
# no second copy to fall out of step.


class ListQuery(BaseModel):
    """Filtering and paging, shared by every list_* op.

    `since`/`until` are epoch seconds and bound the entity's creation time (a step's
    start time). They are converted once, server-side, to whatever the table actually
    stores -- a caller never has to know that `step` holds epoch floats while
    everything else holds UTC text.
    """

    limit: int = 100
    offset: int = 0
    #: Epoch seconds, inclusive. `since=<start of month>` is the "registered this
    #: month" filter; leaving both unset means no time bound at all. Rows written
    #: before their table had a timestamp column match neither bound -- "grown in
    #: September" should not quietly include a growth whose date nobody recorded --
    #: so drop the window to see them.
    since: float | None = None
    until: float | None = None
    #: "desc" (newest first, the default a UI wants) or "asc".
    order: str = "desc"
    #: Case-insensitive substring match across that entity's descriptive columns --
    #: name, uuid, material, and so on. See GrowthDB._TABLES for which.
    search: str | None = None
    #: Retired rows are hidden by default. Nothing is ever deleted, so this is how a
    #: UI offers "show removed".
    include_retired: bool = False


class PageInfo(BaseModel):
    """What a pager needs that the returned rows do not say: how many matched in
    total, and which slice of them this is."""

    total: int = 0
    limit: int = 100
    offset: int = 0
    #: A real field rather than a Python-side property, so the web client sees it too
    #: -- a derived value that only exists on one of two generated clients is a bug
    #: waiting to be found by whichever one goes without.
    has_more: bool = False


# --- substrate / pixel bookkeeping ------------------------------------------


class PixelPosition(BaseModel):
    index: int
    # Offset in mm along the substrate's pixel axis, 0 = substrate center. Converted
    # to a mask/RHEED gun position via PLDChamberConfiguration -- see
    # BaseExperimentManager._pixel_to_mask_position/_pixel_to_rheed_position.
    position: float
    mask_position: float | None = None
    rheed_position: float | None = None
    accessible: bool = True


class SubstrateInfo(BaseModel):
    substrate_id: int
    substrate_uuid: str
    materials: str = ""
    orientation: str = ""
    width: float = 0.0
    height: float = 0.0
    thickness: float = 0.0
    pixel_spacing: float | None = None
    positions: list[PixelPosition] = []
    current_pixel_index: int | None = None
    substrate_name: str | None = None
    manufacturer: str | None = None
    manufacture_date: str | None = None
    #: "active" or "retired". Retired substrates are hidden from list_substrates but
    #: keep every step, sample and measurement recorded against them.
    state: str = "active"
    #: When the substrate was registered. NULL on rows registered before the column
    #: existed -- that reads as "not recorded", never as a fabricated date.
    created_at: float | None = None
    created_at_iso: str | None = None


class SubstrateId(BaseModel):
    substrate_id: int


class RegisterProject(BaseModel):
    project_name: str
    description: str = ""


class ProjectId(BaseModel):
    project_id: int


class ProjectInfo(BaseModel):
    project_id: int
    project_name: str
    description: str | None = None
    created_at: float | None = None
    created_at_iso: str | None = None
    state: str = "active"


class ProjectList(BaseModel):
    projects: list[ProjectInfo] = []
    page: PageInfo = PageInfo()


class UpdateProject(BaseModel):
    project_id: int
    project_name: str | None = None
    description: str | None = None


class RetireProject(BaseModel):
    project_id: int
    retire: bool = True


# --- experiment / record: the growth rows and the files they produced ----------


class ExperimentId(BaseModel):
    experiment_id: int


class ExperimentInfo(BaseModel):
    """One recorded growth. The measured values (`temperature`, `pressure`,
    `laser_power`) are what a person read off an instrument, which is exactly why
    update_experiment exists -- a mistyped pressure is a correction, not a rewrite of
    what happened."""

    experiment_id: int
    experiment_uuid: str | None = None
    substrate_id: int | None = None
    project_id: int | None = None
    is_pixel: bool = False
    pixel_location: int | None = None
    temperature: float | None = None
    pressure: float | None = None
    laser_power: float | None = Field(None, description="Laser pulse energy at the exit port, mJ (named laser_power for the database)")
    laser_pulse_rate: float | None = None
    target_material: str | None = None
    num_pulse: int | None = None
    do_preablation: bool = False
    preablation_pulse: int | None = None
    preablation_frequency: int | None = None
    before_experiment_waittime: float | None = None
    after_experiment_waittime: float | None = None
    ramp_rate: float | None = None
    pyrometer_emissivity: float | None = Field(
        None, description="The back pyrometer's emissivity when this was recorded: `temperature` "
                          "is only comparable between growths at the same emissivity (0.65 before "
                          "experiment 23, 0.262 since)")
    laser_source_energy: float | None = Field(
        None, description="The excimer's energy set point, mJ, worked out from the day's laser test")
    laser_meter_ratio: float | None = Field(
        None, description="The day's laser test: meter energy / source energy")
    sequence_name: str | None = Field(None, description="Grown by this sequence (run_sequence), if any")
    sequence_version: int | None = None
    sequence_hash: str | None = None
    sequence_run_id: str | None = Field(None, description="The run: its layers share it")
    created_at: float | None = None
    created_at_iso: str | None = None
    state: str = "active"


class ExperimentList(BaseModel):
    experiments: list[ExperimentInfo] = []
    page: PageInfo = PageInfo()


class ListExperiments(ListQuery):
    substrate_id: int | None = None
    project_id: int | None = None


class UpdateExperiment(BaseModel):
    experiment_id: int
    project_id: int | None = None
    temperature: float | None = None
    pressure: float | None = None
    laser_power: float | None = Field(None, description="Laser pulse energy at the exit port, mJ (named laser_power for the database)")
    laser_pulse_rate: float | None = None
    target_material: str | None = None
    num_pulse: int | None = None
    ramp_rate: float | None = None
    pyrometer_emissivity: float | None = Field(None, gt=0, le=1)


class RetireExperiment(BaseModel):
    experiment_id: int
    retire: bool = True


class RecordId(BaseModel):
    record_id: int


class RecordInfo(BaseModel):
    record_id: int
    record_uuid: str | None = None
    experiment_id: int | None = None
    record_name: str | None = None
    created_at: float | None = None
    created_at_iso: str | None = None
    state: str = "active"


class RecordList(BaseModel):
    records: list[RecordInfo] = []
    page: PageInfo = PageInfo()


class ListRecords(ListQuery):
    experiment_id: int | None = None


class UpdateRecord(BaseModel):
    record_id: int
    record_name: str | None = None
    experiment_id: int | None = None


class RetireRecord(BaseModel):
    record_id: int
    retire: bool = True


# --- growth: what was grown, as it happened -----------------------------------


class GrowthTrainInfo(BaseModel):
    """One fire, read off the chamber as it started and as it ended."""

    train_id: int
    seq: int = Field(0, description="Order within the growth, from 0")
    kind: str = Field("deposition", description="deposition (shutter away, part of a layer) or "
                                                "preablation (shutter in front)")
    layer_id: int | None = None
    step_id: int | None = Field(None, description="The journal step of the op that fired it; None for a "
                                                  "sequence's trains (the run fired them: see the growth's "
                                                  "run_id, and each layer's sequence_layer step)")
    target_id: str | None = None
    material: str | None = None
    pulses_requested: int | None = None
    pulses_fired: int = 0
    rate_hz: float | None = None
    started_at: float | None = None
    ended_at: float | None = None
    sample_angle: float | None = Field(None, description="deg, as the fire started")
    mask_start: float | None = None
    mask_end: float | None = None
    temperature_start: float | None = None
    temperature_end: float | None = None
    pressure_start: float | None = None
    pressure_end: float | None = None
    excimer_mj: float | None = Field(None, description="The excimer's measured average as it ended, mJ")
    ok: bool = True


class GrowthLayerInfo(BaseModel):
    """One material of the film: consecutive deposition fires on it, merged."""

    layer_id: int
    growth_id: int
    seq: int = Field(0, description="Bottom-up within the growth, from 0")
    step_id: int | None = Field(None, description="The journal step that grew it (sequence_layer or "
                                                  "the first perform_deposition)")
    legacy_experiment_id: int | None = Field(
        None, description="The experiment row it was, or was also written as")
    target_id: str | None = None
    material: str | None = None
    num_pulse: int = 0
    rate_hz: float | None = None
    meter_mj: float | None = Field(None, description="Laser pulse energy at the meter, mJ")
    source_mj: float | None = Field(None, description="The excimer's energy set point, mJ")
    started_at: float | None = None
    started_at_iso: str | None = None
    ended_at: float | None = None
    temperature: float | None = Field(None, description="C, at its first fire")
    pressure: float | None = Field(None, description="Torr, at its first fire")
    sample_angle: float | None = None
    mask_position: float | None = None
    temperature_min: float | None = None
    temperature_max: float | None = None
    pressure_min: float | None = None
    pressure_max: float | None = None


class MaintenanceRef(BaseModel):
    """A maintenance entry, in short: what get_growth names as done since a growth."""

    maintenance_id: int
    equipment: str
    kind: str
    occurred_at: float
    occurred_at_iso: str | None = None
    title: str | None = None


class GrowthInfo(BaseModel):
    """One growth: a sequence run, the depositions made on one sample (until it is
    finished, another sample is grown on, or 12 h pass with no fire; however many
    recordings), or fires made outside Lumi's ops ('manual'). Written by the driver as
    the chamber fires; `layers` bottom-up, `trains` (get_growth) in firing order."""

    growth_id: int
    growth_uuid: str = ""
    kind: str = Field("deposition", description="deposition, sequence or manual")
    sample_id: int | None = None
    substrate_id: int | None = None
    pixel_index: int | None = None
    project_id: int | None = None
    sequence_name: str | None = None
    sequence_version: int | None = None
    sequence_hash: str | None = None
    run_id: str | None = None
    request: dict = Field(default_factory=dict, description="What was asked: the ops that made it, "
                                                            "the heater's goal and ramp at the start")
    started_at: float | None = None
    started_at_iso: str | None = None
    ended_at: float | None = None
    ended_at_iso: str | None = None
    outcome: str = Field("running", description="running, ok, failed, cancelled; interrupted = the node "
                                                "stopped under it; migrated = rebuilt from experiment rows")
    message: str | None = None
    is_dryrun: bool = False
    no_sample: bool = Field(False, description="A rehearsal with no sample loaded")
    sample_zero: float | None = Field(None, description="pld-service's sample zero at the start (raw deg)")
    pyrometer_emissivity: float | None = None
    laser_test_id: int | None = None
    laser_meter_ratio: float | None = None
    laser_source_mj: float | None = None
    laser_meter_mj: float | None = None
    total_pulses: int = Field(0, description="Deposition pulses, all layers")
    actor: str | None = None
    notes: str | None = None
    state: str = "active"
    recordings: list[str] = Field(default_factory=list, description="Recording names (storage finds them)")
    layers: list[GrowthLayerInfo] = Field(default_factory=list)
    n_trains: int = Field(0, description="Laser trains in it, pre-ablations included")
    trains: list[GrowthTrainInfo] = Field(
        default_factory=list, description="get_growth only: list_growths leaves it empty (see n_trains)")
    maintenance_since: list[MaintenanceRef] = Field(
        default_factory=list,
        description="Chamber maintenance done after this growth started (list_maintenance), oldest "
                    "first: its readings from that equipment are on the calibration before each")


class GrowthList(BaseModel):
    growths: list[GrowthInfo] = []
    page: PageInfo = PageInfo()


class ListGrowths(ListQuery):
    sample_id: int | None = None
    substrate_id: int | None = None
    project_id: int | None = None
    kind: str | None = None
    run_id: str | None = None
    outcome: str | None = None


class GrowthId(BaseModel):
    growth_id: int


class UpdateGrowth(BaseModel):
    """What a person corrects on a growth: what it is filed under, and notes. What
    happened (layers, trains) is the recorder's."""

    growth_id: int
    project_id: int | None = None
    notes: str | None = None
    pyrometer_emissivity: float | None = Field(None, gt=0, le=1)


class RetireGrowth(BaseModel):
    growth_id: int
    retire: bool = True


class RegisterSubstrate(BaseModel):
    materials: str = ""
    orientation: str = ""
    width: float = 0.0
    height: float = 0.0
    thickness: float = 0.0
    substrate_name: str | None = None
    manufacturer: str | None = None
    manufacture_date: str | None = None
    # Even spacing (mm) between pixel positions, generated outward from the
    # substrate center -- mutually exclusive with `positions` (explicit offsets).
    pixel_spacing: float | None = None
    positions: list[float] = []


class ResumeSubstrate(BaseModel):
    substrate_id: int


class CurrentSubstrateResponse(BaseModel):
    substrate: SubstrateInfo | None = None


class UpdateSubstrate(BaseModel):
    """Correct a registered substrate. Every field is optional; only the ones set are
    written, so a request carrying just `width` changes only the width."""

    #: None means the substrate currently loaded on the chamber.
    substrate_id: int | None = None
    materials: str | None = None
    orientation: str | None = None
    thickness: float | None = None
    substrate_name: str | None = None
    manufacturer: str | None = None
    manufacture_date: str | None = None
    # Geometry. These re-derive `positions` and therefore every pixel index, so they
    # are refused once the substrate has a recorded growth -- see the op's doc.
    width: float | None = None
    height: float | None = None
    pixel_spacing: float | None = None
    positions: list[float] | None = None


class ReopenPosition(BaseModel):
    #: None reopens the most recently finished position.
    index: int | None = None
    #: Reopen even though a growth is recorded there. The recorded growth still wins
    #: on the next resume_substrate, which rebuilds progress from the experiment table.
    force: bool = False


class ReopenResult(BaseModel):
    index: int
    substrate: SubstrateInfo | None = None


class ListSubstrates(ListQuery):
    materials: str | None = None


class SubstrateSummary(BaseModel):
    substrate_id: int
    substrate_uuid: str = ""
    substrate_name: str | None = None
    materials: str = ""
    orientation: str = ""
    width: float = 0.0
    pixel_spacing: float | None = None
    num_positions: int = 0
    #: Positions with a recorded growth -- `num_positions - num_used` are left.
    num_used: int = 0
    state: str = "active"
    #: When it was registered. NULL on rows registered before the column existed.
    created_at: float | None = None
    created_at_iso: str | None = None


class SubstrateList(BaseModel):
    substrates: list[SubstrateSummary] = []
    page: PageInfo = PageInfo()


class RetireSubstrate(BaseModel):
    substrate_id: int
    #: False restores a retired substrate.
    retire: bool = True


class TargetMap(BaseModel):
    targets: dict[str, str] = {}


class TargetId(BaseModel):
    target_id: str


class TargetName(BaseModel):
    target_name: str


class CurrentTarget(BaseModel):
    """The carousel position the chamber log reports."""

    #: `TG No.` as logged: counts from 0, so 0 is A, 5 is F, 6 is Clear, 7 is Monitor.
    tg_no: int
    #: The slot letter (A-F, Clear, Monitor); None if no target_mapper entry maps tg_no.
    target_id: str | None = None
    #: The material in that slot (pld-service's target_names; PLDconfig.ini under legacy MI mode).
    target_name: str | None = None


class FinishCurrentPixel(BaseModel):
    material: str | None = None
    thickness: float | None = None


# --- chamber reads -----------------------------------------------------------


class PressureReading(BaseModel):
    pressure: float
    gauge: str | None = None


class TemperatureReading(BaseModel):
    temperature: float


class ValveStatus(BaseModel):
    valves: dict[str, bool] = {}


class MfcQuery(BaseModel):
    mfc_id: str


class MfcStatus(BaseModel):
    mfc_id: str
    set: float
    monitor: float


class PumpStatus(BaseModel):
    pumps: dict[str, bool] = {}


class MotorFree(BaseModel):
    free: bool


class MaskPosition(BaseModel):
    position: float


class CheckLogging(BaseModel):
    model_config = _STRICT
    # How long to wait for the newest chamber-log row to advance before calling
    # the log stale. Must exceed the controller's `Log Interval` (powers up at
    # 60s; start_mi_logging(1) drops it to 1s).
    timeout_s: float = 5.0


class CheckMiMode(BaseModel):
    model_config = _STRICT
    #: How long to wait for PASCAL to run the no-op probe.
    timeout_s: float = Field(default=10.0, gt=0, le=120)


class MiModeStatus(BaseModel):
    #: "on", "off" (the probe did not run in time), or "busy" (another script is
    #: running, so the probe cannot tell).
    status: str
    message: str = ""


class LoggingAlive(BaseModel):
    alive: bool
    # Seconds waited before the newest row advanced -- the full timeout if it
    # never did.
    waited_s: float
    # The last row timestamp seen, for diagnosing a false "not alive".
    last_stamp: str = ""


# --- fast hardware control ---------------------------------------------------


class SetTarget(BaseModel):
    # No rotation/twist mode: set_target always leaves both on AUTO. A target that
    # sits still while the laser fires is ablated in one spot, so OFF is not offered.
    target_id: str


class MoveTo(BaseModel):
    position: float


class RheedOn(BaseModel):
    """rheed_on's values for this call; None = the lab's (`[experiment.rheed]`)."""

    hv_kv: float | None = Field(None, gt=0, le=30, description="Beam energy, kV")
    filament_start_ma: float | None = Field(
        None, gt=0, description="Filament current to start the emission search from, mA")
    filament_max_ma: float | None = Field(
        None, gt=0, description="The most the search raises the filament to, mA")
    focus_ma: float | None = Field(None, description="Focus current, mA (depends on the alignment)")
    deflection_x_ma: float | None = Field(None, description="Beam deflection X, mA (depends on the alignment)")
    deflection_y_ma: float | None = Field(None, description="Beam deflection Y, mA (depends on the alignment)")
    judge: Literal["agent", "person", "rule"] | None = Field(
        None, description="Who says when the beam has saturated. agent: stop after filament and "
                          "HV with the search open, for the calling agent to step "
                          "(rheed_emission_step_up) and stop (finish_rheed_on) from the emission "
                          "and the RHEED intensity, no confirmation; person: the same behind a "
                          "rheed_emission pending confirmation; rule: the emission's first two "
                          "digits decide by themselves. None = the lab's setting (agent)")


class FinishRheedOn(BaseModel):
    filament_ma: float | None = Field(
        None, description="The filament current to stay at: one of the tried steps; None = where it is")


class RheedStandby(BaseModel):
    filament_ma: float | None = Field(
        None, description="The standby filament current, mA, within 1000..1500; None = step down from "
                          "1500 mA, 50 mA at a time, until the emission is at most 2 uA")


class RheedGunResult(BaseModel):
    message: str
    #: The gun's readbacks at the end (filament_ma, hv_kv, emission_ua, focus_ma, x_ma, y_ma, on flags).
    gun: dict = Field(default_factory=dict)
    #: rheed_on: the filament current it settled on, and each step it tried: filament_ma,
    #: emission_ua, and with a RHEED camera the image's pixel statistics (frame_intensity).
    filament_ma: float | None = None
    emission_steps: list[dict] = Field(default_factory=list)
    saturation: str | None = None
    #: rheed_on: the values it used (the lab's, with this call's overrides).
    settings: dict = Field(default_factory=dict)
    #: True while the emission search is open (judge agent or person; a person's is
    #: also the pending `rheed_emission`).
    searching: bool = False
    #: Who judges (judged) the search: agent, person or rule.
    judge: str | None = None
    #: rheed_standby: the standby (filament_ma, emission_ua, working_ma,
    #: working_emission_ua, since); None after rheed_resume.
    standby: dict | None = None


class AddRheedBox(BaseModel):
    """An integration box on the RHEED image, in pixels of the camera frame."""

    x: int = Field(..., ge=0, description="Left edge, px")
    y: int = Field(..., ge=0, description="Top edge, px")
    width: int = Field(..., ge=4, description="Width, px (4 at least)")
    height: int = Field(..., ge=4, description="Height, px (4 at least)")
    label: str = Field("", description="What the box is on, e.g. 'specular', '(01) rod', 'background'")
    stft: bool = Field(False, description="Also run the short-time FT over it (oscillation frequency)")


class RemoveRheedBox(BaseModel):
    bbox_id: int = Field(..., description="An agent box's id (from add_rheed_box); the operator's boxes are not removable here")


class RheedBoxResult(BaseModel):
    message: str
    #: The box added or removed.
    bbox_id: int | None = None
    #: Every box on the integrator now: bbox_id -> {x, y, width, height}.
    bboxes: dict[int, dict] = Field(default_factory=dict)
    #: Labels of the agent boxes, by id.
    labels: dict[int, str] = Field(default_factory=dict)


class MoveMask(MoveTo):
    # For this move only; 0 = pld-service's default (50000 p/s, ACC/DEC 1000).
    speed_mm_s: float = Field(0.0, ge=0, description="Mask speed for this move, mm/s (pld-service caps it at 8.33); 0 = default")
    accel_mm_s_per_ms: float = Field(0.0, ge=0, description="Mask ACC/DEC for this move, mm/s per ms (cap 0.833); 0 = default")


class SampleAngle(BaseModel):
    model_config = _STRICT
    # Degrees. For rotate_sample_to this is an absolute stage angle; for
    # rotate_sample_by it is a signed delta from the current angle.
    angle: float


class StartMiLogging(BaseModel):
    model_config = _STRICT
    # Whole seconds between chamber-log rows. The controller powers up at 60; a
    # growth wants 1. An empty file_name lets the driver name the file.
    interval_s: int = 1
    file_name: str = ""


class LoggingStatus(BaseModel):
    file_name: str
    interval_s: int


class PixelIndex(BaseModel):
    index: int


class PixelMoveResult(BaseModel):
    index: int
    mask_position: float
    rheed_position: float


class SetMfcFlow(BaseModel):
    mfc_id: str
    flow: float


class SetMfcControl(BaseModel):
    enabled: bool


class SetPressureSetpoint(BaseModel):
    #: Torr. pld-service picks the regime from it (<= 2e-4 low, 3e-3..1e-1 high).
    pressure: float
    #: Return only once control regulates within `tolerance` of it (a regime switch and
    #: the settling can take minutes), else as soon as pld-service has taken it.
    wait: bool = False
    #: Fraction of the setpoint the reading must come within, for `wait`.
    tolerance: float = 0.1
    #: How long `wait` waits before it gives up (the pressure is left as it is).
    wait_timeout_s: float = 480.0


class SetPressureControl(BaseModel):
    on: bool


class PressureControlResult(BaseModel):
    """Pressure control after set_pressure_control or set_pressure_setpoint, from
    pld-service's state read after its reply."""

    #: off, armed, switching or regulating (PldGas.pressure_control_state).
    state: str
    #: Torr; None with none set (off, armed).
    setpoint: float | None = None
    gauge: str = ""
    #: pld-service's pressure_mode, e.g. "switching to high" or "high (PID)".
    mode: str = ""
    #: High regime: the bypass valve's band (open, middle, close) and what it is doing,
    #: e.g. "turning to close (PID on 2e-02 Torr)" or "steady at close"; "" when not in use.
    bypass_band: str = ""
    bypass_band_state: str = ""
    #: The control gauge's reading, Torr.
    reading: float | None = None
    #: pld-service's reply: what it did, e.g. the regime switch's plan.
    message: str = ""


class StartStorage(BaseModel):
    #: The project the recording belongs to. It becomes the driver's project, as
    #: register_project would make it (registered if new), unless this is a dry run.
    project_name: str
    #: True: nothing is recorded; the result has a record_uuid but no storage_name.
    is_dryrun: bool = False
    # What to record. These map 1:1 onto storage.StorageRequest; the recipe used to
    # hardcode them, which meant a client could not ask for RHEED integrations
    # (save_integration) or overwrite an existing .hdf5 (force_rewrite).
    save_frame: bool = True
    save_ai: bool = True
    save_log: bool = True
    save_integration: bool = True
    force_rewrite: bool = False
    #: The RHEED beam energy, keV, stored with the recording. None = the lab's usual
    #: (`rheed.energy_kev` in the storage node's settings).
    rheed_energy_kev: float | None = Field(default=None, gt=0, le=200)
    #: Kept with the recording: free text, and who ran it (None = the caller's
    #: identity, as the journal records it).
    note: str | None = Field(default=None, max_length=4000)
    operator: str | None = Field(default=None, max_length=200)
    #: Time-lapse from the start: a frame kept every this many seconds; 0 = all
    #: (up to 5 fps). set_storage_frame_interval changes it during the recording.
    frame_interval_s: float = Field(default=0.0, ge=0, le=3600)


class SetStorageFrameInterval(BaseModel):
    interval_s: float = Field(
        ge=0, le=3600, description="Keep one RHEED frame every this many seconds (e.g. 600 = one "
                                   "every 10 min during a long wait); 0 = every frame again")


class StorageResult(BaseModel):
    ok: bool
    record_uuid: str | None = None
    storage_name: str | None = None
    path: str | None = None
    message: str = ""


class EndStorage(BaseModel):
    is_dryrun: bool = False


class FinishExperimentRecord(BaseModel):
    substrate_id: int
    project_id: int
    experiment_uuid: str = Field(default_factory=lambda: str(uuid4()),
                                 description="A new unique id for this row; left out, the driver makes one")
    temperature: float
    pressure: float
    laser_power: float = Field(..., description="Laser pulse energy at the exit port, mJ (named laser_power for the database)")
    laser_repetition_rate: float
    target_material: str
    num_pulse: int
    is_pixel: bool = False
    pixel_index: int | None = None
    storage_name: str | None = None
    record_uuid: str | None = None


class ExperimentRecordId(BaseModel):
    experiment_id: int


# --- long-running automatic ops ----------------------------------------------


class ToTemperature(BaseModel):
    temperature: float
    ramp_rate: float | None = Field(None, gt=0, description="°C/min, heating or cooling. At most the current substrate's limit by area (10 for >= 75 mm², 20 for >= 50 mm², 30 below; 10 with no substrate registered); left out, the limit itself")
    #: True: the task ends when the substrate arrives, and PASCAL takes no other
    #: command until then. False: the task ends once the ramp is set going, leaving
    #: the chamber free for other commands; read the temperature back to know when it
    #: has arrived.
    wait: bool = True


class TurnOffHeatingLaser(BaseModel):
    #: Turn it off even with the substrate still hot. Without this the driver refuses
    #: above experiment.bounds.heating_laser_off_max_temperature (165 C).
    force: bool = False


class CoolDown(BaseModel):
    ramp_rate: float | None = Field(None, gt=0, description="°C/min, heating or cooling. At most the current substrate's limit by area (10 for >= 75 mm², 20 for >= 50 mm², 30 below; 10 with no substrate registered); left out, the limit itself")


class PerformPreablation(BaseModel):
    target_id: str
    num_pulse: int | None = Field(
        None, ge=1, description="Leave out to use the amount set for this target's material "
                                "(set_target_preablation); give it only when the person asked for a different amount")
    frequency: float | None = Field(None, gt=0, description="Hz; left out, the target's set rate")
    is_dryrun: bool = False
    move_mask_to_block_position: bool = True


class PerformDeposition(BaseModel):
    num_pulse: int
    laser_repetition_rate: float = Field(gt=0, le=LASER_RATE_MAX_HZ,
                                         description=f"Hz, at most {LASER_RATE_MAX_HZ:g} (Lumi's soft cap)")
    target_id: str
    is_dryrun: bool = False


class StopDeposition(BaseModel):
    #: Why, in a word or a sentence: it goes into the aborted task's result.
    reason: str = ""


class StopDepositionResult(BaseModel):
    """What stop_deposition did. `laser` is pld-service's StopFire answer ("stop
    sent ...", or "the laser is not firing: nothing sent"). `task_id`/`task_kind` name
    the perform_deposition or perform_preablation it ended, None when none was running;
    by the time this returns that task has ended, aborted."""

    laser: str
    task_id: str | None = None
    task_kind: str | None = None


class CancelTask(BaseModel):
    #: Why: it goes into the cancelled task's result.
    reason: str = ""
    #: Cancel only this task; another one running by then is left alone. None: whatever runs.
    task_id: str | None = None


class CancelTaskResult(BaseModel):
    """What cancel_task did. `task_id`/`task_kind` name the task it ended, None when
    none was running; by the time this returns that task has ended, aborted.
    `chamber` is what was done to the chamber: the laser stopped, the temperature
    held, or nothing."""

    task_id: str | None = None
    task_kind: str | None = None
    chamber: str = ""


class AnnealStep(BaseModel):
    temperature: float
    ramp_rate: float | None = Field(None, gt=0, description="°C/min, heating or cooling. At most the current substrate's limit by area (10 for >= 75 mm², 20 for >= 50 mm², 30 below; 10 with no substrate registered); left out, the limit itself")
    wait_time: float = 0.0


class Anneal(BaseModel):
    steps: list[AnnealStep]


# --- gated ops: laser pulse energy ---------------------------------------------------


class BeginSetLaserPower(BaseModel):
    laser_power: float = Field(..., description="Laser pulse energy at the exit port, mJ (named laser_power for the database)")
    force: bool = False


class LaserPowerSet(BaseModel):
    """What begin_set_laser_power did."""

    ok: bool = True
    message: str = Field("", description="Set (excimer energy and the test it came from), skipped "
                                         "(already set from today's test), or waiting for the meter")
    pending: bool = Field(False, description="A `laser_power` confirmation is open (legacy MI mode)")


class ConfirmLaserPower(BaseModel):
    measured_power: float = Field(description="Pulse energy read off the meter, mJ")


class LaserPowerResult(BaseModel):
    measured_power: float = Field(description="Pulse energy read off the meter, mJ")


# --- the daily laser test -------------------------------------------------------


class ConfirmLaserTest(BaseModel):
    meter_mj: float = Field(gt=0, description="The energy meter's average over the test, mJ")
    source_mj: float | None = Field(
        None, gt=0, description="The laser's own energy reading, mJ. Leave out: Lumi takes the "
                                "excimer's average while it fired. Give it when the person fired and "
                                "read the laser's display")


class LaserTest(BaseModel):
    test_id: int
    tested_at: float
    hv_kv: float
    pulses: int | None = None
    rate_hz: float | None = None
    fired_by: str = Field(description="lumi, or person (fired by hand)")
    source_mj: float
    meter_mj: float
    ratio: float = Field(description="meter_mj / source_mj: a deposition sets the excimer to the "
                                     "wanted meter energy divided by this")
    actor: str | None = None
    today: bool = Field(False, description="Done today, so begin_set_laser_power can use it")


class ListLaserTests(BaseModel):
    limit: int = Field(30, ge=1, le=500)


class LaserTestList(BaseModel):
    tests: list[LaserTest] = Field(default_factory=list, description="Newest first")


# --- sequences: step lists pld-service runs ------------------------------------------


class SaveSequence(BaseModel):
    name: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9 _.()+-]*$")
    steps: list[dict[str, object]] = Field(description=(
        "pld.proto SequenceStep objects in proto JSON names, each one operation and an optional "
        "label: select_target {target, wait}, mask {position, wait, speed_mm_s?, accel_mm_s_per_ms?}, "
        "sample, rheed_gun_x, target_spin/target_twist {on}, target_auto_motion {spin, twist}, "
        "sample_shutter {in_front}, fire_laser {pulses, rate_hz, wait}, temperature, pressure, "
        "mfc_flow, wait_s (s), pause (a message; waits for resume), wait_axis_idle {axis}, "
        "loop_start (count) / loop_end {}; and Lumi's meter_energy {mj}: the energy at the meter, "
        "set from today's laser test (a raw laser_energy is refused)"))
    description: str | None = None


class SequenceRef(BaseModel):
    """Exactly one version: what a person reviewed is what is approved or run."""

    name: str
    version: int = Field(ge=1)
    content_hash: str | None = Field(None, description="If given, refused unless the version's hash matches")


class SequenceRecording(BaseModel):
    """start_storage before the first step and end_storage after the run, however it ends."""

    project_name: str
    note: str | None = None
    save_frame: bool = True
    save_ai: bool = True
    save_integration: bool = True


class RunSequence(SequenceRef):
    record: SequenceRecording | None = Field(
        None, description="Record the run: a recording from before step 1 to after the last")
    no_sample: bool = Field(
        False, description="A rehearsal with no substrate loaded: no layers, no growth records")


class GetSequence(BaseModel):
    name: str
    version: int | None = Field(None, description="None = the latest")


class ListSequences(BaseModel):
    name: str | None = Field(None, description="Every version of this name; None = every sequence")


class SequenceInfo(BaseModel):
    sequence_id: int
    name: str
    version: int
    content_hash: str
    description: str | None = None
    num_steps: int
    num_operations: int = Field(description="With the loops multiplied out")
    fires: bool = Field(description="Has a fire_laser step")
    sets_energy: bool = Field(description="Has a meter_energy step: needs today's laser test")
    saved_by: str | None = None
    saved_at: float
    approved_by: str | None = None
    approved_at: float | None = None
    latest: bool = Field(description="The newest version of this name")
    steps: list[dict[str, object]] | None = Field(None, description="The steps (get_sequence only)")


class SequenceList(BaseModel):
    sequences: list[SequenceInfo] = Field(default_factory=list, description="By name, newest version first")


# --- per-target pre-ablation ------------------------------------------------------


class SetTargetPreablation(BaseModel):
    target_material: str = Field(min_length=1, description="As get_target_name_by_id names it")
    num_pulse: int = Field(ge=0, description="Pulses before each deposition; 0 = never pre-ablate it")
    frequency: float = Field(10.0, gt=0, description="Hz")


class TargetPreablation(BaseModel):
    target_material: str
    num_pulse: int
    frequency: float
    set_by: str | None = None
    set_at: float | None = None


class TargetPreablationList(BaseModel):
    targets: list[TargetPreablation] = Field(default_factory=list)


# --- excimer settings ------------------------------------------------------------


class SetLaserEnergy(BaseModel):
    #: The COMPexPro's energy set point. pld-service refuses one outside the laser's
    #: own range (100..400 mJ on ours).
    mj: float


class SetLaserHv(BaseModel):
    #: The COMPexPro's HV set point. pld-service refuses one outside the laser's own
    #: range (18.5..25.5 kV on ours).
    kv: float


class LaserSettings(BaseModel):
    """The excimer as it reads back after the change."""

    mode: str = Field(description="Running mode, e.g. EGY PGR, HV PGR")
    hv_kv: float | None = None
    energy_mj: float | None = None


# --- gated ops: mask-center calibration / check ------------------------------


class ConfirmCenterMask(BaseModel):
    position: float


class ConfirmMaskCenter(BaseModel):
    aligned: bool
    corrected_position: float | None = None


class CenterMaskPos(BaseModel):
    """A new `center_mask_pos`, mm along Mask1's travel."""

    position: float = Field(ge=0)


class AutoAlignMaskCenter(BaseModel):
    """Scan Mask1 around the current `center_mask_pos` (or `center_mm`) and centre the
    slit on the fiducial marker tagged `mask-center`.

    The first pass scans `center_mm +- half_window_mm` in `step_mm` steps and
    finds the bump in the marker's intensity-vs-position curve. Each later pass
    re-scans just the bump (plus a margin) with `points_per_pass` points, so the step
    shrinks, and re-fits it -- until the centre moves less than `tolerance_mm` between
    passes or `max_passes` is reached. Every pass scans in the same (increasing)
    direction, one steady step after another."""

    #: Where the first scan is centred, mm. None scans around the current
    #: `center_mask_pos`; set it when that calibration is well off (a new mask, a
    #: remount) rather than widening the window.
    center_mm: float | None = Field(default=None, ge=0)
    half_window_mm: float = Field(default=4.0, gt=0, le=30)
    step_mm: float = Field(default=0.5, gt=0, le=5)
    #: Passes in total, the first wide scan included. 1 is the wide scan alone.
    max_passes: int = Field(default=3, ge=1, le=10)
    #: Scan points in each refining pass.
    points_per_pass: int = Field(default=15, ge=5, le=100)
    #: Stop refining once the centre moves less than this between passes.
    tolerance_mm: float = Field(default=0.02, gt=0)
    #: New camera frames averaged per point, after the one current when the move ended.
    frames_per_point: int = Field(default=2, ge=1, le=20)
    #: Least |slit reading - plate reading| accepted as having seen the slit.
    min_contrast: float = Field(default=5.0, gt=0)
    #: False: report where the slit was found, but leave `center_mask_pos` alone.
    apply: bool = True
    #: With no marker tagged `mask-center`, how long to hold a `fiducial_role` pending
    #: confirmation open for someone to tag one before giving up. 0 fails at once.
    role_wait_timeout_s: float = Field(default=600.0, ge=0)


class MaskSweepPoint(BaseModel):
    #: Which scan this point belongs to: 0 the wide one, then each refining pass.
    pass_index: int = 0
    position: float
    reading: float


class MaskAlignPass(BaseModel):
    """One scan's fit."""

    start: float
    stop: float
    step: float
    center: float
    width: float
    contrast: float


class MaskAlignResult(BaseModel):
    """What an `auto_align_center_mask` task reports in its `task_result`."""

    marker_id: str
    #: The `center_mask_pos` this result replaces (or would, with apply=False) -- the
    #: calibration, not where the scan was centred.
    previous_center: float
    center: float
    applied: bool
    #: Whether the last two passes agreed within `tolerance_mm`; False means
    #: `max_passes` ran out first and `center` is the last pass's fit.
    converged: bool
    contrast: float
    baseline: float
    #: +1 the slit reads brighter than the plate, -1 darker.
    polarity: int
    passes: list[MaskAlignPass] = []
    samples: list[MaskSweepPoint] = []


class PendingStatus(BaseModel):
    pending: PendingConfirmation | None = None


# --- gated ops: RHEED gain tuning ---------------------------------------------


class SetRheedGain(BaseModel):
    gain: float


# --- gated ops: per-pixel keep/drop -------------------------------------------


class PixelCheckStatus(BaseModel):
    done: bool = False
    index: int | None = None
    position: float | None = None
    mask_position: float | None = None
    rheed_position: float | None = None
    dropped: list[int] = []


class ResolvePixelCheck(BaseModel):
    keep: bool


# --- generic confirm -----------------------------------------------------------


class ConfirmProceed(BaseModel):
    confirmation_id: str


# --- state ---------------------------------------------------------------------


class SequenceLayer(BaseModel):
    """A layer a run grew: the material in the selected slot, for the pulses fired
    with the shutter open (fires one after another on the same material merge)."""

    target_id: str
    target_material: str | None = None
    num_pulse: int
    laser_repetition_rate: float
    meter_mj: float | None = Field(None, description="Energy at the meter, from the run's meter_energy step")
    experiment_id: int | None = Field(None, description="Its experiment row (none for a no_sample run)")
    growth_id: int | None = Field(None, description="The run's growth (get_growth)")
    layer_seq: int | None = Field(None, description="This layer's seq in that growth")


class SequenceRun(BaseModel):
    """The step list this driver started on pld-service, while it runs and after."""

    run_id: str
    name: str
    version: int
    content_hash: str
    state: str = Field("starting", description=(
        "starting, running, pausing, paused, finished, failed, cancelled; unknown = Lumi lost "
        "track of it (pld-service stopped answering or restarted): check the chamber"))
    step: int = Field(0, description="The step running, 1-based: an index into get_sequence's steps")
    steps: int = 0
    label: str = ""
    loops: str = Field("", description="Open loops, outermost first, e.g. '2/5 1/3'")
    done: int = Field(0, description="Operations done, loops multiplied out")
    total: int = 0
    message: str = Field("", description="The last step's reply, the pause message, or why it ended")
    started_at: float = Field(0.0, description="Unix s, this node's clock")
    no_sample: bool = Field(False, description="A rehearsal: no substrate, no growth records")
    substrate_id: int | None = None
    pixel_index: int | None = None
    sample_name: str | None = None
    recording_name: str | None = Field(None, description="The recording run_sequence started (record)")
    layers: list[SequenceLayer] = Field(default_factory=list, description="Grown so far, in order")
    growth_id: int | None = Field(None, description="Its growth record (get_growth), as it is written")
    pause_note: str = Field(
        "Pause: a wait stops counting at once; a waited fire stops its train and resume fires "
        "the pulses left as a new train; any other step finishes first ('pausing', then 'paused').",
        description="What pause_sequence does to the step running")


class ExperimentReadout(BaseModel):
    mode: str = "idle"  # idle | single | pixel
    project_id: int | None = None
    project_name: str | None = None
    substrate_id: int | None = None
    current_pixel_index: int | None = None
    num_pixel_positions: int | None = None
    is_recording: bool = False
    #: The recording this driver started (storage's file stem), while it runs.
    recording_name: str | None = None
    pending_confirmation: PendingConfirmation | None = None
    current_task: CurrentTask | None = None
    #: The last task to finish and its result, until the next one finishes (a new
    #: task starting leaves it). Check `last_task.task.id` against the TaskAck's.
    last_task: FinishedTask | None = None
    # Experiment is a consumer of chamber/rheed/storage, so it can be up but unable
    # to drive anything because a source is down. Surface that rather than failing
    # opaquely mid-growth -- same reasoning as StorageReadout.deps_available.
    deps_available: dict[str, bool] = {}
    laser_power_set: float | None = Field(None, description="Pulse energy last checked for, mJ")
    laser_power_real: float | None = Field(None, description="Pulse energy the meter read then, mJ")
    #: Mask1 position, mm, that centres the slit on the sample. Every change is saved
    #: to growth.db and survives a node restart; settings.experiment.pld_config is
    #: only the starting value for a database that has never had one.
    center_mask_pos: float | None = None
    #: The last sequence this driver ran, while it runs and after (until the next).
    sequence: SequenceRun | None = None
    #: rheed_on's emission search while it is open (judge agent or person), else None.
    rheed_search: RheedSearch | None = None
    #: The RHEED gun in standby (rheed_standby until rheed_resume or rheed_off), else None.
    rheed_standby: RheedStandbyInfo | None = None
    #: The RHEED boxes agents drew (add_rheed_box; ids from 1000), with their labels:
    #: the experiment node's record, checked against rheed.integrator at every
    #: add/remove and every few seconds, and re-registered there after a rheed node
    #: restart.
    rheed_boxes: dict[int, RheedBoxInfo] = Field(default_factory=dict)


class ExperimentState(ExperimentReadout, ServerStateBase):
    # Wire state = server lifecycle (ServerStateBase) + the driver's readout.
    pass



# --- sample tracking: what exists, what happened, what it measured ---------------
#
# growth.db lives with the experiment node on the server host, so a notebook on any
# other machine reaches it the same way it reaches the chamber -- through the
# contract. These are the ops that replace the CSV and the pickled `collector` the
# pre-refactor notebooks kept beside the database.


class SampleId(BaseModel):
    sample_id: int


class ListSamples(ListQuery):
    substrate_id: int | None = None
    kind: str | None = None
    #: The growth state -- "planned", "active" or "grown". Not the soft-delete flag;
    #: samples are derived from the substrate's geometry and are never retired.
    state: str | None = None


class SampleInfo(BaseModel):
    sample_id: int
    sample_uuid: str = ""
    parent_sample_id: int | None = None
    substrate_id: int
    kind: str = "position"
    pixel_index: int | None = None
    position_mm: float | None = None
    sample_name: str | None = None
    state: str = "planned"
    notes: str | None = None
    created_at: float | None = None
    created_at_iso: str | None = None


class UpdateSample(BaseModel):
    """Correct a sample's label or growth state. There is no retire here on purpose:
    a sample exists because the substrate's geometry says the position exists, so
    removing one means correcting the geometry (update_substrate) or the growth that
    filled it (retire_experiment)."""

    sample_id: int
    sample_name: str | None = None
    notes: str | None = None
    #: "planned", "active" or "grown".
    state: str | None = None
    position_mm: float | None = None


class SampleList(BaseModel):
    samples: list[SampleInfo] = []
    page: PageInfo = PageInfo()


class LayerInfo(BaseModel):
    """One layer of the stack. Derived from the deposition steps that succeeded on
    this sample, never stored -- see GrowthDB.get_layer_stack."""

    seq: int
    material: str | None = None
    num_pulse: int | None = None
    step_id: int | None = None
    started_at: float | None = Field(
        None, description="When its step started: the perform_deposition task (before the shutter and "
                          "fire), or a sequence layer's first fire. The growth layer's started_at is "
                          "always the first fire")
    started_at_iso: str | None = None
    is_dryrun: bool = False
    growth_id: int | None = Field(None, description="The growth it is a layer of (get_growth)")
    layer_id: int | None = None
    layer_seq: int | None = Field(None, description="Its seq within that growth")


class SampleDetail(BaseModel):
    sample: SampleInfo | None = None
    layers: list[LayerInfo] = []


class ListSteps(ListQuery):
    sample_id: int | None = None
    session_id: int | None = None
    kind: str | None = None
    #: 500 rather than ListQuery's 100: a single growth runs to several hundred steps
    #: and this default predates the shared shape, so lowering it would silently
    #: truncate history reads that work today.
    limit: int = 500


class StepInfo(BaseModel):
    step_id: int
    parent_step_id: int | None = None
    sample_id: int | None = None
    kind: str
    params: dict = {}
    result: dict = {}
    ok: bool | None = None
    error: str | None = None
    actor: str | None = None
    source: str | None = None
    started_at: float = 0.0
    started_at_iso: str | None = None
    ended_at: float | None = None
    ended_at_iso: str | None = None


class StepList(BaseModel):
    steps: list[StepInfo] = []
    page: PageInfo = PageInfo()


# A measurement is more than a number. `value` is the one scalar an optimiser ranks on,
# `detail` holds named scalars (FWHM, thickness, Tc), and the rest is either
#
# - `series`: curves the UI plots directly -- an XRD scan, a rocking curve, R(T), a P-E
#   or PFM loop. One x axis, one or more y columns, each named and with a unit; or
# - attached files (attach_measurement_file): AFM/PFM images and maps, micrographs, and
#   the instrument's own raw file. A file is kept byte for byte whether or not anything
#   here can parse it -- the original is the record, anything extracted from it is not.

#: Points across every series of one measurement. A diffractometer scan is a few
#: thousand; past this it belongs in an attached file.
MAX_SERIES_POINTS = 200_000


class SeriesAxis(BaseModel):
    name: str
    unit: str | None = None
    values: list[float]


class MeasurementSeries(BaseModel):
    """One curve family: `y` columns sampled at the `x` values."""

    name: str
    x: SeriesAxis
    y: list[SeriesAxis] = Field(min_length=1)
    #: Anything about how the curve was taken: scan speed, field, frequency.
    meta: dict = {}

    @model_validator(mode="after")
    def _same_length(self):
        n = len(self.x.values)
        for column in self.y:
            if len(column.values) != n:
                raise ValueError(f"series {self.name!r}: y column {column.name!r} has "
                                 f"{len(column.values)} values, x has {n}")
        return self


def _check_series_size(series: list[MeasurementSeries] | None) -> None:
    total = sum(len(s.x.values) * (1 + len(s.y)) for s in series or [])
    if total > MAX_SERIES_POINTS:
        raise ValueError(f"series hold {total} values; the limit is {MAX_SERIES_POINTS} -- "
                         "attach the data as a file instead")


class AddMeasurement(BaseModel):
    sample_id: int
    kind: str
    value: float | None = None
    detail: dict = {}
    series: list[MeasurementSeries] = []
    source: str | None = None
    step_id: int | None = None
    record_id: int | None = None
    growth_id: int | None = Field(None, description="The growth it measures; default: the sample's latest")
    layer_id: int | None = Field(None, description="The layer, if it measures one")

    @model_validator(mode="after")
    def _series_size(self):
        _check_series_size(self.series)
        return self


class MeasurementId(BaseModel):
    measurement_id: int


class MeasurementFileInfo(BaseModel):
    file_id: int
    measurement_id: int
    #: The name it was uploaded with, as the instrument wrote it.
    file_name: str
    media_type: str
    size_bytes: int
    sha256: str
    #: What the file is: "raw" (the instrument's own file), "image", "map", "data",
    #: "other". Free text beyond those; a UI shows image/* inline and offers the rest
    #: as a download.
    role: str = "raw"
    description: str | None = None
    meta: dict = {}
    created_at: float | None = None
    created_at_iso: str | None = None
    state: str = "active"


class MeasurementInfo(BaseModel):
    measurement_id: int
    sample_id: int
    kind: str
    value: float | None = None
    detail: dict = {}
    #: Full curves from get_measurement; from list_measurements only with
    #: include_series, since a listing of many scans would otherwise be megabytes.
    series: list[MeasurementSeries] = []
    #: How many series the measurement has, whether or not they were included.
    n_series: int = 0
    growth_id: int | None = None
    layer_id: int | None = None
    files: list[MeasurementFileInfo] = []
    source: str | None = None
    #: Epoch seconds. This was a raw SQLite timestamp string before every payload
    #: settled on epoch-plus-ISO; `created_at_iso` is where the string went.
    created_at: float | None = None
    created_at_iso: str | None = None
    state: str = "active"
    #: The growth conditions that produced the sample this measures, resolved
    #: server-side from the linked deposition step. Carried here so assembling a GP
    #: training set is one call rather than one round trip per point.
    conditions: dict = {}


class ListMeasurements(ListQuery):
    sample_id: int | None = None
    kind: str | None = None
    #: Resolved through the sample tree, so this is "every measurement on this
    #: substrate" rather than a plain column match.
    substrate_id: int | None = None
    include_series: bool = False


class MeasurementList(BaseModel):
    measurements: list[MeasurementInfo] = []
    page: PageInfo = PageInfo()


class UpdateMeasurement(BaseModel):
    measurement_id: int
    kind: str | None = None
    value: float | None = None
    detail: dict | None = None
    #: Replaces every series; None leaves them alone.
    series: list[MeasurementSeries] | None = None
    source: str | None = None

    @model_validator(mode="after")
    def _series_size(self):
        _check_series_size(self.series)
        return self


class AttachMeasurementFile(BaseModel):
    """Metadata for a file upload. The file itself is the request body (Codec.RAW)."""

    measurement_id: int
    file_name: str = Field(min_length=1, max_length=255)
    #: Guessed from the file name when left out; application/octet-stream if unknown.
    media_type: str | None = None
    role: str = "raw"
    description: str | None = None
    meta: dict = {}


class MeasurementFileId(BaseModel):
    file_id: int


class RetireMeasurementFile(BaseModel):
    file_id: int
    retire: bool = True


class RetireMeasurement(BaseModel):
    measurement_id: int
    retire: bool = True


# --- chamber maintenance history ---------------------------------------------------
# What was done to the chamber, not to a sample: a gauge re-zeroed, the pyrometer
# recalibrated, a valve re-homed, a target changed, a bake. Each entry is a change point
# (GrowthInfo.maintenance_since) and carries its results: before/after values in
# `detail`, files (calibration data, plots, a write-up) with attach_maintenance_file.


class AddMaintenance(BaseModel):
    equipment: str = Field(min_length=1, max_length=100,
                           description="The part, as the lab names it: CDG10, MFC1, pyrometer, bypass valve. "
                                       "Equipment and kind match regardless of case")
    kind: str = Field(min_length=1, max_length=50,
                      description="zero, span, recalibration, replace, rehome, target_change, bake, "
                                  "clean, other; free text beyond those")
    occurred_at: float | None = Field(None, description="When it was done, epoch s; default now. "
                                                        "Set it to back-fill an earlier one")
    title: str | None = None
    notes: str | None = None
    detail: dict = Field(default_factory=dict,
                         description='Named results, e.g. {"uhv_reading_torr": {"before": 1.7e-3, '
                                     '"after": 6.7e-4}}')


class MaintenanceId(BaseModel):
    maintenance_id: int


class MaintenanceFileInfo(BaseModel):
    file_id: int
    maintenance_id: int
    file_name: str
    media_type: str
    size_bytes: int
    sha256: str
    #: "data" (CSV, a calibration export), "image" (a plot), "report" (a write-up),
    #: "other"; free text beyond those.
    role: str = "data"
    description: str | None = None
    meta: dict = {}
    created_at: float | None = None
    created_at_iso: str | None = None
    state: str = "active"


class MaintenanceInfo(BaseModel):
    maintenance_id: int
    maintenance_uuid: str = ""
    equipment: str
    kind: str
    occurred_at: float
    occurred_at_iso: str | None = None
    title: str | None = None
    notes: str | None = None
    detail: dict = {}
    #: Who logged it: the account, or the agent (mcp:...).
    actor: str | None = None
    files: list[MaintenanceFileInfo] = []
    created_at: float | None = None
    created_at_iso: str | None = None
    state: str = "active"


class ListMaintenance(ListQuery):
    """`since`/`until` bound when it was done (occurred_at)."""

    equipment: str | None = None
    kind: str | None = None


class MaintenanceList(BaseModel):
    entries: list[MaintenanceInfo] = []
    page: PageInfo = PageInfo()


class UpdateMaintenance(BaseModel):
    maintenance_id: int
    title: str | None = None
    notes: str | None = None
    #: Replaces the whole dict; None leaves it alone.
    detail: dict | None = None
    occurred_at: float | None = None


class RetireMaintenance(BaseModel):
    maintenance_id: int
    retire: bool = True


class AttachMaintenanceFile(BaseModel):
    """Metadata for a file upload. The file itself is the request body (Codec.RAW)."""

    maintenance_id: int
    file_name: str = Field(min_length=1, max_length=255)
    #: Guessed from the file name when left out; application/octet-stream if unknown.
    media_type: str | None = None
    role: str = "data"
    description: str | None = None
    meta: dict = {}


class MaintenanceFileId(BaseModel):
    file_id: int


class RetireMaintenanceFile(BaseModel):
    file_id: int
    retire: bool = True


# --- snapshots ---------------------------------------------------------------------

#: The stages of a growth a snapshot is taken at. A fixed list so snapshots compare
#: across growths ("every depo_end of project X"); `note` carries anything else.
SnapshotStage = Literal["start", "heated", "depo_start", "depo_mid", "depo_end", "cooled", "other"]
SnapshotCamera = Literal["chamber", "rheed"]


class TakeSnapshot(BaseModel):
    camera: SnapshotCamera
    stage: SnapshotStage
    note: str | None = Field(default=None, max_length=2000)


class SnapshotInfo(BaseModel):
    snapshot_id: int
    camera: str
    stage: str
    note: str | None = None
    #: The sample loaded when it was taken; None with nothing loaded.
    sample_id: int | None = None
    #: The chamber session, which `sample_history` (by session) shows it beside.
    session_id: int | None = None
    #: The frame as the camera gave it, kept losslessly (snapshot_frame).
    width: int
    height: int
    dtype: str
    channels: int = 1
    pixel_min: float | None = None
    pixel_max: float | None = None
    raw_bytes: int
    #: For looking at (snapshot_jpeg); contrast-stretched unless the frame was 8-bit.
    jpeg_bytes: int
    taken_at: float | None = None
    taken_at_iso: str | None = None
    state: str = "active"


class SnapshotId(BaseModel):
    snapshot_id: int


class ListSnapshots(BaseModel):
    sample_id: int | None = None
    session_id: int | None = None
    camera: SnapshotCamera | None = None
    stage: SnapshotStage | None = None
    include_retired: bool = False
    limit: int = Field(default=100, ge=1, le=1000)


class SnapshotList(BaseModel):
    snapshots: list[SnapshotInfo]


class RetireSnapshot(BaseModel):
    snapshot_id: int
    retire: bool = True


__all__ = [
    "LaserPowerSet",
    # Re-exported from .chamber: the driver's chamber-read ops answer with the same
    # LogEntry the chamber contract defines rather than a near-copy of it.
    "LogEntry",
    "AddMeasurement",
    "AttachMeasurementFile",
    "AddMaintenance",
    "AttachMaintenanceFile",
    "ListMaintenance",
    "MaintenanceFileId",
    "MaintenanceFileInfo",
    "MaintenanceId",
    "MaintenanceInfo",
    "MaintenanceList",
    "MaintenanceRef",
    "RetireMaintenance",
    "RetireMaintenanceFile",
    "UpdateMaintenance",
    "MeasurementFileId",
    "MeasurementFileInfo",
    "MeasurementSeries",
    "RetireMeasurementFile",
    "ListSnapshots",
    "RetireSnapshot",
    "SnapshotCamera",
    "SnapshotId",
    "SnapshotInfo",
    "SnapshotList",
    "SnapshotStage",
    "TakeSnapshot",
    "SeriesAxis",
    "Anneal",
    "AutoAlignMaskCenter",
    "CenterMaskPos",
    "AnnealStep",
    "BeginSetLaserPower",
    "CheckLogging",
    "ConfirmCenterMask",
    "ConfirmLaserPower",
    "ConfirmMaskCenter",
    "ConfirmProceed",
    "CoolDown",
    "CurrentSubstrateResponse",
    "CurrentTask",
    "EndStorage",
    "ExperimentId",
    "ExperimentInfo",
    "ExperimentList",
    "ExperimentReadout",
    "ExperimentRecordId",
    "ExperimentState",
    "FinishCurrentPixel",
    "FinishExperimentRecord",
    "LaserPowerResult",
    "LayerInfo",
    "ListExperiments",
    "ListMeasurements",
    "ListQuery",
    "ListRecords",
    "ListSamples",
    "ListSteps",
    "ListSubstrates",
    "LoggingAlive",
    "LoggingStatus",
    "MaskAlignPass",
    "MaskAlignResult",
    "MaskPosition",
    "MaskSweepPoint",
    "MeasurementId",
    "MeasurementInfo",
    "MeasurementList",
    "MfcQuery",
    "MfcStatus",
    "MotorFree",
    "MoveTo",
    "PageInfo",
    "PendingConfirmation",
    "PendingStatus",
    "PerformDeposition",
    "PerformPreablation",
    "PixelCheckStatus",
    "PixelIndex",
    "PixelMoveResult",
    "PixelPosition",
    "PressureReading",
    "ProjectId",
    "ProjectInfo",
    "ProjectList",
    "PumpStatus",
    "RecordId",
    "RecordInfo",
    "RecordList",
    "RegisterProject",
    "RegisterSubstrate",
    "ReopenPosition",
    "ReopenResult",
    "ResolvePixelCheck",
    "ResumeSubstrate",
    "RetireExperiment",
    "RetireMeasurement",
    "RetireProject",
    "RetireRecord",
    "RetireSubstrate",
    "SampleAngle",
    "SampleDetail",
    "SampleId",
    "SampleInfo",
    "SampleList",
    "SetMfcControl",
    "SetMfcFlow",
    "SetPressureSetpoint",
    "PressureControlResult",
    "SetPressureControl",
    "SetRheedGain",
    "SetTarget",
    "TurnOffHeatingLaser",
    "StartMiLogging",
    "StartStorage",
    "StepInfo",
    "StepList",
    "StorageResult",
    "SubstrateId",
    "SubstrateInfo",
    "SubstrateList",
    "SubstrateSummary",
    "TargetId",
    "CurrentTarget",
    "CheckMiMode",
    "MiModeStatus",
    "TargetMap",
    "TargetName",
    "TaskAck",
    "TaskEvent",
    "TemperatureReading",
    "ToTemperature",
    "UpdateExperiment",
    "UpdateMeasurement",
    "UpdateProject",
    "UpdateRecord",
    "UpdateSample",
    "UpdateSubstrate",
    "ValveStatus",
]
