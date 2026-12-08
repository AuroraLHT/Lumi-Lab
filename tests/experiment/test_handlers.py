"""ExperimentHandler unit tests, mocked sources.

T0: no broker, no hardware. `sources` are lightweight stand-ins for the generated
clients (just the methods manager.py actually calls), not real CapabilityClients --
the same tier as tests/contracts, exercising the ported driving logic and the
pending-confirmation/current-task state machine without a live chamber.
"""

from __future__ import annotations

import asyncio
import time
import uuid

import pydantic
import pytest

from lumi.contracts.payloads.camera import CameraConfig
from lumi.contracts.payloads.chamber import AllConfigs, ConfigSection, LogBatch, LogEntry
from lumi.contracts.payloads.common import Ack, Empty
from lumi.contracts.payloads.experiment import (
    Anneal,
    AnnealStep,
    BeginSetLaserPower,
    CoolDown,
    ConfirmLaserPower,
    ConfirmProceed,
    MoveMask,
    MoveTo,
    PerformDeposition,
    FinishCurrentPixel,
    AddMeasurement,
    ExperimentId,
    ListExperiments,
    ListMeasurements,
    MeasurementId,
    SubstrateId,
    ListQuery,
    ListSamples,
    ListSteps,
    ListSubstrates,
    ProjectId,
    RegisterProject,
    RegisterSubstrate,
    RetireExperiment,
    RetireMeasurement,
    RetireProject,
    UpdateExperiment,
    UpdateMeasurement,
    UpdateProject,
    UpdateSample,
    ReopenPosition,
    ResumeSubstrate,
    RetireSubstrate,
    UpdateSubstrate,
    CheckLogging,
    SampleAngle,
    SetMfcControl,
    SetMfcFlow,
    SetPressureControl,
    SetPressureSetpoint,
    SetTarget,
    StartMiLogging,
    ToTemperature,
    TurnOffHeatingLaser,
    CheckMiMode,
)
from lumi.contracts.payloads.chamber import MIExecution, MIExecutionList
from lumi.contracts.payloads.storage import StorageStatus
from lumi.experiment.chamber import MiChamber
from lumi.experiment.db import GrowthDB
from lumi.experiment.handlers import ExperimentHandler
from lumi.experiment.manager import ExperimentBounds, PLDChamberConfiguration

LOG_VALUES = {
    "HT Temp moni": "160.0",
    "HT set": "160.0",
    "Vac Pres Main": "1.00E-4",
    "Prc Pres Main": "0",
    "Prc Pres Main2": "0",
    "Mask1": "100.0",
    "MissedPuls": "0",
    "MV10 (Main)": "FALSE", "MV11 (Main bypass)": "FALSE", "FV1 (Main)": "FALSE",
    "MV2 (RHEED)": "FALSE", "FV2 (RHEED)": "FALSE", "MV3 (L/L)": "FALSE",
    "FV3 (L/L)": "FALSE", "RV3 (L/L)": "FALSE",
    "DP1 (Main)": "TRUE", "DP2 (2nd RHEED)": "TRUE", "DP3 (L/L)": "TRUE",
    "TMP1 (Main)": "TRUE", "TMP2 (RHEED)": "TRUE", "TMP3 (L/L)": "TRUE", "TMP4 (2nd RHEED)": "TRUE",
    "MFC1 set": "1.0", "MFC1 moni": "1.0",
    # `Heat Stat` bit 3 -- the heater's own ON/OFF monitor. to_temperature refuses to
    # ramp without it, so the default fixture has the laser already running.
    "ON/OFF monitor in PS": "TRUE",
    # `Motor Stat` bit 0 "Motor free" -- the holding lock *released*. A healthy powered
    # chamber holds it clear, so the default fixture is FALSE and a commanded move goes
    # straight through; a move only waits while this is TRUE.
    "Motor free": "FALSE",
}


class FakeChamberLog:
    def __init__(self, values: dict) -> None:
        self.values = dict(values)
        # 0.0 => every log() returns the same timestamp (a frozen log). A positive
        # value advances the clock by that much per call, standing in for PASCAL
        # writing a fresh row. Like production, the clock rides in `values` and the
        # top-level LogEntry.time / .time_stamp stay 0.0 / "".
        self.tick = 0.0
        self._t = 1000.0

    async def log(self) -> LogBatch:
        self._t += self.tick
        values = dict(self.values)
        values["time"] = self._t
        values["time_stamp"] = f"2026-09-10T00:00:{self._t:09.3f}"
        return LogBatch(entries=[LogEntry(time=0.0, time_stamp="", values=values)])


class FakeChamberConfig:
    def __init__(self, tg_values: dict, all_configs: dict | None = None) -> None:
        self.tg_values = tg_values
        self.all_configs = all_configs or {}

    async def get_configs_by_section(self, req):
        return ConfigSection(section=req.section, values=self.tg_values)

    async def get_all_config(self) -> AllConfigs:
        return AllConfigs(configs=self.all_configs)


class FakeMi:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def execute(self, cmd, timeout: float = 30.0):
        self.calls.append(cmd.to_text() if hasattr(cmd, "to_text") else str(cmd))
        return None


class FakeRheedCamera:
    async def get_camera_config(self) -> CameraConfig:
        return CameraConfig(gain=100)

    async def update_camera_config(self, req: CameraConfig) -> Ack:
        return Ack()


class FakeStorage:
    def __init__(self) -> None:
        self.requests: list = []
        self.events: list = []
        self.recording = False  # like the storage node: events only land in a recording
        self.asked = 0

    async def start_recording(self, req) -> StorageStatus:
        self.requests.append(req)
        self.recording = True
        return StorageStatus(ok=True, message="", project_name=req.project_name, path="/tmp/fake.hdf5")

    async def stop_recording(self) -> StorageStatus:
        self.recording = False
        return StorageStatus(ok=True, message="")

    async def add_recording_event(self, req) -> StorageStatus:
        self.asked += 1
        if not self.recording:
            return StorageStatus(ok=False, message="not recording")
        self.events.append(req)
        return StorageStatus(ok=True, message="")

    async def pause_recording(self) -> StorageStatus:
        self.events.append("paused")
        return StorageStatus(ok=True, message="paused")

    async def resume_recording(self) -> StorageStatus:
        self.events.append("resumed")
        return StorageStatus(ok=True, message="resumed")

    async def set_frame_interval(self, req) -> StorageStatus:
        self.events.append(("interval", req.interval_s))
        return StorageStatus(ok=True, message=f"keeping a frame every {req.interval_s:g} s")


@pytest.fixture
async def handler(tmp_path):
    db = GrowthDB(str(tmp_path / "growth.db"))
    await db.connect()
    await db.create_database()

    sources = {
        "chamber_mi": FakeMi(),
        "chamber_log": FakeChamberLog(LOG_VALUES),
        "chamber_config": FakeChamberConfig({"TG1name": "SRO"}, {"PIDsettings": {"LDmin": "220"}}),
        "rheed_camera": FakeRheedCamera(),
        "storage": FakeStorage(),
    }
    pld_config = PLDChamberConfiguration(
        center_mask_pos=100.0, center_rheed_pos=0.0, plumb_center=0.0,
        target_to_mask_distance=60.16, mask_to_sample_distance=0.0,
        rheed_limit=(-3.0, 3.0), mask_block_position=75.0,
    )
    bounds = ExperimentBounds(
        mask_travel_max=160.0, temperature_min=160.0, temperature_max=1000.0,
        temperature_pid_engage_threshold=220.0, warm_up_current=7.8, warm_up_step=0.1,
        warm_up_current_ramp_rate=0.015, warm_up_wait_interval=0.01, warm_up_max_waittime=1.0,
        motor_ready_timeout=0.5,
    )
    h = ExperimentHandler(
        sources=sources, growth_db=db, pld_config=pld_config, bounds=bounds,
        target_mapper={"A": "TG1name"},
    )
    h.build_manager()
    yield h
    await db.close()


# --- readout / state -----------------------------------------------------------


async def test_readout_is_idle_with_no_substrate(handler):
    r = handler.readout()
    assert r.mode == "idle"
    assert r.pending_confirmation is None
    assert r.current_task is None
    assert r.deps_available == {"chamber": False, "rheed": False, "storage": False}


async def test_register_substrate_switches_mode_to_pixel(handler):
    info = await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=10, pixel_spacing=2.0,
    ))
    assert len(info.positions) == 3  # -2, 0, 2 given width=10, spacing=2
    assert handler.readout().mode == "pixel"


async def test_register_substrate_single_position_is_mode_single(handler):
    await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=10, positions=[0.0],
    ))
    assert handler.readout().mode == "single"


# --- chamber reads: the domain-parsing logic ported from manager.py ------------


async def test_is_motor_free_reads_the_log(handler):
    # FALSE in the default fixture: holding lock engaged, motor under command authority.
    assert (await handler.is_motor_free(Empty())).free is False
    handler.sources["chamber_log"].values["Motor free"] = "TRUE"
    assert (await handler.is_motor_free(Empty())).free is True


