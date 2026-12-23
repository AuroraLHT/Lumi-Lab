"""The experiment driver on pld-service: `PldChamber` under `ExperimentHandler`.

T0: no broker. Two layers:

- a recording fake of `ChamberPldClient`, for exactly which `chamber.pld` op each
  experiment op issues, with which fields, in which order;
- the whole path in-process -- ExperimentHandler -> manager -> PldChamber -> the chamber
  node's PldHandler -> gRPC -> SimPldService -- for the flows that matter end to end.
"""

from __future__ import annotations

import asyncio
import math

import pytest
import pytest_asyncio

from lumi.base.mq.client import RemoteError
from lumi.contracts.payloads.common import Empty
from lumi.contracts.payloads.experiment import (
    BeginSetLaserPower,
    CheckMiMode,
    ConfirmLaserTest,
    ExperimentId,
    FinishExperimentRecord,
    ListLaserTests,
    MoveMask,
    PerformDeposition,
    PerformPreablation,
    SetTargetPreablation,
    SampleAngle,
    SetLaserEnergy,
    SetLaserHv,
    SetMfcControl,
    SetPressureControl,
    SetPressureSetpoint,
    SetTarget,
    StartMiLogging,
    CancelTask,
    CoolDown,
    StopDeposition,
    Anneal,
    AnnealStep,
    ToTemperature,
)
from lumi.contracts.payloads.pld import (
    PldChamberState,
    PldExcimer,
    PldGas,
    PldHeater,
    PldLaser,
    PldMotion,
    PldPressures,
    PldPump,
    PldReply,
)
from lumi.experiment.chamber import MiChamber, PldChamber, PldRefused, readings_from_state
from lumi.experiment.db import GrowthDB
from lumi.experiment.handlers import ExperimentHandler
from lumi.experiment.manager import ExperimentBounds, PLDChamberConfiguration

from test_handlers import LOG_VALUES, FakeChamberConfig, FakeChamberLog, FakeMi, FakeRheedCamera, FakeStorage


def hot_state(**heater) -> PldChamberState:
    """A chamber with the heater running at 300 C under manual current, axes locked."""
    return PldChamberState(
        connected=True, backend="TWIN",
        heater=PldHeater(temperature=300.0, started=True, power_on=True, current_set=6.0, **heater),
        motion=PldMotion(target="A", sample_angle=350.0, mask_position=100.0),
        pressures=PldPressures(ig1=1e-6, ig1_on=True, cdg10=0.0),
        valves={"MV10": True, "MV3": True},
        pumps={"TMP1": PldPump(running=True), "DP1": PldPump(running=True)},
        excimer=PldExcimer(opmode="ON"),
    )


class FakePldClient:
    def __init__(self, state: PldChamberState) -> None:
        self.state = state
        self.calls: list[tuple[str, dict]] = []
        self.actors: list[str | None] = []
        self.refuse: dict[str, str] = {}
        #: An ok reply's message other than "done", by op.
        self.answers: dict[str, str] = {}
        self.raise_remote: str | None = None
        #: Ops that block, as a real fire or carousel move does, until `release` is set.
        self.blocking: set[str] = set()
        self.release = asyncio.Event()
        #: pld-service's [target_names], slot -> material.
        self.target_names = {"A": "SRO"}
        #: pld-service's recent_events.
        self.events: list = []

    async def get_settings(self):
        from lumi.contracts.payloads.pld import PldSetting, PldSettings

        return PldSettings(settings=[PldSetting(section="target_names", key=k, value=v)
                                     for k, v in self.target_names.items()])

    async def call(self, op, req=None, *, actor=None):
        self.actors.append(actor)
        if self.raise_remote:
            raise RemoteError("chamber.pld", op, "RuntimeError", self.raise_remote)
        self.calls.append((op, req.model_dump() if req is not None and not isinstance(req, Empty) else {}))
        if op == "recent_events":
            from lumi.contracts.payloads.pld import PldEventList

            return PldEventList(events=list(self.events))
        if op in self.blocking:
            await self.release.wait()
        if op in self.refuse:
            return PldReply(ok=False, message=self.refuse[op])
        return PldReply(ok=True, message=self.answers.get(op, "done"))

    async def chamber_state(self):
        return self.state


def ops(client):
    return [op for op, _ in client.calls]


async def wait_task(handler) -> dict:
    for _ in range(2000):
        event = await handler.next_update()
        if event is not None and event.task_result is not None:
            # Every outcome is also the readout's last_task, for a client that polls.
            last = handler.readout().last_task
            assert last.task.id == event.finished_task.id and last.result == event.task_result
            return event.task_result
        await asyncio.sleep(0.01)
    pytest.fail("task never reported completion")


BOUNDS = dict(
    mask_travel_max=160.0, temperature_min=160.0, temperature_max=1000.0,
    temperature_pid_engage_threshold=220.0, warm_up_current=7.8, warm_up_step=0.1,
    warm_up_current_ramp_rate=0.015, warm_up_wait_interval=0.01, warm_up_max_waittime=1.0,
    motor_ready_timeout=0.5,
)
PLD_CONFIG = dict(
    center_mask_pos=100.0, center_rheed_pos=0.0, plumb_center=0.0,
    target_to_mask_distance=60.16, mask_to_sample_distance=0.0,
    rheed_limit=(-3.0, 3.0), mask_block_position=75.0,
)


async def make_handler(tmp_path, chamber, *, bounds=None) -> tuple[ExperimentHandler, GrowthDB]:
    db = GrowthDB(str(tmp_path / "growth.db"))
    await db.connect()
    await db.create_database()
    sources = {
        "chamber": chamber,
        "chamber_log": FakeChamberLog(LOG_VALUES),
        "chamber_config": FakeChamberConfig({"TG1name": "SRO"}, {"PIDsettings": {"LDmin": "220"}}),
        "rheed_camera": FakeRheedCamera(),
        "storage": FakeStorage(),
    }
    h = ExperimentHandler(
        sources=sources, growth_db=db, pld_config=PLDChamberConfiguration(**PLD_CONFIG),
        bounds=ExperimentBounds(**(bounds or BOUNDS)), target_mapper={"A": "TG1name"},
    )
    h.build_manager()
    return h, db


@pytest_asyncio.fixture
async def fake(tmp_path):
    client = FakePldClient(hot_state())
    handler, db = await make_handler(tmp_path, PldChamber(client))
    yield handler, client
    await db.close()


# --- which ops ----------------------------------------------------------------------


async def test_to_temperature_engages_pid_then_ramps_from_where_it_is(fake):
    handler, client = fake
    await handler.to_temperature(ToTemperature(temperature=650, ramp_rate=10))
    assert (await wait_task(handler))["ok"] is True
    assert client.calls == [
        ("set_temperature_control", {"on": True}),
        ("set_temperature", {"celsius": 650.0, "ramp_c_per_min": 10.0, "wait": True, "tolerance": 0.0}),
    ]


async def test_the_heater_limit_is_the_services_and_a_setpoint_is_never_lowered_to_it(fake):
    # 1100 °C used to become experiment.bounds.temperature_max (1000) and report success.
    handler, client = fake
    client.state.limits.heater_max_celsius = 1150.0
    await handler.to_temperature(ToTemperature(temperature=1100, ramp_rate=10))
    assert (await wait_task(handler))["ok"] is True
    assert client.calls[-1][1]["celsius"] == 1100.0

    client.calls.clear()
    for too_hot in (1150, 1200, float("inf"), float("nan")):
        with pytest.raises(ValueError, match="refused|must be a number"):
            await handler.to_temperature(ToTemperature(temperature=too_hot, ramp_rate=10))
    # Read each time: a person can change it while the node runs.
    client.state.limits.heater_max_celsius = 900.0
    with pytest.raises(ValueError, match="below 900 °C"):
        await handler.to_temperature(ToTemperature(temperature=950, ramp_rate=10))
    assert client.calls == [] and handler.readout().current_task is None


