"""The chamber, as the experiment node drives it: one backend per driver.

`ExperimentManager` says what it wants done -- "select target A", "ramp to 650 C at
20 C/min from where the substrate is", "fire 300 pulses at 5 Hz" -- and reads what the
chamber reports, in PLD Controller's log columns. A backend does both for one driver:

- `PldChamber` (the default): pld-service through `chamber.pld`. Each action is the
  service operation that does it, and the readings are the service's live state.
- `MiChamber` (`--use-legacy-mi-mode`): PASCAL's MI scripts through `chamber.mi_mode`,
  and the readings are the newest row of PASCAL's chamber log -- what the manager did
  before there was a choice, command for command.

The readings come back keyed and decoded as `lumi.pascal.chamber_log.process_row` leaves
a log row ("TG No.", "HT Temp moni", "Motor free", "MV10 (Main)", ...), so the manager's
interlocks read the same fields whichever driver is behind them.

Under pld-service a refusal (`ok=false`) raises `PldRefused` with the service's reason,
and a fire cut short by StopFire raises `PldStopped`: an abort, never re-fired. The
service enforces every chamber safety rule itself; this only surfaces its answer.
"""

from __future__ import annotations

import logging
from typing import Protocol

from lumi.base.mq.client import RemoteError
from lumi.base.mq.context import current_actor
from lumi.contracts.payloads.common import Empty
from lumi.contracts.payloads.pld import (
    PldAutoMotionRequest,
    PldChamberState,
    PldCurrentRequest,
    PldFireRequest,
    PldExcimer,
    PldFlowRequest,
    PldLaserEnergyRequest,
    PldLaserHvRequest,
    PldLaserModeRequest,
    PldLoggingRequest,
    PldPositionRequest,
    PldPressureRequest,
    PldEvent,
    PldEventQuery,
    PldReply,
    PldSequenceRequest,
    PldShutterRequest,
    PldSwitchRequest,
    PldTargetRequest,
    PldTemperatureRequest,
)
from lumi.experiment.mi import MiCommandRunner, brief as mi_brief
from lumi.generated.clients.chamber import ChamberLogClient, ChamberPldClient
from lumi.pascal import command as pcmd
from lumi.pascal.log_fields import PARSE_DICT
from lumi.pascal.pld.columns import values_from_state

log = logging.getLogger(__name__)

#: The client name the chamber node uses with pld-service (`lumi.pascal.pld.client`).
PLD_CLIENT_NAME = "lumi-pascal"


class PldRefused(RuntimeError):
    """pld-service refused an operation; the message is its reason."""


class PldStopped(PldRefused):
    """A fire was stopped by StopFire -- a person (the REA GUI, or any client) ended the
    deposition. An abort: the task fails and the run goes no further. Never re-fired."""

    #: How pld-service starts a FireLaser reply cut short by StopFire.
    PREFIX = "stopped by request"


class ChamberBackend(Protocol):
    """What `ExperimentManager` needs of the chamber. Every action returns once the
    chamber has done it (a move arrived, a train fired) unless it says otherwise."""

    driver: str  # "pld" or "legacy-mi"

    async def readings(self) -> dict: ...
    async def check(self, timeout: float = 10.0) -> tuple[str, str]: ...

    async def select_target(self, target: str) -> None: ...
    async def target_auto_motion(self) -> None: ...
    async def move_mask(self, position: float, speed_mm_s: float = 0.0, accel_mm_s_per_ms: float = 0.0) -> None: ...
    async def move_rheed_gun(self, position: float) -> None: ...
    async def rotate_sample_to(self, angle: float) -> None: ...
    async def rotate_sample_by(self, delta: float) -> None: ...
    async def sample_shutter(self, open_: bool) -> None: ...
    async def fire(self, pulses: int, rate_hz: float) -> None: ...
    async def stop_fire(self) -> str: ...
    async def set_laser_energy(self, mj: float) -> PldExcimer: ...
    async def set_laser_hv(self, kv: float) -> PldExcimer: ...

    async def heater_on(self) -> None: ...
    async def heater_off(self) -> None: ...
    async def manual_current(self) -> None: ...
    async def set_heating_current(self, amps: float) -> None: ...
    async def ramp_to(self, celsius: float, ramp_c_per_min: float, wait: bool) -> None: ...
    async def coast_to(self, celsius: float, ramp_c_per_min: float, wait: bool) -> None: ...
    async def hold_current(self) -> str: ...
    async def heater_trip(self) -> float | None: ...

    async def set_mfc_flow(self, mfc: int, sccm: float) -> None: ...
    async def set_mfc_control(self, enabled: bool) -> None: ...
    async def set_pressure(self, torr: float) -> str: ...
    async def set_pressure_control(self, on: bool) -> str: ...

    async def start_logging(self, file_name: str, interval_s: int) -> None: ...
    async def stop_logging(self) -> None: ...