async def test_get_current_pressure_prefers_vac_gauge(handler):
    result = await handler.get_current_pressure(Empty())
    assert result.pressure == pytest.approx(1e-4)
    assert result.gauge == "Vac Pres Main"


async def test_get_current_pressure_falls_back_to_process_gauge(handler):
    # "Prc Pres Main" == 1 is a selector flag here, not a reading -- the real value
    # then lives in "Prc Pres Main2". Preserved as-is from the original manager.py.
    handler.sources["chamber_log"].values["Vac Pres Main"] = "0.00E+0"
    handler.sources["chamber_log"].values["Prc Pres Main"] = "1"
    handler.sources["chamber_log"].values["Prc Pres Main2"] = "5.5"
    result = await handler.get_current_pressure(Empty())
    assert result.gauge == "Prc Pres Main2"
    assert result.pressure == pytest.approx(5.5)


# --- hardware control bounds ---------------------------------------------------


async def test_move_mask_to_position_rejects_out_of_bounds(handler):
    with pytest.raises(ValueError):
        await handler.move_mask_to_position(MoveMask(position=200))


async def test_move_mask_to_position_refuses_while_the_holding_lock_is_released(handler):
    # "Motor free" TRUE == electromagnet lock released, axis back-driveable by hand
    # (a power cut is the usual cause). A commanded move has nothing to drive, so it
    # waits for the lock to re-engage and raises once bounds.motor_ready_timeout is up.
    handler.sources["chamber_log"].values["Motor free"] = "TRUE"
    with pytest.raises(RuntimeError, match="holding lock released"):
        await handler.move_mask_to_position(MoveMask(position=50))


async def test_set_target_refuses_while_the_holding_lock_is_released(handler):
    # The holding lock frees the target motor too, so SelectTarget / the spin-mode
    # commands are gated exactly like a mask move -- this is the early-stage carousel
    # move that used to go out unguarded.
    handler.sources["chamber_log"].values["Motor free"] = "TRUE"
    with pytest.raises(RuntimeError, match="holding lock released"):
        await handler.set_target(SetTarget(target_id="A"))
    assert handler.sources["chamber_mi"].calls == []


async def test_set_target_always_leaves_rotation_and_twist_on_auto(handler):
    # A target that is not rastering is ablated in one spot, so there is no OFF:
    # an old caller still sending the modes has them ignored, and AUTO goes out.
    await handler.set_target(SetTarget(target_id="Clear"))
    await handler.set_target(SetTarget.model_validate(
        {"target_id": "A", "rotation_mode": "OFF", "twist_mode": "OFF"}))
    calls = handler.sources["chamber_mi"].calls
    assert [c for c in calls if "Mode" in c] == [
        "Target Rotation Mode AUTO\n", "Target Twist Mode AUTO\n"] * 2
    assert not any("OFF" in c for c in calls)


async def test_begin_check_mask_center_refuses_while_the_holding_lock_is_released(handler):
    # The gated calibration ops drive the mask/carousel too; they front their moves
    # with the same interlock.
    handler.sources["chamber_log"].values["Motor free"] = "TRUE"
    with pytest.raises(RuntimeError, match="holding lock released"):
        await handler.begin_check_mask_center(Empty())
    assert handler.sources["chamber_mi"].calls == []


async def test_rotate_sample_to_is_absolute_and_rotate_sample_by_is_relative(handler):
    await handler.rotate_sample_to(SampleAngle(angle=30.0))
    await handler.rotate_sample_by(SampleAngle(angle=-45.0))
    assert handler.sources["chamber_mi"].calls == [
        "Set Sample Position 30.00\n",
        "Rotate Sample -45.00\n",
    ]


async def test_sample_rotation_refuses_while_the_holding_lock_is_released(handler):
    # The holding lock frees the sample-rotation motor too.
    handler.sources["chamber_log"].values["Motor free"] = "TRUE"
    with pytest.raises(RuntimeError, match="holding lock released"):
        await handler.rotate_sample_to(SampleAngle(angle=30.0))
    with pytest.raises(RuntimeError, match="holding lock released"):
        await handler.rotate_sample_by(SampleAngle(angle=10.0))
    assert handler.sources["chamber_mi"].calls == []


# --- MI-mode logging ---------------------------------------------------------


async def test_start_mi_logging_sets_the_interval_then_turns_logging_on(handler):
    status = await handler.start_mi_logging(StartMiLogging(interval_s=1, file_name="run42.csv"))
    assert status.file_name == "run42.csv"
    assert status.interval_s == 1
    assert handler.sources["chamber_mi"].calls == [
        "Log Interval 1\n",
        "Data Logging File=run42.csv\n",
    ]


async def test_start_mi_logging_names_the_file_when_none_is_given(handler):
    status = await handler.start_mi_logging(StartMiLogging())
    assert status.file_name.startswith("chamber_log_") and status.file_name.endswith(".csv")
    assert handler.sources["chamber_mi"].calls == [
        "Log Interval 1\n",
        f"Data Logging File={status.file_name}\n",
    ]


async def test_start_mi_logging_rejects_a_sub_second_interval(handler):
    with pytest.raises(ValueError):
        await handler.start_mi_logging(StartMiLogging(interval_s=0))
    assert handler.sources["chamber_mi"].calls == []


async def test_stop_mi_logging_turns_the_logger_off(handler):
    await handler.stop_mi_logging(Empty())
    assert handler.sources["chamber_mi"].calls == ["Data Logging OFF\n"]


def test_start_mi_logging_rejects_an_unknown_field_instead_of_dropping_it():
    # A mistyped `filename` (for `file_name`) used to be silently ignored, so the op
    # ran with the auto-generated name and no error. The strict model catches it.
    with pytest.raises(pydantic.ValidationError, match="filename"):
        StartMiLogging(interval_s=1, filename="Auto_MI_20260910.csv")
    assert StartMiLogging(file_name="Auto_MI_20260910.csv").file_name == "Auto_MI_20260910.csv"


async def test_check_logging_alive_is_true_when_the_newest_row_advances(handler):
    # The clock rides in `values` and top-level LogEntry.time stays 0.0, exactly as
    # the production log reader delivers it -- the check must not compare .time.
    handler.sources["chamber_log"].tick = 1.0  # every log() read returns a fresh timestamp
    result = await handler.check_logging_alive(CheckLogging(timeout_s=2.0))
    assert result.alive is True
    assert result.waited_s < 2.0
    assert result.last_stamp  # echoes what it saw, for diagnosing a false negative


async def test_check_logging_alive_is_false_when_the_timestamp_is_frozen(handler):
    # tick stays 0.0: the fake serves the same row forever, like a dead log reader.
    result = await handler.check_logging_alive(CheckLogging(timeout_s=0.2))
    assert result.alive is False
    assert result.waited_s >= 0.2


# --- gas: setpoints and their gates are separate ops ---------------------------


async def test_set_mfc_flow_only_sets_the_setpoint(handler):
    # The gate is a separate op on purpose. Asserting the *absence* of `MFC Control`
    # here is the point: an op that quietly opened the gas line would pass a test that
    # only checked the flow command.
    await handler.set_mfc_flow(SetMfcFlow(mfc_id="1", flow=5.0))
    assert handler.sources["chamber_mi"].calls == ["MFC1 Flow Set= 5.00\n"]


async def test_set_mfc_control_opens_and_closes_the_master_gate(handler):
    await handler.set_mfc_control(SetMfcControl(enabled=True))
    await handler.set_mfc_control(SetMfcControl(enabled=False))
    assert handler.sources["chamber_mi"].calls == ["MFC Control Enable\n", "MFC Control Disable\n"]


async def test_set_pressure_and_pressure_control_are_separate(handler):
    handler.pressure_by_hand = False  # the simulator: set_pressure_setpoint commands the controller
    on = await handler.set_pressure_control(SetPressureControl(on=True))
    await handler.set_pressure_setpoint(SetPressureSetpoint(pressure=20.0e-3))
    await handler.set_pressure_control(SetPressureControl(on=False))
    assert handler.sources["chamber_mi"].calls == [
        "Pressure Control ON\n", "Set Pressure= 2.00E-2\n", "Pressure Control OFF\n",
    ]
    assert on.state == "unknown"  # PASCAL reports no control state


# --- pending-confirmation gate --------------------------------------------------


async def test_laser_power_gate_requires_matching_kind_to_resolve(handler):
    await handler.begin_set_laser_power(BeginSetLaserPower(laser_power=1.8))
    pending = handler.readout().pending_confirmation
    assert pending is not None and pending.kind == "laser_power"

    with pytest.raises(ValueError):
        await handler.confirm_rheed_gain(Empty())  # wrong gate

    result = await handler.confirm_laser_power(ConfirmLaserPower(measured_power=1.75))
    assert result.measured_power == 1.75
    assert handler.readout().pending_confirmation is None
    assert handler.readout().laser_power_real == 1.75