async def test_an_anneal_with_one_step_too_hot_is_refused_before_any_heating(fake):
    handler, client = fake
    client.state.limits.heater_max_celsius = 1150.0
    with pytest.raises(ValueError, match="1200 °C is refused"):
        await handler.anneal(Anneal(steps=[AnnealStep(temperature=600), AnnealStep(temperature=1200)]))
    with pytest.raises(ValueError, match="1200 °C is refused"):  # a recipe calls the manager itself
        await handler.manager.anneal([(600, None, 0), (1200, None, 0)])
    assert client.calls == [] and handler.readout().current_task is None


async def test_without_a_limit_from_the_service_the_configured_one_refuses(fake):
    handler, client = fake
    assert client.state.limits.heater_max_celsius == 0
    with pytest.raises(ValueError, match="over the 1000 °C limit"):
        await handler.to_temperature(ToTemperature(temperature=1100, ramp_rate=10))
    assert client.calls == []


async def test_cool_down_is_one_setpoint(fake):
    handler, client = fake
    await handler.manager.cool_down(ramp_rate=10)
    assert client.calls == [("set_temperature", {
        "celsius": 160.0, "ramp_c_per_min": 10.0, "wait": True, "tolerance": 0.0})]


async def test_heater_on_and_off(fake):
    handler, client = fake
    # From cold pld-service refuses PID ("no pyrometer reading"), so heater_on leaves it
    # to to_temperature's ramp_to, after the warm-up (HZO twin dry run, 2026-11-20).
    client.refuse["set_temperature_control"] = "PID refused: no pyrometer reading"
    await handler.manager.initiate_heating_laser(timeout=1)
    assert client.calls == [(op, {"on": True}) for op in (
        "set_heater_key", "set_heater_start", "set_heater_threshold")]
    client.refuse.clear()
    client.calls.clear()
    client.state.heater.temperature = 150.0
    await handler.manager.turn_off_heating_laser()
    assert client.calls == [(op, {"on": False}) for op in (
        "set_temperature_control", "set_heater_threshold", "set_heater_start", "set_heater_key")]


async def test_the_heating_laser_stays_off_while_the_sample_is_low(fake):
    handler, client = fake
    client.state.motion.sample_too_low = True
    with pytest.raises(RuntimeError, match="too low.*raise it to deposition height"):
        await handler.initiate_heating_laser(Empty())
    assert client.calls == []  # not even the key
    # Switching it off is never held up by the sensor.
    client.state.heater.temperature = 150.0
    await handler.manager.turn_off_heating_laser()
    assert ("set_heater_key", {"on": False}) in client.calls
    # Raised by hand: it goes ahead.
    client.calls.clear()
    client.state.motion.sample_too_low = False
    await handler.initiate_heating_laser(Empty())
    assert client.calls[0] == ("set_heater_key", {"on": True})


async def test_a_failed_warm_up_sets_the_current_back_and_says_so(fake):
    # Left alone, a warm-up that fails part-way holds the heater open-loop at its last
    # step. It goes back to where it started and the task fails, saying so.
    handler, client = fake
    client.state.heater.temperature = 25.0
    client.state.heater.current_set = 6.0
    steps = 0

    async def refuse_third(op, req=None, *, actor=None, _call=client.call):
        nonlocal steps
        if op == "set_heating_current" and req.amps > 6.05:
            steps += 1
            if steps == 3:
                return PldReply(ok=False, message="LD current refused")
        return await _call(op, req, actor=actor)

    client.call = refuse_third
    await handler.to_temperature(ToTemperature(temperature=400, ramp_rate=10))
    result = await wait_task(handler)
    assert result["ok"] is False
    assert "manual warm-up failed" in result["error"] and "set back to 6.00 A" in result["error"]
    currents = [c["amps"] for op, c in client.calls if op == "set_heating_current"]
    assert currents[-1] == 6.0 and "set_temperature" not in ops(client)


async def test_a_warm_up_already_at_its_current_still_waits_for_the_threshold(fake):
    # Threshold on can leave the LD at the warm-up current already (7.81 A on the twin,
    # 2026-11-20). No steps then, but PID must not engage below the threshold.
    handler, client = fake
    client.state.heater.temperature = 177.0
    client.state.heater.current_set = 7.81
    await handler.to_temperature(ToTemperature(temperature=400, ramp_rate=10))
    result = await wait_task(handler)
    assert result["ok"] is False and "stalled at 177" in result["error"], result
    assert "set_temperature_control" not in [op for op, c in client.calls if c.get("on")]
    assert [c["amps"] for op, c in client.calls if op == "set_heating_current"] == [7.81]  # set back only

    # The same start, but the substrate passes the threshold while the warm-up waits.
    client.calls.clear()
    client.state.heater.temperature = 177.0
    client.state.heater.current_set = 7.81
    asyncio.get_running_loop().call_later(0.3, setattr, client.state.heater, "temperature", 230.0)
    await handler.to_temperature(ToTemperature(temperature=400, ramp_rate=10))
    result = await wait_task(handler)
    assert result["ok"] is True, result
    assert "set_heating_current" not in ops(client)
    assert ops(client)[-2:] == ["set_temperature_control", "set_temperature"]


async def test_chamber_ops_are_credited_to_whoever_asked(fake):
    # HZO twin dry run: the driver's chamber.pld calls showed actor null in
    # recent_activity; only direct chamber.pld calls were credited.
    from lumi.base.mq.context import current_actor
    handler, client = fake
    token = current_actor.set("mcp:hliang16")
    try:
        await handler.move_mask_to_position(MoveMask(position=90))
    finally:
        current_actor.reset(token)
    assert client.actors and set(client.actors) == {"mcp:hliang16"}


async def test_set_target_turns_on_auto_spin_and_twist(fake):
    handler, client = fake
    await handler.set_target(SetTarget(target_id="B"))
    assert client.calls == [
        ("select_target", {"target": "B", "wait": True}),
        ("set_target_auto_motion", {"spin": True, "twist": True}),
    ]


async def test_mask_speed_is_sent_for_that_move_only(fake):
    handler, client = fake
    await handler.move_mask_to_position(MoveMask(position=50.0, speed_mm_s=0.5, accel_mm_s_per_ms=0.18))
    await handler.move_mask_to_position(MoveMask(position=60.0))
    moves = [kw for op, kw in client.calls if op == "set_mask_position"]
    assert moves == [
        {"position": 50.0, "wait": True, "speed_mm_s": 0.5, "accel_mm_s_per_ms": 0.18},
        {"position": 60.0, "wait": True, "speed_mm_s": 0.0, "accel_mm_s_per_ms": 0.0},
    ]


async def test_legacy_mi_refuses_a_mask_speed(fake):
    handler, _ = fake
    handler.manager.chamber = MiChamber(FakeMi(), FakeChamberLog(LOG_VALUES))
    with pytest.raises(RuntimeError, match="pld driver"):
        await handler.move_mask_to_position(MoveMask(position=50.0, speed_mm_s=0.5))


async def test_clear_is_sent_by_name(fake):
    # pcmd.Targets.Clear str()s as "Targets.Clear"; the service wants "Clear".
    handler, client = fake
    client.state.excimer = PldExcimer(opmode="ON", control=True)
    await handler.begin_laser_test(Empty())
    assert client.calls[:2] == [
        ("set_sample_shutter", {"in_front": True}),
        ("select_target", {"target": "Clear", "wait": True}),
    ]