# --- pld-service ------------------------------------------------------------------


def readings_from_state(state: PldChamberState) -> dict:
    """pld-service's state as a decoded log row: the columns `values_from_state` writes
    to the growth log, plus each status word's named bits, as `process_row` adds them."""
    values = values_from_state(state)
    row = dict(values)
    for column, bits in PARSE_DICT.items():
        word = int(values.get(column, 0) or 0)
        row.update({name: bool(word >> bit & 1) for bit, name in bits.items()})
    row["time"] = state.time
    return row


class PldChamber:
    """The chamber through `chamber.pld` -- see the module docstring."""

    driver = "pld"

    def __init__(self, client: ChamberPldClient, *, client_name: str = PLD_CLIENT_NAME) -> None:
        self.client = client
        self.client_name = client_name

    async def _call(self, op: str, req=None) -> PldReply:
        try:
            # Credit the op to whoever asked the experiment node for it (an MCP agent, a
            # Deck user), so chamber.pld's activity says who, not just "experiment".
            reply = await self.client.call(op, req if req is not None else Empty(), actor=current_actor.get())
        except RemoteError as e:
            if "--use-legacy-mi-mode" in e.error_message:
                raise RuntimeError(
                    f"{e.error_message}. The experiment node defaults to the pld driver; start "
                    "it with --use-legacy-mi-mode too, or the chamber node without it"
                ) from None
            raise
        if not reply.ok:
            if reply.message.startswith(PldStopped.PREFIX):
                raise PldStopped(f"{op} {reply.message}; the run is aborted, not retried")
            raise PldRefused(f"pld-service refused {op}: {reply.message}")
        if reply.message and reply.message not in ("done", "ok"):
            log.info("pld %s: %s", op, reply.message)
        return reply

    async def state(self) -> PldChamberState:
        return await self.client.chamber_state()

    async def readings(self) -> dict:
        return readings_from_state(await self.state())

    async def check(self, timeout: float = 10.0) -> tuple[str, str]:
        """Whether the driver can operate the chamber: `on`, `off`, or `busy` (another
        client holds control)."""
        try:
            state = await self.state()
        except RemoteError as e:
            return "off", f"chamber.pld did not answer: {e.error_message}"
        except TimeoutError:
            return "off", "the chamber node did not answer; is it running?"
        if not state.connected:
            return "off", "pld-service is up but not every chamber port answered its last poll"
        if state.read_only:
            return "off", ("pld-service is running on hardware read-only: every operation is "
                           "refused. A person has to restart it with --allow-operations")
        if state.controller and state.controller != self.client_name:
            return "busy", (f"{state.controller!r} holds control of pld-service; operations are "
                            "refused until it releases (taking it by force is acquire_control "
                            "force=true, a person's call)")
        return "on", f"pld-service ({state.backend}) is connected and taking operations"

    async def heater_trip(self) -> float | None:
        """The reading (°C) above which pld-service cuts the heater ([heater] max_celsius),
        read live: a person can change it. None when the service does not say."""
        return (await self.state()).limits.heater_max_celsius or None

    # --- motion -------------------------------------------------------------------

    async def select_target(self, target: str) -> None:
        # `pcmd.Targets.Clear` str()s as "Targets.Clear"; the service wants "Clear".
        await self._call("select_target", PldTargetRequest(target=str(getattr(target, "value", target)), wait=True))

    async def target_auto_motion(self) -> None:
        await self._call("set_target_auto_motion", PldAutoMotionRequest(spin=True, twist=True))

    async def move_mask(self, position: float, speed_mm_s: float = 0.0, accel_mm_s_per_ms: float = 0.0) -> None:
        # Speed and accel are for this move only; 0 leaves the service's default.
        await self._call("set_mask_position", PldPositionRequest(
            position=float(position), wait=True,
            speed_mm_s=float(speed_mm_s), accel_mm_s_per_ms=float(accel_mm_s_per_ms)))

    async def move_rheed_gun(self, position: float) -> None:
        await self._call("set_rheed_gun_x", PldPositionRequest(position=float(position), wait=True))

    async def rotate_sample_to(self, angle: float) -> None:
        await self._call("set_sample_position", PldPositionRequest(position=float(angle) % 360.0, wait=True))

    async def rotate_sample_by(self, delta: float) -> None:
        # The service takes absolute angles only.
        angle = (await self.state()).motion.sample_angle
        if angle is None:
            raise PldRefused("pld-service reports no sample angle to rotate from")
        await self.rotate_sample_to(angle + float(delta))

    async def sample_shutter(self, open_: bool) -> None:
        await self._call("set_sample_shutter", PldShutterRequest(in_front=not open_))

    async def fire(self, pulses: int, rate_hz: float) -> None:
        await self._call("fire_laser", PldFireRequest(pulses=int(pulses), rate_hz=float(rate_hz), wait=True))

    async def stop_fire(self) -> str:
        return (await self._call("stop_fire")).message

    async def set_laser_energy(self, mj: float) -> PldExcimer:
        return await self._set_excimer("energy", "set_laser_energy", PldLaserEnergyRequest(mj=float(mj)))

    async def set_laser_hv(self, kv: float) -> PldExcimer:
        return await self._set_excimer("hv", "set_laser_hv", PldLaserHvRequest(kv=float(kv)))

    async def _set_excimer(self, mode: str, op: str, req) -> PldExcimer:
        state = await self.state()
        if state.laser.status == "firing":
            raise RuntimeError("the laser is firing: stop the train before changing the excimer")
        # Every excimer setting needs its settings port (CM=2). Take it only for the
        # change: the second PC gets it back, as it was.
        took = not state.excimer.control
        if took:
            await self._call("take_laser_control")
        try:
            await self._call("set_laser_mode", PldLaserModeRequest(mode=mode))
            await self._call(op, req)
        finally:
            if took:
                await self._call("release_laser")
        return (await self.state()).excimer

    # --- sequences (pld-service runs a step list) ---------------------------------

    async def run_sequence(self, name: str, steps: list[dict]) -> str:
        """Start it; pld-service answers 'started' and runs it on its own."""
        return (await self._call("run_sequence", PldSequenceRequest(name=name, steps=steps, wait=False))).message

    async def pause_sequence(self) -> str:
        return (await self._call("pause_sequence")).message

    async def resume_sequence(self) -> str:
        return (await self._call("resume_sequence")).message

    async def cancel_sequence(self) -> str:
        return (await self._call("cancel_sequence")).message

    async def recent_events(self, limit: int = 1000) -> list[PldEvent]:
        return (await self.client.call("recent_events", PldEventQuery(limit=limit))).events

    async def hold_laser_in_energy_mode(self) -> bool:
        """Take the excimer's settings port (CM=2) and put it in energy mode, for a
        sequence's laser_energy steps: it cannot be taken while the run holds the
        service. True if this took it, so the caller gives it back afterwards."""
        took = not (await self.state()).excimer.control
        if took:
            await self._call("take_laser_control")
        try:
            await self._call("set_laser_mode", PldLaserModeRequest(mode="energy"))
        except BaseException:
            if took:
                await self._call("release_laser")
            raise
        return took

    async def release_laser(self) -> None:
        await self._call("release_laser")

    # --- heater -------------------------------------------------------------------

    async def heater_on(self) -> None:
        # MI's Heating Laser Lock ACTIVE / Heating Laser ON / Threshold ON, in order. Not
        # PID: from cold the pyrometer has no reading and pld-service refuses it ("PID
        # refused: no pyrometer reading"). ramp_to engages it once there is something to
        # hold, after to_temperature's manual warm-up.
        if (await self.state()).motion.sample_too_low:
            # pld-service holds only Mask1 on this sensor, not the heater.
            raise RuntimeError("the heating laser was not switched on: the sample holder is too low "
                               "(motion.sample_too_low). Ask a person to raise it to deposition "
                               "height by hand, then try again")
        for op in ("set_heater_key", "set_heater_start", "set_heater_threshold"):
            await self._call(op, PldSwitchRequest(on=True))

    async def heater_off(self) -> None:
        for op in ("set_temperature_control", "set_heater_threshold", "set_heater_start", "set_heater_key"):
            await self._call(op, PldSwitchRequest(on=False))

    async def manual_current(self) -> None:
        await self._call("set_temperature_control", PldSwitchRequest(on=False))

    async def set_heating_current(self, amps: float) -> None:
        await self._call("set_heating_current", PldCurrentRequest(amps=float(amps)))

    async def ramp_to(self, celsius: float, ramp_c_per_min: float, wait: bool) -> None:
        # PID first: engaged, it holds the present temperature; the setpoint then ramps
        # from there. SetTemperature with `wait` returns once the substrate arrives.
        await self._call("set_temperature_control", PldSwitchRequest(on=True))
        await self._call("set_temperature", PldTemperatureRequest(
            celsius=float(celsius), ramp_c_per_min=float(ramp_c_per_min), wait=wait))

    async def coast_to(self, celsius: float, ramp_c_per_min: float, wait: bool) -> None:
        # pld-service has one setpoint operation; below its range (about 140 C) it
        # refuses, and that refusal is the answer.
        await self._call("set_temperature", PldTemperatureRequest(
            celsius=float(celsius), ramp_c_per_min=float(ramp_c_per_min), wait=wait))

    async def hold_current(self) -> str:
        # PID off is manual at the present current: no new setpoint, no warm-up, the LD
        # carries on as it is. It also ends a waited SetTemperature still running.
        heater = (await self.state()).heater
        if not heater.pid_on:
            return f"heater on manual current ({heater.current_set} A): left as it is"
        await self._call("set_temperature_control", PldSwitchRequest(on=False))
        return f"PID off: LD held at {heater.current_set} A"

    # --- gas ----------------------------------------------------------------------

    async def set_mfc_flow(self, mfc: int, sccm: float) -> None:
        if int(mfc) != 1:
            raise PldRefused(f"MFC{mfc} is not used in this chamber (pld-service drives MFC1 only)")
        await self._call("set_mfc_flow", PldFlowRequest(mfc=1, sccm=float(sccm)))

    async def set_mfc_control(self, enabled: bool) -> None:
        # The service has no MFC master gate: closing it is MFC1 to zero, opening it nothing.
        if not enabled:
            await self._call("set_mfc_flow", PldFlowRequest(mfc=1, sccm=0.0))

    async def set_pressure(self, torr: float) -> str:
        """pld-service's reply: what the setpoint started (a regime switch's plan)."""
        return (await self._call("set_pressure", PldPressureRequest(torr=float(torr)))).message

    async def set_pressure_control(self, on: bool) -> str:
        return (await self._call("set_pressure_control", PldSwitchRequest(on=bool(on)))).message

    # --- the growth log -----------------------------------------------------------

    async def start_logging(self, file_name: str, interval_s: int) -> None:
        await self._call("start_logging", PldLoggingRequest(file_name=file_name, interval_s=float(interval_s)))

    async def stop_logging(self) -> None:
        await self._call("stop_logging")