async def test_laser_power_gate_short_circuits_once_already_set(handler):
    await handler.begin_set_laser_power(BeginSetLaserPower(laser_power=1.8))
    await handler.confirm_laser_power(ConfirmLaserPower(measured_power=1.75))

    # Same value, not forced: begin should NOT open a new gate.
    await handler.begin_set_laser_power(BeginSetLaserPower(laser_power=1.8))
    assert handler.readout().pending_confirmation is None


# --- the substrate's ramp limit --------------------------------------------------


@pytest.mark.parametrize("width, height, limit", [
    (10.0, 10.0, 10.0), (10.0, 0.0, 10.0), (5.0, 10.0, 20.0), (5.0, 5.0, 30.0), (0.0, 0.0, 10.0),
])
async def test_the_ramp_limit_is_the_substrates_by_area(handler, width, height, limit):
    # DRY-FULL-02: cool_down at 20 on a 10 x 10 mm substrate, whose limit is 10. A
    # height left out is a square; no size at all is the strictest limit.
    await handler.register_substrate(RegisterSubstrate(materials="STO", width=width, height=height))
    assert handler.manager.ramp_limit()[0] == limit
    with pytest.raises(ValueError, match=f"over the {limit:g} °C/min limit"):
        await handler.cool_down(CoolDown(ramp_rate=limit + 1))
    assert handler.readout().current_task is None  # refused, no task started


async def test_without_a_rate_the_ramp_is_the_limit_and_slower_is_allowed(handler):
    await handler.register_substrate(RegisterSubstrate(materials="STO", width=5.0, height=10.0))
    mi = handler.sources["chamber_mi"]
    await handler.cool_down(CoolDown())
    assert handler.readout().current_task.detail["ramp_rate"] == 20.0
    for _ in range(200):
        if handler.readout().current_task is None:
            break
        await asyncio.sleep(0.01)
    assert "Temperature Ramp 20.0\n" in mi.calls
    await handler.to_temperature(ToTemperature(temperature=200, ramp_rate=2.5))
    assert handler.readout().current_task.detail["ramp_rate"] == 2.5


async def test_an_anneal_with_one_step_too_fast_is_refused_before_it_starts(handler):
    await handler.register_substrate(RegisterSubstrate(materials="STO", width=5.0, height=10.0))
    with pytest.raises(ValueError, match="over the 20 °C/min limit"):
        await handler.anneal(Anneal(steps=[AnnealStep(temperature=700, ramp_rate=10),
                                           AnnealStep(temperature=600, ramp_rate=25)]))
    assert handler.readout().current_task is None


async def test_with_no_substrate_the_ramp_limit_is_the_strictest(handler):
    assert handler.manager.ramp_limit() == (10.0, "no substrate registered, so the strictest limit")
    with pytest.raises(ValueError, match="over the 10 °C/min limit"):
        await handler.to_temperature(ToTemperature(temperature=200, ramp_rate=20))


# --- long-running task tracking --------------------------------------------------


async def test_long_running_task_tracked_and_cleared(handler):
    ack = await handler.to_temperature(ToTemperature(temperature=200, ramp_rate=10))
    assert handler.readout().current_task is not None
    assert handler.readout().current_task.id == ack.task_id

    for _ in range(200):
        event = await handler.next_update()
        if event is not None and event.task_result is not None:
            assert event.task_result["ok"] is True
            break
        await asyncio.sleep(0.01)
    else:
        pytest.fail("task never reported completion")

    assert handler.readout().current_task is None
    # And the outcome stays readable for a client that only polls state (MCP).
    last = handler.readout().last_task
    assert last.task.id == ack.task_id and last.task.kind == "to_temperature"
    assert last.result == event.task_result


async def test_to_temperature_refuses_with_the_heating_laser_off(handler):
    # PID with the diode off drives nothing: the setpoint climbs, the current stays at
    # zero and the pyrometer sits at Pyro_min. Worse, TemperatureSet goes out
    # nowait=False, so the MI command blocks until it times out rather than erroring.
    handler.sources["chamber_log"].values["ON/OFF monitor in PS"] = "FALSE"
    with pytest.raises(RuntimeError, match="initiate_heating_laser"):
        await handler.to_temperature(ToTemperature(temperature=700, ramp_rate=10))

    # Raised by the op, not reported on the update channel: a caller that only has ops
    # (the MCP server) cannot read current_task, so a refusal buried in the task would
    # look to it like a ramp that started fine.
    assert handler.readout().current_task is None
    # And nothing reached the chamber -- no setpoint left behind to act on later.
    assert handler.sources["chamber_mi"].calls == []


async def test_anneal_refuses_with_the_heating_laser_off(handler):
    handler.sources["chamber_log"].values["ON/OFF monitor in PS"] = "FALSE"
    with pytest.raises(RuntimeError, match="initiate_heating_laser"):
        await handler.anneal(Anneal(steps=[AnnealStep(temperature=700, ramp_rate=10, wait_time=0)]))
    assert handler.readout().current_task is None


async def test_to_temperature_below_the_pid_threshold_skips_the_heating_laser_check(handler):
    # A room-temperature growth runs with the diode deliberately off. A setpoint below
    # temperature_pid_engage_threshold has no ramp to perform, so it must not refuse --
    # and it must not leave a setpoint on the controller either.
    handler.sources["chamber_log"].values["ON/OFF monitor in PS"] = "FALSE"
    ack = await handler.to_temperature(ToTemperature(temperature=25, ramp_rate=10))

    for _ in range(200):
        event = await handler.next_update()
        if event is not None and event.task_result is not None:
            assert event.task_result["ok"] is True
            break
        await asyncio.sleep(0.01)
    else:
        pytest.fail("task never reported completion")

    assert handler.readout().current_task is None
    assert handler.sources["chamber_mi"].calls == []
    assert ack.task_id


async def test_to_temperature_below_the_pid_threshold_cools_down_when_still_hot(handler):
    # The sub-threshold branch keys off where the chamber *is*, not only what was
    # asked for. From 700C, asking for the pyrometer floor means "come down" -- it has
    # to go out as a real setpoint, not return a success that leaves the chamber hot.
    handler.sources["chamber_log"].values["HT Temp moni"] = "700.0"
    ack = await handler.to_temperature(ToTemperature(temperature=160, ramp_rate=10))

    for _ in range(200):
        event = await handler.next_update()
        if event is not None and event.task_result is not None:
            assert event.task_result["ok"] is True
            break
        await asyncio.sleep(0.01)
    else:
        pytest.fail("task never reported completion")

    # Ramp + setpoint, the way cool_down does it. No `Temperature Control PID`: the
    # controller cannot hold a sub-threshold setpoint, the substrate coasts to it.
    assert handler.sources["chamber_mi"].calls == [
        "Temperature Ramp 10.0\n",
        "Temperature Set 160.0\n",
    ]
    assert ack.task_id


# --- resuming a substrate ------------------------------------------------------


async def test_resume_substrate_restores_spent_positions(handler):
    """A resumed campaign must not hand back a pixel that has already been grown on.

    resume_substrate used to rebuild the Substrate with current_position_id = 0 and an
    empty accessed set, so restarting the node mid-campaign silently rewound to the
    first position and deposited on top of it.
    """
    info = await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=10, pixel_spacing=2.0,
    ))
    assert len(info.positions) == 3

    # Two growths happened before the restart.
    for pixel in (0, 1):
        await handler.growth_db.add_experiment(
            substrate_id=info.substrate_id, is_pixel=True, pixel_location=pixel,
        )

    handler.manager.substrates.clear()  # as if the node had restarted
    resumed = await handler.resume_substrate(ResumeSubstrate(substrate_id=info.substrate_id))

    assert resumed.current_pixel_index == 2
    assert handler.manager.current_substrate.accessible_positions == [info.positions[2].position]


async def test_resume_substrate_with_no_history_starts_at_zero(handler):
    info = await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=10, pixel_spacing=2.0,
    ))
    handler.manager.substrates.clear()
    resumed = await handler.resume_substrate(ResumeSubstrate(substrate_id=info.substrate_id))
    assert resumed.current_pixel_index == 0
    assert len(handler.manager.current_substrate.accessible_positions) == 3


async def test_register_substrate_materialises_one_sample_per_position(handler):
    info = await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=10, pixel_spacing=2.0,
        substrate_name="STO-42",
    ))
    rows = await handler.growth_db.get_samples_for_substrate(info.substrate_id)
    kinds = [r[4] for r in rows]
    assert kinds.count("substrate") == 1      # the root
    assert kinds.count("position") == 3       # one per growable position
    names = sorted(r[7] for r in rows if r[4] == "position")
    assert names == ["STO-42-p0", "STO-42-p1", "STO-42-p2"]


async def test_finishing_a_pixel_marks_its_sample_grown(handler):
    info = await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=10, pixel_spacing=2.0,
    ))
    await handler.finish_current_pixel(FinishCurrentPixel())

    grown = await handler.growth_db.find_sample(info.substrate_id, 0)
    still_planned = await handler.growth_db.find_sample(info.substrate_id, 1)
    assert grown[8] == "grown"
    assert still_planned[8] == "planned"