# --- the daily laser test -------------------------------------------------------------


async def test_laser_power_needs_a_laser_test_today(fake):
    handler, client = fake
    with pytest.raises(RuntimeError, match="no laser test today"):
        await handler.begin_set_laser_power(BeginSetLaserPower(laser_power=100.0))
    assert client.calls == []


async def fire_test_train(handler, client, energies, *, setpoint=215.5, pulses=100) -> dict:
    """fire_laser_test with the excimer reporting `energies` in turn while the train
    fires, and `pulses` fired by the end."""
    client.state.excimer = PldExcimer(opmode="ON", control=True, mode="HV PGR", hv=21.0, energy_set=setpoint)
    client.blocking.add("fire_laser")
    client.release.clear()
    await handler.fire_laser_test(Empty())
    client.state.laser = PldLaser(status="firing", pulses_requested=100, pulses_fired=1)
    for energy in energies:
        client.state.excimer.energy = energy
        await asyncio.sleep(0.015)  # read once or twice, at LASER_TEST_POLL_S = 0.01
    client.state.laser = PldLaser(status="done", pulses_requested=100, pulses_fired=pulses)
    client.release.set()
    return await wait_task(handler)


@pytest.fixture(autouse=True)
def fast_laser_test(monkeypatch):
    import lumi.experiment.manager as manager

    monkeypatch.setattr(manager, "LASER_TEST_POLL_S", 0.01)


async def test_laser_test_then_energy_mode_at_the_meter_energy_over_the_ratio(fake):
    handler, client = fake
    client.state.excimer = PldExcimer(opmode="ON", control=True, energy=200.0)
    await handler.begin_laser_test(Empty())
    assert client.calls[2:] == [("set_laser_mode", {"mode": "hv"}), ("set_laser_hv", {"kv": 21.0})]
    assert handler._pending.kind == "laser_test"

    client.calls.clear()
    result = await fire_test_train(handler, client, [199.0, 201.0, 200.0])
    assert result["ok"] and result["source_mj"] == pytest.approx(200.0)
    assert (result["pulses_fired"], "source_note" in result) == (100, False)
    assert client.calls == [("fire_laser", {"pulses": 100, "rate_hz": 1.0, "wait": True})]
    client.state.laser = PldLaser()

    test = await handler.confirm_laser_test(ConfirmLaserTest(meter_mj=150.0))
    assert (test.source_mj, test.meter_mj, test.ratio, test.fired_by, test.today) == (200.0, 150.0, 0.75, "lumi", True)
    assert handler._pending is None

    client.calls.clear()
    reply = await handler.begin_set_laser_power(BeginSetLaserPower(laser_power=120.0))
    assert client.calls == [("set_laser_mode", {"mode": "energy"}), ("set_laser_energy", {"mj": 160.0})]
    assert handler._pending is None  # no one reads the meter
    assert reply.message.startswith("set: 120.0 mJ at the meter: excimer energy mode at 160.0 mJ")
    client.calls.clear()
    reply = await handler.begin_set_laser_power(BeginSetLaserPower(laser_power=120.0))
    assert client.calls == []  # already set from today's test
    assert reply.message.startswith("skipped: 120.0 mJ at the meter is already set") and not reply.pending

    # The deposition log keeps what the beam was set from, and the pyrometer's emissivity.
    client.state.heater.emissivity = 0.262
    exp_id = await handler.manager.finish_experiment_record(
        substrate_id=1, project_id=1, experiment_uuid="u", temperature=650.0, pressure=0.1,
        laser_power=120.0, laser_repetition_rate=5.0, target_material="SRO", num_pulse=100)
    row = await handler.manager.growth_db.list_rows("experiment")
    info = handler._experiment_info(row[0])
    assert info.experiment_id == exp_id
    assert (info.laser_source_energy, info.laser_meter_ratio, info.pyrometer_emissivity) == (160.0, 0.75, 0.262)


async def test_laser_test_fired_by_hand_takes_the_lasers_reading(fake):
    handler, client = fake
    client.state.excimer = PldExcimer(opmode="ON", control=True)
    await handler.begin_laser_test(Empty())
    with pytest.raises(ValueError, match="pass source_mj"):  # the laser reported nothing
        await handler.confirm_laser_test(ConfirmLaserTest(meter_mj=150.0))
    test = await handler.confirm_laser_test(ConfirmLaserTest(meter_mj=150.0, source_mj=300.0))
    assert (test.ratio, test.fired_by, test.pulses) == (0.5, "person", None)
    listed = (await handler.list_laser_tests(ListLaserTests())).tests
    assert [(t.test_id, t.today) for t in listed] == [(test.test_id, True)]


async def test_laser_test_refuses_the_setpoint_as_the_source_energy(fake):
    # REA's twin answers EGY? with the setpoint in HV mode too: not a measurement.
    handler, client = fake
    await handler.begin_laser_test(Empty())
    result = await fire_test_train(handler, client, [215.5, 215.5, 215.5, 215.5])
    assert result["ok"] and result["source_mj"] is None
    assert "its energy setpoint" in result["source_note"]
    with pytest.raises(ValueError, match="not a measurement: pass source_mj"):
        await handler.confirm_laser_test(ConfirmLaserTest(meter_mj=150.0))
    test = await handler.confirm_laser_test(ConfirmLaserTest(meter_mj=150.0, source_mj=200.0))
    assert (test.source_mj, test.ratio, test.fired_by) == (200.0, 0.75, "lumi")


async def test_laser_test_refuses_too_few_or_flat_readings(fake):
    handler, client = fake
    await handler.begin_laser_test(Empty())
    result = await fire_test_train(handler, client, [190.0])
    assert result["source_mj"] is None and "fewer than 3" in result["source_note"]
    result = await fire_test_train(handler, client, [190.0, 190.0, 190.0], setpoint=None)
    assert result["source_mj"] is None and "stayed at 190.00 mJ" in result["source_note"]
    assert "setpoint" not in result["source_note"]


async def test_laser_test_refuses_a_train_cut_short(fake):
    handler, client = fake
    await handler.begin_laser_test(Empty())
    result = await fire_test_train(handler, client, [199.0, 201.0, 200.0], pulses=60)
    assert not result["ok"] and "fired 60 of 100" in result["error"]
    with pytest.raises(RuntimeError, match="only 60 of 100"):
        await handler.confirm_laser_test(ConfirmLaserTest(meter_mj=150.0, source_mj=200.0))
    result = await fire_test_train(handler, client, [199.0, 201.0, 200.0])
    assert result["ok"]
    await handler.confirm_laser_test(ConfirmLaserTest(meter_mj=150.0))


async def test_laser_test_refuses_an_excimer_moved_off_the_test_hv(fake):
    handler, client = fake
    await handler.begin_laser_test(Empty())
    client.state.excimer = PldExcimer(opmode="ON", control=True, mode="EGY PGR", hv=21.0)
    await handler.fire_laser_test(Empty())
    result = await wait_task(handler)
    assert not result["ok"] and "not at 21 kV in HV mode (mode EGY PGR" in result["error"]
    assert "fire_laser" not in ops(client)


async def test_laser_test_confirm_waits_for_the_train(fake):
    handler, client = fake
    await handler.begin_laser_test(Empty())
    client.state.excimer = PldExcimer(opmode="ON", control=True, mode="HV PGR", hv=21.0)
    client.blocking.add("fire_laser")
    await handler.fire_laser_test(Empty())
    with pytest.raises(RuntimeError, match="still firing"):
        await handler.confirm_laser_test(ConfirmLaserTest(meter_mj=150.0, source_mj=200.0))
    with pytest.raises(RuntimeError, match="fire_laser_test .* is still running"):
        await handler.fire_laser_test(Empty())
    await handler.cancel_task(CancelTask())  # before its runner took a step
    assert (handler._current_task, handler._motion) == (None, None)