# --- legacy: MI mode --------------------------------------------------------------


class MiChamber:
    """The chamber through PASCAL's MI mode and its chamber log -- see the module
    docstring. Each action is the MI script the manager issued before pld-service."""

    driver = "legacy-mi"

    def __init__(self, runner: MiCommandRunner, chamber_log: ChamberLogClient) -> None:
        self.runner = runner
        self.chamber_log = chamber_log

    async def _run(self, *commands) -> None:
        for command in commands:
            await self.runner.execute(command)

    async def readings(self) -> dict:
        batch = await self.chamber_log.log()
        if not batch.entries:
            raise RuntimeError("chamber log has no rows yet")
        return batch.entries[-1].values

    async def check(self, timeout: float = 10.0) -> tuple[str, str]:
        """Whether PASCAL is taking MI commands, as (status, message).

        Nothing in the chamber log says whether MI Mode is on: with it off, PASCAL never
        picks a script up and every command just hangs until it times out. So send one
        that does nothing (`Wait 0 sec`) and see whether it completes. "busy" when
        another script is running -- the probe would only queue behind it.
        """
        running = [
            e for e in (await self.runner.client.list_execution()).executions
            if not e.is_execution_finished
        ]
        probe = pcmd.Wait(0).to_text()
        if running and running[0].commands == probe:
            # An earlier probe that PASCAL never picked up. It holds the queue, so a new
            # one would only sit behind it -- and it still being there is the answer.
            return "off", (
                "an earlier MI Mode probe is still waiting for PASCAL to pick it up: MI "
                "Mode is still off. Ask a person to switch PASCAL to MI Mode"
            )
        if running:
            return "busy", (
                f"another MI script is running ({mi_brief(running[0].commands)}); the probe "
                "would queue behind it, so MI Mode cannot be checked until it finishes"
            )
        try:
            await self.runner.execute(probe, timeout=timeout, raise_on_abort=False)
        except TimeoutError:
            return "off", (
                f"PASCAL did not run a no-op script within {timeout:.0f}s: MI Mode is "
                "probably off. Ask a person to switch PASCAL to MI Mode. The probe stays "
                "queued and runs harmlessly once it is on"
            )
        return "on", "PASCAL ran a no-op script: MI Mode is on"

    async def heater_trip(self) -> float | None:
        return None  # MI mode does not say; experiment.bounds.temperature_max stands

    # --- motion -------------------------------------------------------------------

    async def select_target(self, target: str) -> None:
        await self._run(pcmd.SelectTarget(target, nowait=False))

    async def target_auto_motion(self) -> None:
        await self._run(pcmd.TargetRotationMode(mode=pcmd.TargetRotationModeType.AUTO),
                        pcmd.TargetTwistMode(mode=pcmd.TargetTwistModeType.AUTO))

    async def move_mask(self, position: float, speed_mm_s: float = 0.0, accel_mm_s_per_ms: float = 0.0) -> None:
        if speed_mm_s or accel_mm_s_per_ms:
            raise RuntimeError("legacy MI mode moves the mask at PASCAL's speed: speed_mm_s and "
                               "accel_mm_s_per_ms need the pld driver")
        await self._run(pcmd.SetMaskPosition(mask_id=pcmd.MaskID.M1, distance=position, sync=False, nowait=False))

    async def move_rheed_gun(self, position: float) -> None:
        await self._run(pcmd.SetRHEEDGunX(position))

    async def rotate_sample_to(self, angle: float) -> None:
        await self._run(pcmd.SetSamplePosition(angle, sync=False, nowait=False))

    async def rotate_sample_by(self, delta: float) -> None:
        await self._run(pcmd.RotateSample(delta, sync=False, nowait=False))

    async def sample_shutter(self, open_: bool) -> None:
        await self._run(pcmd.SampleShutter(pcmd.PascalState("ON" if open_ else "OFF")))

    async def fire(self, pulses: int, rate_hz: float) -> None:
        await self._run(pcmd.TriggerLaser(num_pulse=pulses, frequency=rate_hz, sync=False, nowait=False))

    async def stop_fire(self) -> str:
        raise NotImplementedError(
            "MI mode has no stop for a running train; use PASCAL's own STOP. pld-service "
            "(the default driver) has stop_fire")

    async def set_laser_energy(self, mj: float) -> PldExcimer:
        raise NotImplementedError(self._NO_EXCIMER)

    async def set_laser_hv(self, kv: float) -> PldExcimer:
        raise NotImplementedError(self._NO_EXCIMER)

    _NO_EXCIMER = (
        "MI mode cannot reach the excimer: set its energy or HV on the laser's own PC. "
        "pld-service (the default driver) has set_laser_energy and set_laser_hv")

    # --- heater -------------------------------------------------------------------

    async def heater_on(self) -> None:
        await self._run(
            pcmd.HeatingLaserLock(locked=False, nowait=False),
            pcmd.HeatingLaser(state=pcmd.PascalState("ON"), nowait=False),
            pcmd.HeatingLaserThreshold(state=pcmd.PascalState("ON")),
            pcmd.TemperatureControl(mode=pcmd.TemperatureControlModeType.PID),
        )

    async def heater_off(self) -> None:
        await self._run(
            pcmd.TemperatureControl(mode=pcmd.TemperatureControlModeType.MANUAL),
            pcmd.HeatingLaserThreshold(state=pcmd.PascalState("OFF")),
            pcmd.HeatingLaser(state=pcmd.PascalState("OFF"), nowait=False),
            pcmd.HeatingLaserLock(locked=True, nowait=False),
        )

    async def manual_current(self) -> None:
        await self._run(pcmd.TemperatureControl(mode=pcmd.TemperatureControlModeType.MANUAL))

    async def set_heating_current(self, amps: float) -> None:
        await self._run(pcmd.SetHeatingCurrent(current=float(amps)))

    async def ramp_to(self, celsius: float, ramp_c_per_min: float, wait: bool) -> None:
        # Target first, then the ramp rate, then PID on: the controller then ramps from
        # where the substrate is. Engaged before the target, PID would chase whatever
        # setpoint it still holds -- after the manual warm-up, the cold 160. The same
        # target again without (Nowait) changes nothing but holds the script until the
        # substrate arrives.
        await self._run(
            pcmd.TemperatureSet(celsius, nowait=True),
            pcmd.TemperatureRamp(ramp_c_per_min, state=pcmd.PascalState("ON")),
            pcmd.TemperatureControl(mode=pcmd.TemperatureControlModeType.PID),
        )
        if wait:
            await self._run(pcmd.TemperatureSet(celsius, nowait=False))

    async def coast_to(self, celsius: float, ramp_c_per_min: float, wait: bool) -> None:
        await self._run(
            pcmd.TemperatureRamp(ramp_c_per_min, state=pcmd.PascalState("ON")),
            pcmd.TemperatureSet(celsius, nowait=not wait),
        )

    async def hold_current(self) -> str:
        raise NotImplementedError(
            "MI mode cannot interrupt a PASCAL command; pld-service (the default driver) can")

    # --- gas ----------------------------------------------------------------------

    async def set_mfc_flow(self, mfc: int, sccm: float) -> None:
        await self._run(pcmd.SetMFC1Flow(sccm) if int(mfc) == 1 else pcmd.SetMFC2Flow(sccm))

    async def set_mfc_control(self, enabled: bool) -> None:
        await self._run(pcmd.SetMFCControl(enable=enabled))

    async def set_pressure(self, torr: float) -> str:
        await self._run(pcmd.SetPressure(torr))
        return f"Set Pressure={torr:g} sent to PASCAL"

    async def set_pressure_control(self, on: bool) -> str:
        await self._run(pcmd.PressureControl(state=pcmd.PascalState(on)))
        return f"Pressure Control {'ON' if on else 'OFF'} sent to PASCAL"

    # --- the chamber log ----------------------------------------------------------

    async def start_logging(self, file_name: str, interval_s: int) -> None:
        await self._run(pcmd.SetLogInterval(interval_s), pcmd.DataLogging(file_name, pcmd.PascalState("ON")))

    async def stop_logging(self) -> None:
        await self._run(pcmd.DataLogging("", pcmd.PascalState("OFF")))


__all__ = ["ChamberBackend", "MiChamber", "PldChamber", "PldRefused", "PldStopped", "readings_from_state"]