async def test_a_sample_is_active_from_its_first_growth_until_finished(handler):
    # DRY-FULL-01: a two-layer sample still read "planned" until finish_substrate.
    info = await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=10, pixel_spacing=2.0,
    ))
    project = await handler.manager.register_project("p")
    for _ in range(2):  # two layers on pixel 0
        await handler.manager.finish_experiment_record(
            substrate_id=info.substrate_id, project_id=project, experiment_uuid=uuid.uuid4().hex,
            temperature=600, pressure=0.1, laser_power=120, laser_repetition_rate=5,
            target_material="SrTiO3", num_pulse=100, is_pixel=True, pixel_index=0)
        assert (await handler.growth_db.find_sample(info.substrate_id, 0))[8] == "active"
    assert (await handler.growth_db.find_sample(info.substrate_id, 1))[8] == "planned"
    await handler.finish_current_pixel(FinishCurrentPixel())
    assert (await handler.growth_db.find_sample(info.substrate_id, 0))[8] == "grown"
    # A late record on a finished sample leaves it grown.
    await handler.manager.finish_experiment_record(
        substrate_id=info.substrate_id, project_id=project, experiment_uuid=uuid.uuid4().hex,
        temperature=600, pressure=0.1, laser_power=120, laser_repetition_rate=5,
        target_material="SrTiO3", num_pulse=100, is_pixel=True, pixel_index=0)
    assert (await handler.growth_db.find_sample(info.substrate_id, 0))[8] == "grown"


async def test_deposition_records_the_material_not_just_the_slot(handler):
    """The carousel's slot-to-material map is chamber config and changes when targets
    are swapped, so a step that recorded only `target_id: "A"` names a different
    material after the next swap. The name is resolved at journal time instead."""
    from lumi.contracts.payloads.experiment import PerformDeposition

    captured: list[dict] = []

    class Recorder:
        async def begin(self, kind, *, params=None, **_):
            captured.append(params or {})
            return 0

        async def end(self, *a, **k):
            pass

    handler.journal = Recorder()
    await handler.perform_deposition(PerformDeposition(
        target_id="A", num_pulse=500, laser_repetition_rate=2.78, is_dryrun=True,
    ))

    assert captured[0]["target_material"] == "SRO"   # FakeChamberConfig's TG1name
    assert captured[0]["target_id"] == "A"
    assert captured[0]["is_dryrun"] is True


async def test_start_storage_names_the_recording_after_the_sample(handler):
    """A record UUID alone doesn't say what was grown. The recording is named after
    the sample actually loaded -- which already carries its position, if it has one
    -- so a stray .hdf5 in storage can be traced back without opening it."""
    from lumi.contracts.payloads.experiment import StartStorage

    await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=10, pixel_spacing=2.0,
        substrate_name="STO-42",
    ))

    result = await handler.start_storage(StartStorage(project_name="demo"))

    assert result.storage_name.startswith("STO-42-p0_demo_")
    assert result.storage_name.endswith(result.record_uuid)


async def test_a_recording_carries_the_experiment_and_hears_about_its_tasks(handler):
    """The file explains itself without growth.db: project, sample, pixel and laser
    check go in its /meta/experiment, and each task's start and end in its /events."""
    from lumi.contracts.payloads.experiment import EndStorage, StartStorage

    storage = handler.manager.storage
    await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=10, pixel_spacing=2.0,
        substrate_name="STO-43",
    ))
    result = await handler.start_storage(StartStorage(project_name="demo", note="n", operator="op"))
    req = storage.requests[-1]
    assert (req.note, req.operator) == ("n", "op")
    assert req.context["sample_name"] == "STO-43-p0" and req.context["record_name"] == result.storage_name
    assert req.context["pixel_index"] == 0 and "laser_pulse_energy_set_mj" in req.context
    assert handler.readout().is_recording and handler.readout().recording_name == result.storage_name

    await handler.to_temperature(ToTemperature(temperature=200, ramp_rate=10))
    for _ in range(200):
        if any(e.kind == "task_finished" for e in storage.events):
            break
        await asyncio.sleep(0.01)
    kinds = [(e.kind, e.detail.get("kind")) for e in storage.events]
    assert kinds == [("task_started", "to_temperature"), ("task_finished", "to_temperature")]
    assert storage.events[1].detail["result"]["ok"] is True

    await handler.end_storage(EndStorage())
    assert not handler.readout().is_recording
    await handler.to_temperature(ToTemperature(temperature=200, ramp_rate=10))
    await asyncio.sleep(0.05)
    assert len(storage.events) == 2  # nothing recording: storage keeps nothing


async def test_a_recording_started_on_storage_still_hears_the_driver(handler):
    """The Deck can start a recording on the storage node itself; the driver's events
    (here the gun's standby) still go into it."""
    storage = handler.manager.storage
    storage.recording = True  # started elsewhere: the driver has no recording_name
    assert handler.manager.recording_name is None
    await handler.manager.add_recording_event("rheed_standby", "1500 mA", {"filament_ma": 1500})
    await handler.manager.add_recording_event("rheed_resume", "back", {})
    assert [e.kind for e in storage.events] == ["rheed_standby", "rheed_resume"]


async def test_a_storage_node_that_fails_is_left_alone_for_a_while(handler, monkeypatch):
    """With no recording of its own, the driver stops sending events for STORAGE_RETRY_S
    after storage fails, so a missing storage node does not slow every op."""
    from lumi.experiment import manager as mgr

    storage = handler.manager.storage
    clock = [1000.0]
    monkeypatch.setattr(mgr.time, "monotonic", lambda: clock[0])

    async def broken(req):
        storage.asked += 1
        raise TimeoutError("storage is down")

    monkeypatch.setattr(storage, "add_recording_event", broken)
    await handler.manager.add_recording_event("note", "a")
    await handler.manager.add_recording_event("note", "b")
    assert storage.asked == 1
    clock[0] += mgr.STORAGE_RETRY_S + 1
    await handler.manager.add_recording_event("note", "c")
    assert storage.asked == 2


async def test_start_storage_registers_its_project(handler):
    """A recording names its project, so that is the driver's project: in the file's
    context, and for the growth records after it, with no register_project first."""
    from lumi.contracts.payloads.experiment import StartStorage

    await handler.start_storage(StartStorage(project_name="demo"))
    assert handler.manager.project_name == "demo" and handler.manager.project_id is not None
    first = handler.manager.project_id
    assert handler.manager.storage.requests[-1].context["project_id"] == first
    await handler.start_storage(StartStorage(project_name="other"))
    assert handler.manager.project_name == "other" and handler.manager.project_id != first
    await handler.start_storage(StartStorage(project_name="demo"))
    assert handler.manager.project_id == first  # the same project, not a second one
    await handler.manager.start_storage("dry", is_dryrun=True)
    assert handler.manager.project_name == "demo"  # a dry run writes nothing


async def test_start_storage_falls_back_to_project_name_with_no_sample_loaded(handler):
    from lumi.contracts.payloads.experiment import StartStorage

    result = await handler.start_storage(StartStorage(project_name="demo"))

    assert result.storage_name == f"demo_{result.record_uuid}"


async def test_a_recording_pauses_and_goes_time_lapse_through_the_experiment_ops(handler):
    from lumi.contracts.payloads.experiment import SetStorageFrameInterval, StartStorage

    storage = handler.manager.storage
    started = await handler.start_storage(StartStorage(project_name="demo", frame_interval_s=30))
    assert storage.requests[-1].frame_interval_s == 30
    assert (await handler.pause_storage(Empty())).ok
    assert (await handler.resume_storage(Empty())).ok
    result = await handler.set_storage_frame_interval(SetStorageFrameInterval(interval_s=600))
    assert result.ok and result.storage_name == started.storage_name
    assert storage.events[-3:] == ["paused", "resumed", ("interval", 600.0)]


# --- bookkeeping corrections ---------------------------------------------------
# Registration was write-once: a substrate typed in with the wrong size, or a position
# finished by accident, had no way back, and the only way to keep depositing was to
# register a second, fictional substrate. These pin the undo paths.


async def test_update_substrate_fixes_a_mistyped_size_and_rebuilds_positions(handler):
    """The reported case: registered, then noticed the size was wrong.

    width drives _compute_positions, so correcting it has to re-derive the positions
    and their sample rows -- leaving a 3-position substrate that now says width=20
    would be worse than not allowing the edit at all.
    """
    info = await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=10, pixel_spacing=2.0,
        substrate_name="STO-42",
    ))
    assert len(info.positions) == 3

    fixed = await handler.update_substrate(UpdateSubstrate(width=20.0))

    # width=20, spacing=2 reaches +-4mm before the fixture's rheed_limit of +-3 bites,
    # so the RHEED drop is re-applied too rather than only on first registration.
    assert fixed.width == 20.0
    assert [p.position for p in fixed.positions] == [-2.0, 0.0, 2.0]
    rows = await handler.growth_db.get_samples_for_substrate(info.substrate_id)
    assert [r[4] for r in rows].count("position") == 3
    assert [r[4] for r in rows].count("substrate") == 1  # the root survives the rebuild

    # ...and it is persisted, not just patched in memory.
    handler.manager.substrates.clear()
    resumed = await handler.resume_substrate(ResumeSubstrate(substrate_id=info.substrate_id))
    assert resumed.width == 20.0