async def test_laser_test_refuses_a_meter_above_the_source(fake):
    handler, client = fake
    await handler.begin_laser_test(Empty())
    with pytest.raises(ValueError, match="1.50 times the source"):
        await handler.confirm_laser_test(ConfirmLaserTest(meter_mj=300.0, source_mj=200.0))
    assert handler._pending.kind == "laser_test"  # still open, to confirm again


async def test_a_second_task_is_refused_until_the_first_is_cancelled(fake):
    handler, client = fake
    client.blocking.add("set_temperature")
    first = await handler.cool_down(CoolDown(ramp_rate=10.0))
    with pytest.raises(RuntimeError, match=r"cool_down \(task \w+\) is still running.*cancel_task"):
        await handler.cool_down(CoolDown(ramp_rate=5.0))
    assert handler._current_task.id == first.task_id
    # Cancelled before its runner took a step: still cleared, and still reported.
    await handler.cancel_task(CancelTask(reason="wrong rate"))
    assert handler._current_task is None
    # The outcome is already in the readout, before the update reaches the channel.
    stopped = {"ok": False, "aborted": True, "error": "stopped by request: wrong rate"}
    assert handler.readout().last_task.task.id == first.task_id
    assert handler.readout().last_task.result == stopped
    result = await wait_task(handler)
    assert result == stopped
    client.blocking.clear()
    client.release.set()
    second = await handler.cool_down(CoolDown(ramp_rate=5.0))
    assert handler._current_task.id == second.task_id
    # A new task starting leaves the last one's outcome until it finishes itself.
    assert handler.readout().last_task.task.id == first.task_id


@pytest.mark.parametrize("opmode, waiting", [("OFF", False), ("STANDBY", False), ("OFF,WAIT", True)])
async def test_the_laser_test_is_refused_unless_the_excimer_is_on(fake, opmode, waiting):
    # DRY-FULL-03: with the excimer off the trigger train "fired" 100 pulses and the
    # test stayed open with no readings. Refused instead, before anything moves.
    handler, client = fake
    client.state.excimer = PldExcimer(opmode=opmode, waiting=waiting, control=True)
    with pytest.raises(RuntimeError, match="begin_laser_test refused: the excimer is .*not ON"):
        await handler.begin_laser_test(Empty())
    assert client.calls == [] and handler._pending is None

    client.state.excimer = PldExcimer(opmode="ON", control=True)
    await handler.begin_laser_test(Empty())
    client.state.excimer = PldExcimer(opmode=opmode, waiting=waiting, control=True, mode="HV PGR", hv=21.0)
    client.calls.clear()
    with pytest.raises(RuntimeError, match="fire_laser_test refused: the excimer is .*laser_on"):
        await handler.fire_laser_test(Empty())
    assert client.calls == [] and handler._current_task is None


async def test_fire_laser_test_needs_the_test_open(fake):
    handler, client = fake
    with pytest.raises(Exception, match="laser_test"):
        await handler.fire_laser_test(Empty())
    assert client.calls == []


# --- pre-ablation per target -------------------------------------------------------------


async def test_preablation_uses_the_amount_set_for_the_target(fake):
    handler, client = fake  # slot A holds SRO
    with pytest.raises(ValueError, match="ask the person"):
        await handler.perform_preablation(PerformPreablation(target_id="A"))
    assert client.calls == []

    await handler.set_target_preablation(SetTargetPreablation(target_material="SRO", num_pulse=500, frequency=5.0))
    await handler.perform_preablation(PerformPreablation(target_id="A"))
    assert (await wait_task(handler))["ok"]
    assert ("fire_laser", {"pulses": 500, "rate_hz": 5.0, "wait": True}) in client.calls

    client.calls.clear()  # the person asked for a different amount this time
    await handler.perform_preablation(PerformPreablation(target_id="A", num_pulse=50))
    assert (await wait_task(handler))["ok"]
    assert ("fire_laser", {"pulses": 50, "rate_hz": 5.0, "wait": True}) in client.calls

    client.calls.clear()
    await handler.set_target_preablation(SetTargetPreablation(target_material="SRO", num_pulse=0))
    with pytest.raises(ValueError, match="no pre-ablation"):
        await handler.perform_preablation(PerformPreablation(target_id="A"))
    assert client.calls == []
    listed = (await handler.list_target_preablation(Empty())).targets
    assert [(t.target_material, t.num_pulse) for t in listed] == [("SRO", 0)]


async def test_a_growth_record_says_its_target_was_preablated(fake):
    # HZO twin dry run: do_preablation was false on every record although each layer was
    # pre-ablated first. The next record of that material says so, once.
    handler, client = fake  # slot A holds SRO
    db = handler.growth_db
    project = await db.add_project("p", "")
    substrate = await db.add_substrate(materials="STO", orientation="(001)", width=5, height=5,
                                       thickness=0.5, pixel_spacing=None, positions=None)

    async def record(material):
        rid = (await handler.finish_experiment_record(FinishExperimentRecord(
            substrate_id=substrate, project_id=project, experiment_uuid=material + str(len(client.calls)),
            temperature=400, pressure=0.1, laser_power=120, laser_repetition_rate=5,
            target_material=material, num_pulse=300))).experiment_id
        info = await handler.get_experiment(ExperimentId(experiment_id=rid))
        return info.do_preablation, info.preablation_pulse, info.preablation_frequency

    await handler.perform_preablation(PerformPreablation(target_id="A", num_pulse=50, frequency=10.0))
    assert (await wait_task(handler))["ok"]
    assert await record("LSMO") == (False, None, None)  # another material
    assert await record("SRO") == (True, 50, 10)
    assert await record("SRO") == (False, None, None)  # once per pre-ablation

    await handler.perform_preablation(PerformPreablation(target_id="A", num_pulse=50, is_dryrun=True))
    assert (await wait_task(handler))["ok"]
    assert await record("SRO") == (False, None, None)  # a dry run fired nothing


async def test_rotation_is_absolute_and_wraps(fake):
    handler, client = fake
    await handler.rotate_sample_by(SampleAngle(angle=20.0))
    await handler.rotate_sample_to(SampleAngle(angle=-90.0))
    assert [(op, kw["position"], kw["wait"]) for op, kw in client.calls] == [
        ("set_sample_position", pytest.approx(10.0), True),
        ("set_sample_position", 270.0, True),
    ]


async def test_deposition_opens_the_shutter_and_fires_waiting(fake):
    handler, client = fake
    await handler.perform_deposition(PerformDeposition(
        num_pulse=300, laser_repetition_rate=5.0, target_id="A", is_dryrun=False))
    assert (await wait_task(handler))["ok"] is True
    assert client.calls[-2:] == [
        ("set_sample_shutter", {"in_front": False}),
        ("fire_laser", {"pulses": 300, "rate_hz": 5.0, "wait": True}),
    ]


async def test_a_stopped_deposition_fails_as_an_abort_and_is_not_refired(fake):
    handler, client = fake
    client.refuse["fire_laser"] = "stopped by request: fired 412 of 1000 pulses"
    await handler.perform_deposition(PerformDeposition(
        num_pulse=1000, laser_repetition_rate=10.0, target_id="A", is_dryrun=False))
    result = await wait_task(handler)
    assert result["ok"] is False
    assert result["error"].startswith("PldStopped:") and "fired 412 of 1000" in result["error"]
    assert result["aborted"] is True
    assert ops(client).count("fire_laser") == 1


async def until(predicate, timeout=5.0):
    for _ in range(int(timeout / 0.01)):
        if predicate():
            return
        await asyncio.sleep(0.01)
    pytest.fail("condition never held")


async def test_stop_deposition_stops_the_laser_then_ends_the_task(fake):
    handler, client = fake
    client.blocking.add("fire_laser")
    ack = await handler.perform_deposition(PerformDeposition(
        num_pulse=1000, laser_repetition_rate=10.0, target_id="A", is_dryrun=False))
    await until(lambda: "fire_laser" in ops(client))
    reply = await handler.stop_deposition(StopDeposition(reason="plume looked wrong"))
    assert (reply.task_id, reply.task_kind, reply.laser) == (ack.task_id, "perform_deposition", "done")
    assert ops(client)[-2:] == ["fire_laser", "stop_fire"]
    assert handler.readout().current_task is None
    result = await wait_task(handler)
    assert result == {"ok": False, "aborted": True, "error": "stopped by request: plume looked wrong"}
    # The motion claim went with the task: the chamber can be moved again.
    await handler.set_target(SetTarget(target_id="B"))
    assert ops(client).count("fire_laser") == 1


async def test_stop_deposition_ends_a_fire_its_stopfire_beat_by_its_own_reason(fake):
    # The StopFire cuts the waited fire short, which ends the task before the cancel.
    handler, client = fake
    client.blocking.add("fire_laser")
    client.refuse["fire_laser"] = "stopped by request: fired 412 of 1000 pulses"
    await handler.perform_deposition(PerformDeposition(
        num_pulse=1000, laser_repetition_rate=10.0, target_id="A", is_dryrun=False))
    await until(lambda: "fire_laser" in ops(client))
    client.release.set()
    await handler.stop_deposition(StopDeposition(reason="plume"))
    assert await wait_task(handler) == {"ok": False, "aborted": True, "error": "stopped by request: plume"}


async def test_stop_deposition_while_the_carousel_turns_never_fires(fake):
    # Nothing firing yet: the task is cancelled before the fire it had yet to issue, and
    # StopFire is sent again behind it.
    handler, client = fake
    client.blocking.add("select_target")
    client.answers["stop_fire"] = "the laser is not firing: nothing sent"
    await handler.perform_deposition(PerformDeposition(
        num_pulse=1000, laser_repetition_rate=10.0, target_id="A", is_dryrun=False))
    await until(lambda: "select_target" in ops(client))
    reply = await handler.stop_deposition(StopDeposition())
    assert reply.task_kind == "perform_deposition"
    client.release.set()
    await asyncio.sleep(0.05)
    assert "fire_laser" not in ops(client) and ops(client)[-2:] == ["stop_fire", "stop_fire"]
    assert (await wait_task(handler))["error"] == "stopped by request: stop_deposition"


async def test_stop_deposition_with_nothing_running_still_stops_the_laser(fake):
    # A fire_laser of someone's own has no task behind it; another task is not touched.
    handler, client = fake
    reply = await handler.stop_deposition(StopDeposition())
    assert (reply.task_id, ops(client)) == (None, ["stop_fire"])
    client.blocking.add("set_temperature")
    await handler.to_temperature(ToTemperature(temperature=400, ramp_rate=10))
    await until(lambda: "set_temperature" in ops(client))
    assert (await handler.stop_deposition(StopDeposition())).task_id is None
    assert handler.readout().current_task.kind == "to_temperature"
    client.release.set()
    assert (await wait_task(handler))["ok"] is True


async def test_stop_deposition_is_refused_under_legacy_mi(fake):
    handler, client = fake
    handler.manager.chamber = MiChamber(FakeMi(), handler.sources["chamber_log"])
    with pytest.raises(RuntimeError, match="press STOP on PASCAL"):
        await handler.stop_deposition(StopDeposition())


async def ramping(handler, client, temperature=400):
    """A to_temperature waiting in set_temperature, with PID on at 300 C."""
    client.state.heater.pid_on = True
    client.blocking.add("set_temperature")
    ack = await handler.to_temperature(ToTemperature(temperature=temperature, ramp_rate=2))
    await until(lambda: "set_temperature" in ops(client))
    return ack


async def test_cancel_task_switches_the_pid_off_at_the_present_current(fake):
    handler, client = fake
    ack = await ramping(handler, client)
    reply = await handler.cancel_task(CancelTask(reason="too slow"))
    assert (reply.task_id, reply.task_kind, reply.chamber) == (ack.task_id, "to_temperature", "PID off: LD held at 6.0 A")
    # No new setpoint: only the switch, so there is no warm-up and no ramp to start.
    assert client.calls[-1] == ("set_temperature_control", {"on": False})
    assert ops(client).count("set_temperature") == 1
    assert handler.readout().current_task is None
    assert await wait_task(handler) == {"ok": False, "aborted": True, "error": "stopped by request: too slow"}


async def test_cancel_task_leaves_a_heater_on_manual_current_alone(fake):
    handler, client = fake
    await ramping(handler, client)
    client.state.heater.pid_on = False
    reply = await handler.cancel_task(CancelTask())
    assert reply.chamber == "heater on manual current (6.0 A): left as it is"
    assert ops(client)[-1] == "set_temperature"
    assert (await wait_task(handler))["error"] == "stopped by request: cancel_task"


async def test_cancel_task_stops_a_deposition_as_stop_deposition_does(fake):
    handler, client = fake
    client.blocking.add("fire_laser")
    await handler.perform_deposition(PerformDeposition(
        num_pulse=1000, laser_repetition_rate=10.0, target_id="A", is_dryrun=False))
    await until(lambda: "fire_laser" in ops(client))
    reply = await handler.cancel_task(CancelTask(reason="wrong target"))
    assert (reply.task_kind, reply.chamber) == ("perform_deposition", "laser: done")
    assert ops(client)[-1] == "stop_fire"
    assert (await wait_task(handler))["error"] == "stopped by request: wrong target"


async def test_cancel_task_leaves_another_task_and_an_idle_chamber_alone(fake):
    handler, client = fake
    assert (await handler.cancel_task(CancelTask())).chamber == "no task running: nothing done"
    ack = await ramping(handler, client)
    reply = await handler.cancel_task(CancelTask(task_id="0123"))
    assert reply.task_id is None and reply.chamber == f"to_temperature {ack.task_id} is running, not 0123: nothing done"
    assert handler.readout().current_task.id == ack.task_id
    await handler.cancel_task(CancelTask(task_id=ack.task_id))
    assert handler.readout().current_task is None


async def test_cancel_task_is_refused_under_legacy_mi(fake):
    handler, client = fake
    handler.manager.chamber = MiChamber(FakeMi(), handler.sources["chamber_log"])
    with pytest.raises(RuntimeError, match="cannot interrupt a PASCAL command"):
        await handler.cancel_task(CancelTask())


async def test_set_laser_energy_borrows_the_settings_port_and_forgets_the_power(fake):
    handler, client = fake
    handler.manager._laser_power_set, handler.manager._laser_power_real = 2.0, 1.9
    client.state.excimer = PldExcimer(mode="EGY PGR", hv=21.0, energy_set=250.0)
    reply = await handler.set_laser_energy(SetLaserEnergy(mj=250))
    assert reply.model_dump() == {"mode": "EGY PGR", "hv_kv": 21.0, "energy_mj": 250.0}
    assert client.calls == [
        ("take_laser_control", {}),
        ("set_laser_mode", {"mode": "energy"}),
        ("set_laser_energy", {"mj": 250.0}),
        ("release_laser", {}),  # the second PC had it: it gets it back
    ]
    # The beam changed: the next begin_set_laser_power measures instead of skipping.
    assert handler.manager._laser_power_set is None