async def test_update_substrate_edits_description_without_touching_positions(handler):
    info = await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=10, pixel_spacing=2.0,
    ))
    before = [p.position for p in info.positions]

    updated = await handler.update_substrate(UpdateSubstrate(
        substrate_id=info.substrate_id, materials="LaAlO3", substrate_name="LAO-1",
    ))

    assert updated.materials == "LaAlO3"
    assert updated.substrate_name == "LAO-1"
    assert updated.orientation == "(001)"          # untouched fields keep their value
    assert [p.position for p in updated.positions] == before


async def test_update_substrate_refuses_geometry_once_a_growth_is_recorded(handler):
    """Renumbering pixels under an experiment row would relocate a growth that already
    happened. Descriptive fields stay editable -- the refusal is about geometry only."""
    info = await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=10, pixel_spacing=2.0,
    ))
    await handler.growth_db.add_experiment(
        substrate_id=info.substrate_id, is_pixel=True, pixel_location=0,
    )

    with pytest.raises(ValueError, match="cannot be changed"):
        await handler.update_substrate(UpdateSubstrate(width=20.0))

    renamed = await handler.update_substrate(UpdateSubstrate(substrate_name="STO-7"))
    assert renamed.substrate_name == "STO-7"


async def test_update_substrate_renames_its_samples_too(handler):
    """The root sample and the `<name>-p<index>` positions follow a rename; a sample
    renamed by hand keeps its own name."""
    info = await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=10, pixel_spacing=2.0,
        substrate_name="STO-42",
    ))
    rows = await handler.growth_db.get_samples_for_substrate(info.substrate_id)
    custom = next(r[0] for r in rows if r[5] == 2)
    await handler.growth_db.update_row("sample", custom, sample_name="the good one")

    await handler.update_substrate(UpdateSubstrate(substrate_name="HZO-1"))

    rows = await handler.growth_db.get_samples_for_substrate(info.substrate_id)
    assert {r[5]: r[7] for r in rows} == {0: "HZO-1-p0", 1: "HZO-1-p1", 2: "the good one",
                                          None: "HZO-1"}


async def test_after_the_last_position_the_current_sample_is_the_substrate(handler):
    # Every position finished, the substrate still on the chamber: the cool-down's steps
    # and snapshots belong to the root sample, not to nothing.
    info = await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=10, pixel_spacing=2.0, substrate_name="STO-9",
    ))
    rows = await handler.growth_db.get_samples_for_substrate(info.substrate_id)
    by_index = {r[5]: r[0] for r in rows}
    assert await handler.current_sample_id() == by_index[0]
    for _ in info.positions:
        await handler.finish_current_pixel(FinishCurrentPixel())
    assert await handler.current_sample_id() == by_index[None]


async def test_reopen_position_undoes_an_accidental_finish(handler):
    """The other reported case: finished a substrate by mistake and had to register a
    fake one to carry on. Nothing was deposited, so the position goes straight back."""
    info = await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=10, pixel_spacing=2.0,
    ))
    await handler.finish_substrate(Empty())
    assert handler.manager.current_substrate.current_position_id == 1

    result = await handler.reopen_position(ReopenPosition())

    assert result.index == 0
    assert result.substrate.current_pixel_index == 0
    sample = await handler.growth_db.find_sample(info.substrate_id, 0)
    assert sample[8] == "planned"
    assert len(handler.manager.current_substrate.accessible_positions) == 3


async def test_reopen_position_survives_a_resume(handler):
    """An accidental finish writes no experiment row, so restore_progress agrees the
    position is free -- the undo is not just an in-memory patch."""
    info = await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=10, pixel_spacing=2.0,
    ))
    await handler.finish_substrate(Empty())
    await handler.reopen_position(ReopenPosition())

    handler.manager.substrates.clear()
    resumed = await handler.resume_substrate(ResumeSubstrate(substrate_id=info.substrate_id))
    assert resumed.current_pixel_index == 0


async def test_reopen_position_refuses_a_position_that_was_really_grown(handler):
    info = await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=10, pixel_spacing=2.0,
    ))
    await handler.growth_db.add_experiment(
        substrate_id=info.substrate_id, is_pixel=True, pixel_location=0,
    )
    await handler.finish_substrate(Empty())

    with pytest.raises(ValueError, match="recorded growth"):
        await handler.reopen_position(ReopenPosition(index=0))

    forced = await handler.reopen_position(ReopenPosition(index=0, force=True))
    assert forced.index == 0


async def test_list_substrates_reports_what_is_left_and_hides_retired(handler):
    """resume_substrate takes an id and nothing offered a way to learn one."""
    first = await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=10, pixel_spacing=2.0,
        substrate_name="STO-42",
    ))
    await handler.growth_db.add_experiment(
        substrate_id=first.substrate_id, is_pixel=True, pixel_location=0,
    )
    second = await handler.register_substrate(RegisterSubstrate(
        materials="LaAlO3", orientation="(001)", width=10, positions=[0.0],
    ))

    # Newest first by default -- what a browsing UI wants on page one.
    listed = await handler.list_substrates(ListSubstrates())
    assert [s.substrate_id for s in listed.substrates] == [second.substrate_id, first.substrate_id]
    assert listed.page.total == 2
    oldest = listed.substrates[-1]
    assert oldest.substrate_name == "STO-42"
    assert (oldest.num_positions, oldest.num_used) == (3, 1)
    assert oldest.created_at is not None and oldest.created_at_iso.endswith("Z")

    ascending = await handler.list_substrates(ListSubstrates(order="asc"))
    assert [s.substrate_id for s in ascending.substrates] == [first.substrate_id, second.substrate_id]

    await handler.retire_substrate(RetireSubstrate(substrate_id=second.substrate_id))

    hidden = await handler.list_substrates(ListSubstrates())
    assert [s.substrate_id for s in hidden.substrates] == [first.substrate_id]
    assert hidden.page.total == 1  # the pager's total respects the filter too
    with_retired = await handler.list_substrates(ListSubstrates(include_retired=True))
    assert len(with_retired.substrates) == 2
    assert with_retired.substrates[0].state == "retired"


async def test_retire_substrate_keeps_its_samples_and_is_reversible(handler):
    """Retiring is the delete that isn't one: growth.db has no restore path, so a
    mistaken registration is hidden rather than removed."""
    info = await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=10, pixel_spacing=2.0,
    ))
    await handler.retire_substrate(RetireSubstrate(substrate_id=info.substrate_id))

    assert len(await handler.growth_db.get_samples_for_substrate(info.substrate_id)) == 4
    assert await handler.growth_db.get_substrate(info.substrate_id) is not None

    restored = await handler.retire_substrate(
        RetireSubstrate(substrate_id=info.substrate_id, retire=False)
    )
    assert restored.state == "active"


async def test_unload_substrate_leaves_the_record_alone(handler):
    """register/resume push onto a stack, so loading the wrong substrate used to need
    a node restart."""
    info = await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=10, pixel_spacing=2.0,
    ))

    after = await handler.unload_substrate(Empty())

    assert after.substrate is None
    assert handler.readout().mode == "idle"
    assert await handler.growth_db.get_substrate(info.substrate_id) is not None


async def test_migration_adds_state_to_a_database_without_it(tmp_path):
    """An existing growth.db predates the column; CREATE TABLE IF NOT EXISTS is a
    no-op on it, so the migration is the only thing that keeps it readable."""
    db = GrowthDB(str(tmp_path / "old.db"))
    await db.connect()
    await db.conn.execute(
        """CREATE TABLE substrate (
            substrate_id INTEGER PRIMARY KEY, substrate_uuid VARCHAR(100) NOT NULL,
            materials VARCHAR(100) NOT NULL, orientation VARCHAR(50), height FLOAT,
            width FLOAT, thickness FLOAT, pixel_spacing FLOAT, positions TEXT,
            manufacture VARCHAR(50), manufacture_date VARCHAR(50), substrate_name TEXT
        )"""
    )
    await db.conn.execute(
        "INSERT INTO substrate (substrate_uuid, materials) VALUES ('u-1', 'SrTiO3')"
    )
    await db.conn.commit()

    await db.create_database()

    assert "state" in {c[1] for c in await db.get_table_columns("substrate")}
    assert [r[0] for r in await db.get_substrates()] == [1]  # the old row is still listed
    await db.close()