async def test_set_laser_hv_keeps_a_port_already_held_and_hands_back_on_refusal(fake):
    handler, client = fake
    client.state.excimer = PldExcimer(control=True)
    await handler.set_laser_hv(SetLaserHv(kv=20))
    assert ops(client) == ["set_laser_mode", "set_laser_hv"]  # ours already: kept

    client.calls.clear()
    client.state.excimer = PldExcimer(control=False)
    client.refuse["set_laser_hv"] = "26 kV is outside 18.5..25.5 kV"
    with pytest.raises(PldRefused, match="outside"):
        await handler.set_laser_hv(SetLaserHv(kv=26))
    assert ops(client) == ["take_laser_control", "set_laser_mode", "set_laser_hv", "release_laser"]


async def test_the_excimer_is_left_alone_while_the_laser_fires(fake):
    handler, client = fake
    client.state.laser = PldLaser(status="firing")
    with pytest.raises(RuntimeError, match="the laser is firing"):
        await handler.set_laser_energy(SetLaserEnergy(mj=250))
    assert client.calls == []


async def test_the_excimer_is_left_alone_under_a_deposition(fake):
    handler, client = fake
    client.blocking.add("fire_laser")
    await handler.perform_deposition(PerformDeposition(
        num_pulse=100, laser_repetition_rate=10.0, target_id="A", is_dryrun=False))
    await until(lambda: "fire_laser" in ops(client))
    with pytest.raises(RuntimeError, match="perform_deposition"):
        await handler.set_laser_hv(SetLaserHv(kv=20))
    assert "set_laser_hv" not in ops(client)
    client.release.set()
    await wait_task(handler)


async def test_the_excimer_is_refused_under_legacy_mi(fake):
    handler, client = fake
    handler.manager.chamber = MiChamber(FakeMi(), handler.sources["chamber_log"])
    with pytest.raises(NotImplementedError, match="laser's own PC"):
        await handler.set_laser_energy(SetLaserEnergy(mj=250))


async def test_pressure_goes_to_the_service_even_when_set_by_hand_under_mi(fake):
    handler, client = fake
    assert handler.pressure_by_hand  # the setting is for legacy MI mode only
    client.state.gas = PldGas(pressure_control=True, pressure_setpoint=0.01, pressure_gauge="CDG10",
                              pressure_mode="high (PID)")
    client.answers["set_pressure"] = "pressure setpoint 1.000e-2 Torr on CDG10, high regime (control on)"
    result = await handler.set_pressure_setpoint(SetPressureSetpoint(pressure=0.01))
    assert handler.readout().pending_confirmation is None
    assert client.calls == [("set_pressure", {"torr": 0.01, "gauge": "", "wait": False, "tolerance": 0.0})]
    assert (result.state, result.setpoint, result.gauge) == ("regulating", 0.01, "CDG10")
    assert result.message.endswith("(control on)")


async def test_pressure_control_first_then_the_setpoint(fake):
    # DRY-STO-11: a setpoint with control off returned ok and regulated nothing. Now
    # pld-service refuses it, and every reply says where control is.
    handler, client = fake
    client.state.gas = PldGas(pressure_mode="off")
    client.refuse["set_pressure"] = ("pressure setpoint refused: pressure control is off "
                                     "(SetPressureControl on first, then SetPressure)")
    with pytest.raises(PldRefused, match="SetPressureControl on first"):
        await handler.set_pressure_setpoint(SetPressureSetpoint(pressure=0.1))

    client.state.gas = PldGas(pressure_mode="armed", pressure_setpoint=float("nan"))
    armed = await handler.set_pressure_control(SetPressureControl(on=True))
    assert (armed.state, armed.setpoint) == ("armed", None)  # NaN from the service is none

    del client.refuse["set_pressure"]
    client.state.gas = PldGas(pressure_setpoint=0.1, pressure_gauge="CDG10",
                              pressure_mode="switching to high", pressure_switch_step="IG1 off")
    switching = await handler.set_pressure_setpoint(SetPressureSetpoint(pressure=0.1))
    assert (switching.state, switching.mode) == ("switching", "switching to high")

    client.state.gas = PldGas(pressure_mode="off")
    off = await handler.set_pressure_control(SetPressureControl(on=False))
    assert (off.state, off.setpoint) == ("off", None)
    assert ops(client) == ["set_pressure", "set_pressure_control", "set_pressure", "set_pressure_control"]


async def test_an_older_service_naming_the_regime_with_control_off_reads_off(fake):
    handler, client = fake
    client.state.gas = PldGas(pressure_setpoint=0.1, pressure_mode="high (PID)")  # control off
    result = await handler.set_pressure_setpoint(SetPressureSetpoint(pressure=0.1))
    assert result.state == "off"


async def test_the_setpoint_waits_until_control_regulates_there(fake, monkeypatch):
    import lumi.experiment.manager as manager_module
    monkeypatch.setattr(manager_module, "PRESSURE_POLL_S", 0.01)
    handler, client = fake
    client.state.gas = PldGas(pressure_setpoint=0.1, pressure_gauge="CDG10", pressure_mode="switching to high")
    client.state.pressures = PldPressures(cdg10=0.0015)

    async def chamber():
        await asyncio.sleep(0.05)  # the switch ends, control starts and the pressure rises
        client.state.gas = PldGas(pressure_control=True, pressure_setpoint=0.1,
                                  pressure_gauge="CDG10", pressure_mode="high (PID)")
        for torr in (0.04, 0.085, 0.097):
            await asyncio.sleep(0.03)
            client.state.pressures = PldPressures(cdg10=torr)

    rise = asyncio.create_task(chamber())
    result = await handler.set_pressure_setpoint(SetPressureSetpoint(pressure=0.1, wait=True))
    await rise
    assert (result.state, result.reading) == ("regulating", 0.097)


async def test_the_wait_ends_only_once_the_bypass_valve_is_steady(fake, monkeypatch):
    # REA 68b9faf: down a band (1e-1 -> 2e-2) the PID already runs on the new, lower
    # setpoint while the bypass valve turns, so the reading can be there before the valve.
    import lumi.experiment.manager as manager_module
    monkeypatch.setattr(manager_module, "PRESSURE_POLL_S", 0.01)
    handler, client = fake
    client.state.gas = PldGas(pressure_control=True, pressure_setpoint=0.02, pressure_gauge="CDG10",
                              pressure_mode="high (PID)", bypass_band="middle",
                              bypass_band_state="turning to middle (PID on 2.00e-02 Torr)")
    client.state.pressures = PldPressures(cdg10=0.0201)
    seen = []

    async def chamber():
        for band_state in ("settling at middle", "steady at middle"):
            await asyncio.sleep(0.05)
            seen.append(band_state)
            client.state.gas = client.state.gas.model_copy(update={"bypass_band_state": band_state})

    turn = asyncio.create_task(chamber())
    result = await handler.set_pressure_setpoint(SetPressureSetpoint(pressure=0.02, wait=True))
    await turn
    assert seen[-1] == "steady at middle"
    assert (result.state, result.bypass_band, result.bypass_band_state) == (
        "regulating", "middle", "steady at middle")