async def test_migration_fills_in_the_pyrometer_emissivity_of_old_growths(tmp_path):
    """Growths from before the column get the emissivity the pyrometer ran at then:
    0.65 before experiment 23, 0.262 from it. A later restart leaves them alone."""
    db = GrowthDB(str(tmp_path / "old.db"))
    await db.connect()
    await db.conn.execute(
        """CREATE TABLE experiment (
            experiment_id INTEGER PRIMARY KEY, experiment_uuid VARCHAR(100), substrate_id INTEGER,
            temperature FLOAT, experiment_created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )"""
    )
    await db.conn.executemany(
        "INSERT INTO experiment (experiment_id, temperature) VALUES (?, 650)", [(22,), (23,)])
    await db.conn.commit()

    await db.create_database()
    rows = {r["experiment_id"]: r["pyrometer_emissivity"] for r in await db.list_rows("experiment")}
    assert rows == {22: 0.65, 23: 0.262}

    await db.update_row("experiment", 22, pyrometer_emissivity=0.6)  # corrected by hand
    await db.create_database()
    rows = {r["experiment_id"]: r["pyrometer_emissivity"] for r in await db.list_rows("experiment")}
    assert rows == {22: 0.6, 23: 0.262}
    await db.close()


# --- growth.db as data: the CRUD surface a management UI reads ------------------


async def test_list_query_pages_and_windows_by_time(handler):
    """One query shape for every entity: limit/offset for 'the last 5', since/until
    for 'registered this month'. Neither was expressible before."""
    for i in range(7):
        await handler.register_substrate(RegisterSubstrate(
            materials="SrTiO3", orientation="(001)", width=10, positions=[0.0],
            substrate_name=f"STO-{i}",
        ))

    page = await handler.list_substrates(ListSubstrates(limit=5))
    assert len(page.substrates) == 5
    assert page.page.total == 7          # the total ignores the limit, as a pager needs
    assert page.page.has_more is True

    second = await handler.list_substrates(ListSubstrates(limit=5, offset=5))
    assert len(second.substrates) == 2
    assert second.page.has_more is False

    # A window that starts in the future matches nothing; one that starts in the past
    # matches everything. Both ends are honoured.
    assert (await handler.list_substrates(
        ListSubstrates(since=time.time() + 3600))).page.total == 0
    assert (await handler.list_substrates(
        ListSubstrates(since=time.time() - 3600))).page.total == 7
    assert (await handler.list_substrates(
        ListSubstrates(until=time.time() - 3600))).page.total == 0


async def test_list_substrates_search_matches_descriptive_columns(handler):
    await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=10, positions=[0.0],
        substrate_name="STO-42",
    ))
    await handler.register_substrate(RegisterSubstrate(
        materials="LaAlO3", orientation="(001)", width=10, positions=[0.0],
        substrate_name="LAO-1",
    ))

    assert (await handler.list_substrates(ListSubstrates(search="LaAlO"))).page.total == 1
    assert (await handler.list_substrates(ListSubstrates(search="STO"))).page.total == 1
    assert (await handler.list_substrates(ListSubstrates(search="(001)"))).page.total == 2


async def test_timestamps_are_epoch_and_iso_for_the_same_instant(handler):
    """Every timestamped payload carries both renderings of one stored column, so a
    UI gets something sortable and something printable without parsing."""
    info = await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=10, positions=[0.0],
    ))
    full = await handler.get_substrate(SubstrateId(substrate_id=info.substrate_id))

    assert isinstance(full.created_at, float)
    assert full.created_at_iso.endswith("Z")
    # Same instant, not two clocks: the ISO string parses back to the epoch value.
    from lumi.experiment.db import to_epoch
    assert to_epoch(full.created_at_iso) == pytest.approx(full.created_at, abs=1)
    assert full.created_at == pytest.approx(time.time(), abs=60)


async def test_project_crud_round_trip(handler):
    project_id = (await handler.register_project(
        RegisterProject(project_name="demo", description="first pass")
    )).project_id

    listed = await handler.list_projects(ListQuery())
    assert [p.project_id for p in listed.projects] == [project_id]
    assert listed.projects[0].description == "first pass"
    assert listed.projects[0].created_at is not None

    renamed = await handler.update_project(
        UpdateProject(project_id=project_id, project_name="demo-v2")
    )
    assert renamed.project_name == "demo-v2"
    assert renamed.description == "first pass"   # untouched field survives

    retired = await handler.retire_project(RetireProject(project_id=project_id))
    assert retired.state == "retired"
    assert (await handler.list_projects(ListQuery())).page.total == 0
    assert (await handler.list_projects(ListQuery(include_retired=True))).page.total == 1

    restored = await handler.retire_project(RetireProject(project_id=project_id, retire=False))
    assert restored.state == "active"


async def test_update_experiment_corrects_a_mistyped_reading(handler):
    """The measured values are what a person read off an instrument, so correcting
    one is a correction -- but identity is not editable."""
    info = await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=10, pixel_spacing=2.0,
    ))
    experiment_id = await handler.growth_db.add_experiment(
        substrate_id=info.substrate_id, is_pixel=True, pixel_location=0,
        temperature=700.0, pressure=1e-2,
    )

    fixed = await handler.update_experiment(
        UpdateExperiment(experiment_id=experiment_id, pressure=1e-4)
    )
    assert fixed.pressure == pytest.approx(1e-4)
    assert fixed.temperature == pytest.approx(700.0)      # untouched
    assert fixed.substrate_id == info.substrate_id        # identity is not editable

    listed = await handler.list_experiments(ListExperiments(substrate_id=info.substrate_id))
    assert [e.experiment_id for e in listed.experiments] == [experiment_id]
    assert listed.experiments[0].pressure == pytest.approx(1e-4)


async def test_retiring_a_mistaken_growth_hands_its_pixel_back(handler):
    """The payoff of soft-deleting rather than deleting: a dry run logged as a real
    growth stops consuming a position, and the loaded substrate notices immediately."""
    info = await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=10, pixel_spacing=2.0,
    ))
    experiment_id = await handler.growth_db.add_experiment(
        substrate_id=info.substrate_id, is_pixel=True, pixel_location=0,
    )
    handler.manager.substrates.clear()
    resumed = await handler.resume_substrate(ResumeSubstrate(substrate_id=info.substrate_id))
    assert resumed.current_pixel_index == 1          # position 0 is spent

    await handler.retire_experiment(RetireExperiment(experiment_id=experiment_id))

    # In memory now...
    assert handler.manager.current_substrate.current_position_id == 0
    # ...and on the next resume, because get_used_pixel_indices skips retired rows.
    handler.manager.substrates.clear()
    again = await handler.resume_substrate(ResumeSubstrate(substrate_id=info.substrate_id))
    assert again.current_pixel_index == 0


async def test_measurement_crud_and_epoch_timestamp(handler):
    info = await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=10, pixel_spacing=2.0,
    ))
    sample = (await handler.growth_db.find_sample(info.substrate_id, 0))[0]
    measurement_id = (await handler.add_measurement(AddMeasurement(
        sample_id=sample, kind="rheed_metric", value=0.42, detail={"note": "draft"},
    ))).measurement_id

    one = await handler.get_measurement(MeasurementId(measurement_id=measurement_id))
    assert isinstance(one.created_at, float)         # was a raw SQLite string before
    assert one.created_at_iso.endswith("Z")
    assert one.value == pytest.approx(0.42)

    fixed = await handler.update_measurement(UpdateMeasurement(
        measurement_id=measurement_id, value=0.51, detail={"note": "final"},
    ))
    assert fixed.value == pytest.approx(0.51)
    assert fixed.detail == {"note": "final"}

    await handler.retire_measurement(RetireMeasurement(measurement_id=measurement_id))
    # A wrong value stops reaching an optimiser without vanishing from the record.
    assert (await handler.list_measurements(ListMeasurements())).page.total == 0
    assert (await handler.list_measurements(
        ListMeasurements(include_retired=True))).page.total == 1


async def test_update_sample_renames_without_touching_geometry(handler):
    info = await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=10, pixel_spacing=2.0,
    ))
    sample_id = (await handler.growth_db.find_sample(info.substrate_id, 1))[0]

    updated = await handler.update_sample(UpdateSample(
        sample_id=sample_id, sample_name="corner-piece", notes="cleaved 2026-09-18",
    ))
    assert updated.sample_name == "corner-piece"
    assert updated.notes == "cleaved 2026-09-18"
    assert updated.pixel_index == 1                  # identity untouched

    listed = await handler.list_samples(ListSamples(substrate_id=info.substrate_id))
    assert listed.page.total == 4                    # root + 3 positions
    assert any(s.sample_name == "corner-piece" for s in listed.samples)


async def test_list_samples_without_substrate_id_lists_every_substrate(handler):
    """Leaving substrate_id out is the history view's "all substrates": it must not
    quietly narrow to the substrate currently in the chamber, and a search with it
    has to reach every substrate too."""
    first = await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=10, pixel_spacing=2.0,
    ))
    second = await handler.register_substrate(RegisterSubstrate(
        materials="LaAlO3", orientation="(001)", width=10, pixel_spacing=2.0,
    ))
    sample_id = (await handler.growth_db.find_sample(first.substrate_id, 1))[0]
    await handler.update_sample(UpdateSample(sample_id=sample_id, sample_name="corner-piece"))

    listed = await handler.list_samples(ListSamples())
    assert {s.substrate_id for s in listed.samples} >= {first.substrate_id, second.substrate_id}

    found = await handler.list_samples(ListSamples(search="corner-piece"))
    assert [s.sample_id for s in found.samples] == [sample_id]


async def test_steps_are_not_editable(handler):
    """The journal is the audit trail: it gets a reader and no writer, so what
    happened cannot be quietly rewritten after the fact."""
    with pytest.raises(ValueError, match="not editable"):
        await handler.growth_db.update_row("step", 1, kind="something-else")
    with pytest.raises(ValueError, match="cannot be retired"):
        await handler.growth_db.set_row_state("step", 1, "retired")


async def test_unknown_column_raises_rather_than_no_opping(handler):
    info = await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=10, positions=[0.0],
    ))
    with pytest.raises(ValueError, match="not editable on substrate"):
        await handler.growth_db.update_row("substrate", info.substrate_id, colour="blue")


async def _task_result(handler) -> dict:
    for _ in range(200):
        event = await handler.next_update()
        if event is not None and event.task_result is not None:
            return event.task_result
        await asyncio.sleep(0.01)
    pytest.fail("task never reported completion")


async def test_to_temperature_without_wait_leaves_pascal_free(handler):
    # wait=false drops the trailing blocking `Temperature Set`, the command that holds
    # PASCAL's queue until the substrate arrives.
    handler.sources["chamber_log"].values["HT Temp moni"] = "300.0"
    await handler.to_temperature(ToTemperature(temperature=700, ramp_rate=10, wait=False))
    assert (await _task_result(handler))["ok"] is True
    assert handler.sources["chamber_mi"].calls == [
        "Temperature Set 700.0 (Nowait)\n",
        "Temperature Ramp 10.0\n",
        "Temperature Control PID\n",
    ]


async def test_turning_the_heating_laser_off_hot_is_refused(handler):
    handler.sources["chamber_log"].values["HT Temp moni"] = "650.0"
    with pytest.raises(RuntimeError, match="cool_down first"):
        await handler.turn_off_heating_laser(TurnOffHeatingLaser())
    assert handler.sources["chamber_mi"].calls == []

    await handler.turn_off_heating_laser(TurnOffHeatingLaser(force=True))
    assert "Heating Laser OFF" in "".join(handler.sources["chamber_mi"].calls)


async def test_turning_the_heating_laser_off_cold_goes_through(handler):
    handler.sources["chamber_log"].values["HT Temp moni"] = "160.0"
    await handler.turn_off_heating_laser(TurnOffHeatingLaser())
    assert handler.sources["chamber_mi"].calls


async def test_laser_power_check_always_goes_to_clear(handler):
    await handler.begin_set_laser_power(BeginSetLaserPower(laser_power=1.8))
    calls = handler.sources["chamber_mi"].calls
    assert "Select Target Clear\n" in calls
    sent = len(calls)
    await handler.confirm_laser_power(ConfirmLaserPower(measured_power=1.75))
    # Confirming sends nothing: the carousel stays at Clear.
    assert len(calls) == sent


@pytest.mark.parametrize("tg_no, slot, name", [(0, "A", "SRO"), (6, "Clear", "Clear"), (3, None, None)])
async def test_current_target_reads_the_zero_based_log_number(handler, tg_no, slot, name):
    handler.manager.target_mapper = {"A": "TG1name", "Clear": "TG7name"}
    handler.sources["chamber_config"].tg_values = {"TG1name": "SRO", "TG7name": "Clear"}
    handler.sources["chamber_log"].values["TG No."] = str(tg_no)
    current = await handler.get_current_target(Empty())
    assert (current.tg_no, current.target_id, current.target_name) == (tg_no, slot, name)


class _MiClient:
    def __init__(self, executions: list[MIExecution]) -> None:
        self.executions = executions

    async def list_execution(self) -> MIExecutionList:
        return MIExecutionList(executions=self.executions)


class ProbeMi(FakeMi):
    def __init__(self, *, runs: bool, executions: list[MIExecution] | None = None) -> None:
        super().__init__()
        self.runs = runs
        self.client = _MiClient(executions or [])

    async def execute(self, cmd, timeout: float = 30.0, raise_on_abort: bool = True):
        await super().execute(cmd, timeout)
        if not self.runs:
            raise TimeoutError("MI command did not finish")


@pytest.mark.parametrize("mi, status", [
    (ProbeMi(runs=True), "on"),
    (ProbeMi(runs=False), "off"),
    (ProbeMi(runs=True, executions=[MIExecution(commands="Wait 600 sec (0)\n", commands_uuid="x",
                                                state="Running")]), "busy"),
    # The probe from an earlier "off" still queued: still off, and no second probe.
    (ProbeMi(runs=True, executions=[MIExecution(commands="Wait 0 sec (0)\n", commands_uuid="y",
                                                state="")]), "off-queued"),
])
async def test_check_mi_mode(handler, mi, status):
    handler.manager.chamber = MiChamber(mi, handler.sources["chamber_log"])
    result = await handler.check_mi_mode(CheckMiMode(timeout_s=1))
    assert result.status == status.removesuffix("-queued")
    # Busy never sends the probe: it would only queue behind the running script.
    sends = status in ("on", "off")
    assert mi.calls == (["Wait 0 sec (0)\n"] if sends else [])


async def test_to_temperature_sets_the_target_before_engaging_pid(handler):
    # Target, ramp rate, then PID on: engaged first, PID would chase whatever setpoint
    # the controller still holds (after the warm-up, the cold 160).
    handler.sources["chamber_log"].values["HT Temp moni"] = "300.0"
    await handler.to_temperature(ToTemperature(temperature=700, ramp_rate=10))

    for _ in range(200):
        event = await handler.next_update()
        if event is not None and event.task_result is not None:
            assert event.task_result["ok"] is True
            break
        await asyncio.sleep(0.01)
    else:
        pytest.fail("task never reported completion")

    assert handler.sources["chamber_mi"].calls == [
        "Temperature Set 700.0 (Nowait)\n",
        "Temperature Ramp 10.0\n",
        "Temperature Control PID\n",
        "Temperature Set 700.0\n",
    ]


# --- motion: one move at a time -------------------------------------------------


class SlowMi(FakeMi):
    """Every MI command takes `delay` seconds, like a carousel that is revolving."""

    def __init__(self, delay: float) -> None:
        super().__init__()
        self.delay = delay

    async def execute(self, cmd, timeout: float = 30.0):
        await asyncio.sleep(self.delay)
        return await super().execute(cmd, timeout)


async def test_a_second_move_is_refused_while_the_first_is_running(handler):
    handler.manager.chamber = MiChamber(SlowMi(0.2), handler.sources["chamber_log"])
    first = asyncio.create_task(handler.rotate_sample_to(SampleAngle(angle=90.0)))
    await asyncio.sleep(0.05)

    # A caller that retried after a timeout must not start a second move under the first.
    with pytest.raises(RuntimeError, match="rotate_sample_to is still moving"):
        await handler.set_target(SetTarget(target_id="A"))
    await first

    # Released once it finished, and after a move that failed too.
    handler.manager.chamber = MiChamber(FakeMi(), handler.sources["chamber_log"])
    await handler.rotate_sample_by(SampleAngle(angle=10.0))
    handler.manager.chamber = MiChamber(None, handler.sources["chamber_log"])
    with pytest.raises(AttributeError):
        await handler.rotate_sample_by(SampleAngle(angle=10.0))
    assert handler._motion is None


async def test_nothing_else_moves_while_a_deposition_runs(handler):
    handler.manager.chamber = MiChamber(SlowMi(0.1), handler.sources["chamber_log"])
    await handler.perform_deposition(PerformDeposition(
        num_pulse=10, laser_repetition_rate=5.0, target_id="A", is_dryrun=True,
    ))
    with pytest.raises(RuntimeError, match="perform_deposition is still moving"):
        await handler.move_mask_to_position(MoveMask(position=50.0))

    for _ in range(200):
        event = await handler.next_update()
        if event is not None and event.task_result is not None:
            break
        await asyncio.sleep(0.01)
    assert handler._motion is None
    handler.manager.chamber = MiChamber(FakeMi(), handler.sources["chamber_log"])
    await handler.move_mask_to_position(MoveMask(position=50.0))


# --- pressure: by hand on the real chamber, direct in the simulator ----------------


async def test_set_pressure_setpoint_asks_a_person_on_the_real_chamber(handler):
    assert handler.pressure_by_hand  # the default: a real chamber
    await handler.set_pressure_setpoint(SetPressureSetpoint(pressure=0.1))

    pending = handler.readout().pending_confirmation
    assert pending is not None and pending.kind == "pressure"
    assert "0.1 Torr" in pending.message
    # Nothing commanded: the person sets it at the gauge.
    assert handler.sources["chamber_mi"].calls == []

    await handler.confirm(ConfirmProceed(confirmation_id=pending.id))
    assert handler.readout().pending_confirmation is None