async def test_a_wait_cut_short_by_pld_service_says_why(fake, monkeypatch):
    # DRY-FULL-04: a failed bypass turn switched control off; the error said only "stopped
    # (off)" while the reason was in recent_events.
    import time as _time

    from lumi.contracts.payloads.pld import PldEvent

    import lumi.experiment.manager as manager_module
    monkeypatch.setattr(manager_module, "PRESSURE_POLL_S", 0.01)
    handler, client = fake
    client.state.gas = PldGas(pressure_mode="off", pressure_setpoint=float("nan"))
    client.state.pressures = PldPressures(cdg10=0.0015)
    client.events = [
        PldEvent(time=_time.time() - 3600, kind="interlock", message="an old one"),
        PldEvent(time=_time.time() + 0.5, kind="interlock", message=(
            "bypass valve turn to the close position failed: Turn(Close) refused: no close end set (MK); "
            "pressure control off, setpoint cleared, MFC1 set to 0")),
    ]
    monkeypatch.setattr(manager_module, "PRESSURE_SETTLE_S", 0.0)
    with pytest.raises(RuntimeError, match=r"stopped \(off\).*pld-service: bypass valve turn .*no close end"):
        await handler.manager._wait_for_pressure(0.1, 0.1, 60, "")


async def test_the_wait_fails_soon_when_the_bypass_valve_cannot_turn(fake, monkeypatch):
    # DRY-FULL-04 prep: with [bypass] motion = 0 pld-service starts no turn and keeps the PID
    # on; the wait says so after PRESSURE_SETTLE_S instead of running out its timeout.
    import lumi.experiment.manager as manager_module
    monkeypatch.setattr(manager_module, "PRESSURE_POLL_S", 0.01)
    monkeypatch.setattr(manager_module, "PRESSURE_SETTLE_S", 0.05)
    handler, client = fake
    client.state.gas = PldGas(pressure_control=True, pressure_setpoint=0.02, pressure_gauge="CDG10",
                              pressure_mode="high (PID)", bypass_band_state=(
                                  "valve not turned to middle: bypass motor movement is disabled "
                                  "([bypass] motion = 0)"))
    client.state.pressures = PldPressures(cdg10=0.0105)
    with pytest.raises(RuntimeError, match="motion = 0.*control stays on"):
        await asyncio.wait_for(handler.set_pressure_setpoint(
            SetPressureSetpoint(pressure=0.02, wait=True, wait_timeout_s=60)), 5)


async def test_a_setpoint_needing_no_switch_waits_out_a_stale_armed_state(fake, monkeypatch):
    # DRY-FULL-02: armed with the valves already in the high regime, pld-service starts
    # control at once but publishes it at its next poll cycle; the wait read "armed" and
    # failed though control was regulating seconds later.
    import lumi.experiment.manager as manager_module
    monkeypatch.setattr(manager_module, "PRESSURE_POLL_S", 0.01)
    handler, client = fake
    client.state.gas = PldGas(pressure_mode="armed", pressure_setpoint=float("nan"))
    client.state.pressures = PldPressures(cdg10=0.1024)
    client.answers["set_pressure"] = ("pressure setpoint 1.000e-1 Torr on CDG10, high regime: "
                                      "pressure control on, high regime (now 1.024e-1)")

    async def next_cycle():
        await asyncio.sleep(0.05)
        client.state.gas = PldGas(pressure_control=True, pressure_setpoint=0.1,
                                  pressure_gauge="CDG10", pressure_mode="high (PID)")

    cycle = asyncio.create_task(next_cycle())
    result = await handler.set_pressure_setpoint(SetPressureSetpoint(pressure=0.1, wait=True))
    await cycle
    assert (result.state, result.reading) == ("regulating", 0.1024)


async def test_the_wait_fails_when_control_stops(fake, monkeypatch):
    import lumi.experiment.manager as manager_module
    monkeypatch.setattr(manager_module, "PRESSURE_POLL_S", 0.01)
    handler, client = fake
    client.state.gas = PldGas(pressure_control=True, pressure_setpoint=0.1,
                              pressure_gauge="CDG10", pressure_mode="high (PID)")
    client.state.pressures = PldPressures(cdg10=0.002)

    async def interlock():
        await asyncio.sleep(0.05)
        client.state.gas = PldGas(pressure_mode="off")  # an interlock: off, setpoint cleared

    trip = asyncio.create_task(interlock())
    with pytest.raises(RuntimeError, match=r"pressure control stopped \(off\)"):
        await handler.set_pressure_setpoint(SetPressureSetpoint(pressure=0.1, wait=True))
    await trip

    client.state.gas = PldGas(pressure_control=True, pressure_setpoint=0.1,
                              pressure_gauge="CDG10", pressure_mode="high (PID)")
    with pytest.raises(RuntimeError, match="not within 10% of 0.1 Torr after 0.05 s"):
        await handler.set_pressure_setpoint(SetPressureSetpoint(pressure=0.1, wait=True,
                                                                wait_timeout_s=0.05))


async def test_mfc_gate_and_logging(fake):
    handler, client = fake
    await handler.set_mfc_control(SetMfcControl(enabled=True))
    await handler.set_mfc_control(SetMfcControl(enabled=False))
    status = await handler.start_mi_logging(StartMiLogging(interval_s=2, file_name="run.csv"))
    assert status.file_name == "run.csv"
    assert client.calls == [
        ("set_mfc_flow", {"mfc": 1, "sccm": 0.0}),
        ("start_logging", {"file_name": "run.csv", "interval_s": 2.0}),
    ]
    with pytest.raises(PldRefused, match="MFC2"):
        await handler.manager.set_mfc_flow("2", 1.0)


async def test_a_refusal_raises_with_the_services_reason(fake):
    handler, client = fake
    client.refuse["select_target"] = "motor holding lock is released"
    with pytest.raises(PldRefused, match="holding lock"):
        await handler.set_target(SetTarget(target_id="A"))


async def test_a_legacy_chamber_node_says_which_flag_to_pass(fake):
    handler, client = fake
    client.raise_remote = "this chamber node runs --use-legacy-mi-mode, so the pld-service driver is off"
    with pytest.raises(RuntimeError, match="experiment node defaults to the pld driver"):
        await handler.set_target(SetTarget(target_id="A"))


@pytest.mark.parametrize("state,status", [
    (PldChamberState(connected=True, backend="TWIN"), "on"),
    (PldChamberState(connected=False), "off"),
    (PldChamberState(connected=True, read_only=True), "off"),
    (PldChamberState(connected=True, controller="pld-gui"), "busy"),
    (PldChamberState(connected=True, controller="lumi-pascal"), "on"),
])
async def test_check(tmp_path, state, status):
    handler, db = await make_handler(tmp_path, PldChamber(FakePldClient(state)))
    try:
        result = await handler.check_mi_mode(CheckMiMode(timeout_s=1))
        assert result.status == status, result.message
    finally:
        await db.close()


# --- readings off the live state ----------------------------------------------------


async def test_readings_come_from_the_service_not_the_log(fake):
    handler, client = fake
    m = handler.manager
    assert await m.get_current_temperature() == 300.0
    assert await m.get_current_pressure() == (pytest.approx(1e-6), "Vac Pres Main")
    assert await m.get_current_mask_position() == 100.0
    assert await m.is_heating_laser_on() is True
    assert await m.is_motor_free() is False
    assert (await m.get_current_target())[0] == 0  # A, zero-based like the log
    valves = await m.get_valve_status()
    assert valves["MV10 (Main)"] and valves["MV3 (L/L)"] and not valves["FV1 (Main)"]
    pumps = await m.get_pump_status()
    assert pumps["TMP1 (Main)"] and pumps["DP1 (Main)"] and not pumps["TMP3 (L/L)"]
    # The high regime: IG1 off, so the capacitance gauge.
    client.state.pressures = PldPressures(ig1=None, ig1_on=False, cdg10=0.01)
    assert await m.get_current_pressure() == (pytest.approx(0.01), "Prc Pres Main")


def test_no_reading_is_zero_not_nan():
    row = readings_from_state(PldChamberState())
    assert row["HT Temp moni"] == 0.0 and not math.isnan(row["Vac Pres Main"])
    assert row["Motor free"] is False and row["TG No."] == -1  # no slot, not A


@pytest.mark.parametrize("target, number, slot", [("A", 0, "A"), ("C", 2, "C"), ("Clear", 6, "Clear"), ("", -1, None)])
async def test_the_current_target_counts_from_zero_like_the_log(fake, target, number, slot):
    # The twin dry run: TG No. was one-based under pld-service, so A read as B.
    handler, client = fake
    handler.manager.target_mapper = {"A": "TG1name", "C": "TG3name", "Clear": "TG7name"}
    client.target_names = {"A": "SRO", "C": "LSMO"}
    client.state.motion.target = target
    got_number, got_slot, _ = await handler.manager.get_current_target()
    assert (got_number, got_slot) == (number, slot)


# --- end to end over gRPC, against the simulator ------------------------------------


class HandlerBus:
    """ChamberPldClient's shape over the chamber node's PldHandler, without a broker."""

    def __init__(self, pld_handler) -> None:
        self.pld = pld_handler

    async def call(self, op, req=None, *, actor=None):
        return await getattr(self.pld, op)(req if req is not None else Empty())

    async def chamber_state(self):
        return await self.pld.chamber_state(Empty())

    async def get_settings(self):
        return await self.pld.get_settings(Empty())


@pytest_asyncio.fixture
async def sim(tmp_path):
    from lumi.pascal.hardware import build_pld_driver, build_sim_pld_service

    model, service = build_sim_pld_service(time_scale=200.0)
    service.start()
    pld, workers = build_pld_driver(service.address, tmp_path / "log")
    for worker in workers:
        worker.start()
    fast = dict(BOUNDS, warm_up_current_ramp_rate=50.0, warm_up_max_waittime=20.0, warm_up_wait_interval=0.05)
    handler, db = await make_handler(tmp_path, PldChamber(HandlerBus(pld)), bounds=fast)
    yield handler, model, service
    pld.release_on_shutdown()
    for worker in workers:
        worker.stop()
    service.stop()
    await db.close()


async def test_a_growth_runs_end_to_end_on_the_sim(sim, monkeypatch):
    import lumi.experiment.manager as manager_module
    monkeypatch.setattr(manager_module, "RAMP_LIMITS", ((0.0, 120.0),))  # the sim's clock, not a substrate
    handler, model, service = sim
    assert (await handler.check_mi_mode(CheckMiMode(timeout_s=1))).status == "on"
    await handler.manager.initiate_heating_laser(timeout=5)
    await handler.to_temperature(ToTemperature(temperature=400, ramp_rate=120))
    result = await wait_task(handler)
    assert result["ok"] is True, result
    assert abs(await handler.manager.get_current_temperature() - 400) < 10

    await handler.perform_deposition(PerformDeposition(
        num_pulse=50, laser_repetition_rate=10.0, target_id="C", is_dryrun=False))
    result = await wait_task(handler)
    assert result["ok"] is True, result
    state = await handler.manager.chamber.state()
    assert state.motion.target == "C" and state.laser.pulses_fired == 50
    assert state.sample_shutter_away and state.motion.auto_spin and state.motion.auto_twist
    assert service.servicer.controller == "lumi-pascal"


async def test_stop_fire_from_another_client_aborts_the_deposition(sim):
    from lumi.pascal.pld.client import PldClient
    from lumi.pascal.pld.proto import pld_pb2 as pb

    handler, model, service = sim
    await handler.perform_deposition(PerformDeposition(
        num_pulse=100_000, laser_repetition_rate=10.0, target_id="A", is_dryrun=False))
    await asyncio.sleep(1.0)
    gui = PldClient(service.address, client="pld-gui")
    try:
        ok, message = await asyncio.to_thread(gui.call, "StopFire", pb.Empty())
    finally:
        gui.close()
    assert ok, message
    result = await wait_task(handler)
    assert result["ok"] is False and result["error"].startswith("PldStopped:")
    assert result["aborted"] is True
    assert 0 < model.laser_pulses < 100_000


async def test_stop_deposition_on_the_sim(sim):
    handler, model, service = sim
    await handler.perform_deposition(PerformDeposition(
        num_pulse=100_000, laser_repetition_rate=10.0, target_id="A", is_dryrun=False))
    await asyncio.sleep(1.0)
    reply = await handler.stop_deposition(StopDeposition(reason="test"))
    assert reply.task_kind == "perform_deposition" and reply.laser.startswith("stop sent"), reply
    result = await wait_task(handler)
    assert result["aborted"] is True and result["error"] == "stopped by request: test"
    fired = model.laser_pulses
    await asyncio.sleep(0.5)
    assert model.laser_idle and 0 < fired == model.laser_pulses < 100_000
    laser = (await handler.manager.chamber.state()).laser
    assert laser.stop_requested and laser.pulses_requested == 100_000


async def test_set_laser_energy_and_hv_on_the_sim(sim):
    handler, model, service = sim
    energy = await handler.set_laser_energy(SetLaserEnergy(mj=300))
    assert (energy.mode, energy.energy_mj) == ("EGY PGR", 300.0)
    hv = await handler.set_laser_hv(SetLaserHv(kv=21))
    assert (hv.mode, hv.hv_kv) == ("HV PGR", 21.0)
    # The sim's excimer starts at CM=1; each change borrowed the port and gave it back.
    assert (await handler.manager.chamber.state()).excimer.control is False


async def test_cancel_task_holds_the_ld_current_on_the_sim(sim):
    handler, model, service = sim
    await handler.manager.initiate_heating_laser(timeout=5)
    await handler.to_temperature(ToTemperature(temperature=900, ramp_rate=1))
    for _ in range(200):  # past Lumi's warm-up, into the PID's ramp
        heater = (await handler.manager.chamber.state()).heater
        if heater.pid_on and heater.temperature_goal == 900:
            break
        await asyncio.sleep(0.05)
    reply = await handler.cancel_task(CancelTask(reason="hold here"))
    assert reply.task_kind == "to_temperature" and reply.chamber.startswith("PID off: LD held at"), reply
    assert (await wait_task(handler))["aborted"] is True
    held = (await handler.manager.chamber.state()).heater
    await asyncio.sleep(0.5)
    heater = (await handler.manager.chamber.state()).heater
    assert not heater.pid_on and heater.current_set == held.current_set


async def test_target_names_come_from_pld_service_not_pldconfig(fake):
    # REA-Chamber, 2026-11-23: a dry run named E SmFeO3 from the leftover PLDconfig.ini;
    # E holds SrRuO3. Under the pld driver the names are pld-service's target_names.
    handler, client = fake
    handler.manager.target_mapper = {"A": "TG1name", "B": "TG2name", "E": "TG5name", "Clear": "TG7name"}
    client.target_names = {"A": "SpotSizeCrys", "B": "TbFeO3", "E": "SrRuO3"}
    assert await handler.manager.show_available_targets() == {
        "A": "SpotSizeCrys", "B": "TbFeO3", "E": "SrRuO3", "Clear": "Clear"}
    assert await handler.manager.get_target_id_by_name("srruo3") == "E"
    with pytest.raises(ValueError, match="no target 'SmFeO3' in the chamber; loaded: .*'E': 'SrRuO3'"):
        await handler.manager.get_target_id_by_name("SmFeO3")
    client.target_names["B"] = ""
    with pytest.raises(ValueError, match="slot B holds no target"):
        await handler.manager.get_target_name_by_id("B")