async def test_set_pressure_setpoint_sets_it_directly_in_the_simulator(handler):
    handler.pressure_by_hand = False
    await handler.set_pressure_setpoint(SetPressureSetpoint(pressure=0.1))
    assert handler.readout().pending_confirmation is None
    assert handler.sources["chamber_mi"].calls == ["Set Pressure= 1.00E-1\n"]


async def test_rheed_on_is_refused_under_legacy_mi_mode(handler):
    from lumi.contracts.payloads.experiment import RheedOn
    with pytest.raises(RuntimeError, match="needs pld-service"):
        await handler.rheed_on(RheedOn())


async def test_rheed_on_by_a_person_is_a_pending_confirmation_until_finished(handler):
    from lumi.contracts.payloads.experiment import FinishRheedOn, RheedOn
    from lumi.experiment.rheed_gun import RheedGun
    from test_rheed_gun import FAST, FakeGun

    gun = FakeGun()
    handler.manager.chamber = gun
    handler.manager.rheed_gun = RheedGun(gun, FAST)
    result = await handler.rheed_on(RheedOn(judge="person"))
    assert result.searching and handler._pending.kind == "rheed_emission"
    assert "1800 | 30.12" in handler._pending.message
    with pytest.raises(ValueError, match="no pending 'rheed_gain'"):
        await handler.confirm_rheed_gain(Empty())
    with pytest.raises(ValueError, match="finish_rheed_on .* or rheed_off"):  # no dismissing it
        await handler.confirm(ConfirmProceed(confirmation_id=handler._pending.id))
    assert handler._pending.kind == "rheed_emission" and handler.manager.rheed_gun.searching
    pending_id = handler._pending.id
    await handler.rheed_emission_step_up(Empty())
    assert "1850 | 35.12" in handler._pending.message and handler._pending.id == pending_id
    assert handler.readout().rheed_search.judge == "person"
    result = await handler.finish_rheed_on(FinishRheedOn(filament_ma=1800))
    assert handler._pending is None and not result.searching and gun.r.filament_set_ma == 1800
    assert handler.readout().rheed_search is None
    with pytest.raises(RuntimeError, match="no emission search is open"):
        await handler.rheed_emission_step_up(Empty())
    # The automatic rule, asked for: no confirmation.
    result = await handler.rheed_on(RheedOn(judge="rule"))
    assert not result.searching and handler._pending is None
    # A search that fails midway still leaves the stream right.
    await handler.rheed_on(RheedOn(judge="person"))
    gun.refuse["set_rheed_focus"] = "focus link down"
    with pytest.raises(RuntimeError, match="focus step"):
        await handler.finish_rheed_on(FinishRheedOn())
    assert handler._pending is None and handler.readout().rheed_search is None


async def test_the_gun_standby_is_on_the_state_and_the_update_stream(handler):
    # What the Deck shows with Resume, also after a reload.
    from lumi.contracts.payloads.experiment import RheedOn, RheedStandby
    from lumi.experiment.rheed_gun import RheedGun
    from test_rheed_gun import FAST, StandbyGun

    gun = StandbyGun()
    handler.manager.chamber = gun
    handler.manager.rheed_gun = RheedGun(gun, FAST)
    await handler.rheed_on(RheedOn(judge="rule"))
    result = await handler.rheed_standby(RheedStandby())
    standby = handler.readout().rheed_standby
    assert standby is not None and standby.filament_ma == 1400 and standby.working_ma == 1950
    assert result.standby["filament_ma"] == 1400
    event = None
    while (nxt := await handler.next_update()) is not None:
        event = nxt
    assert event.rheed_standby == standby
    await handler.rheed_resume(Empty())
    assert handler.readout().rheed_standby is None and gun.r.filament_set_ma == 1950


async def test_rheed_on_by_the_agent_asks_no_confirmation(handler):
    from lumi.contracts.payloads.experiment import FinishRheedOn, RheedOn
    from lumi.experiment.rheed_gun import RheedGun
    from test_rheed_gun import FAST, FakeCamera, FakeGun

    gun = FakeGun()
    handler.manager.chamber = gun
    handler.manager.rheed_gun = RheedGun(gun, FAST, intensity=FakeCamera(gun))  # judge: agent
    result = await handler.rheed_on(RheedOn())
    assert result.searching and result.judge == "agent" and handler._pending is None
    result = await handler.rheed_emission_step_up(Empty())
    assert handler._pending is None and result.emission_steps[-1]["rheed_signal"] is not None
    search = handler.readout().rheed_search  # what the Deck shows, Stop here and Abort
    assert search.judge == "agent" and [s["filament_ma"] for s in search.steps] == [1800, 1850]
    assert search.steps[-1]["rheed_signal"] is not None and "rising" in search.saturation
    event = None
    while (nxt := await handler.next_update()) is not None:
        event = nxt
    assert event.rheed_search == search and event.pending_confirmation is None
    result = await handler.finish_rheed_on(FinishRheedOn())
    assert not result.searching and gun.r.filament_set_ma == 1850 and handler._pending is None
    assert handler.readout().rheed_search is None
    while (nxt := await handler.next_update()) is not None:
        event = nxt
    assert event.rheed_search is None


async def test_a_dry_run_start_storage_names_no_recording(handler):
    started = await handler.manager.start_storage("dry", is_dryrun=True)
    assert started["ok"] and started["record_uuid"] and started["storage_name"] is None
    assert "nothing recorded" in started["message"] and handler.manager.recording_name is None
    assert "no recording" in (await handler.manager.end_storage(is_dryrun=True))["message"]


# --- RHEED integration boxes an agent draws -------------------------------------


class FakeIntegrator:
    """rheed.integrator / rheed.stft: the registered boxes."""

    def __init__(self, boxes=None) -> None:
        self.boxes = dict(boxes or {})

    async def register(self, req):
        self.boxes[req.bbox_id] = req.bbox
        return Ack()

    async def remove(self, req):
        self.boxes.pop(req.bbox_id, None)
        return Ack()

    async def bboxes(self):
        from lumi.contracts.payloads.rheed import BBoxList

        return BBoxList(bboxes=self.boxes)


class FramedCamera(FakeRheedCamera):
    async def image(self):
        import numpy as np

        return None, np.zeros((540, 720), dtype=np.uint16)


async def test_an_agent_draws_its_own_boxes_and_never_the_operators(handler):
    from lumi.contracts.payloads.experiment import AddRheedBox, EndStorage, RemoveRheedBox, StartStorage
    from lumi.contracts.payloads.rheed import BBox

    operator = BBox(x=10, y=10, width=20, height=20)
    integrator, stft = FakeIntegrator({0: operator}), FakeIntegrator()
    handler.sources.update(rheed_integrator=integrator, rheed_stft=stft, rheed_camera=FramedCamera())

    result = await handler.add_rheed_box(AddRheedBox(x=340, y=200, width=30, height=24,
                                                     label="specular", stft=True))
    assert result.bbox_id == 1000 and set(result.bboxes) == {0, 1000}
    assert result.labels == {1000: "specular"} and 1000 in stft.boxes
    assert integrator.boxes[0] == operator  # the operator's box is untouched
    result = await handler.add_rheed_box(AddRheedBox(x=0, y=400, width=40, height=40, label="background"))
    assert result.bbox_id == 1001 and 1001 not in stft.boxes

    with pytest.raises(ValueError, match="runs past the RHEED frame, 720 x 540"):
        await handler.add_rheed_box(AddRheedBox(x=700, y=0, width=40, height=10))
    with pytest.raises(ValueError, match="the operator's"):
        await handler.remove_rheed_box(RemoveRheedBox(bbox_id=0))

    await handler.start_storage(StartStorage(project_name="demo"))
    with pytest.raises(RuntimeError, match="would cut its trace"):
        await handler.remove_rheed_box(RemoveRheedBox(bbox_id=1001))
    await handler.add_rheed_box(AddRheedBox(x=100, y=100, width=10, height=10, label="rod"))
    # A box drawn mid-recording is an event in it, so the trace's start is explained.
    assert [e.kind for e in handler.sources["storage"].events if "rheed_box" in e.kind] == ["rheed_box_added"]
    await handler.end_storage(EndStorage())
    result = await handler.remove_rheed_box(RemoveRheedBox(bbox_id=1000))
    assert set(result.bboxes) == {0, 1001, 1002} and 1000 not in stft.boxes
    assert result.labels == {1001: "background", 1002: "rod"}
    boxes = handler.readout().rheed_boxes  # what the Deck subscribes to
    assert {i: b.label for i, b in boxes.items()} == {1001: "background", 1002: "rod"}

    # A rheed node restart drops every box; the agent's come back, not the operator's.
    integrator.boxes.clear()
    stft.boxes.clear()
    assert await handler.sync_rheed_boxes() == [1001, 1002]
    assert set(integrator.boxes) == {1001, 1002} and integrator.boxes[1001].width == 40
    assert await handler.sync_rheed_boxes() == []
