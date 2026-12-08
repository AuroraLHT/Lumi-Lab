"""The PLD chamber driver's payloads: pld-service's gRPC API, as bus models.

pld-service (the REA repo's Rust control service on the PLD PC) owns the chamber's
serial ports and enforces every safety rule itself. These models mirror its
`pld.v1` messages (src/lumi/pascal/pld/proto/pld.proto) one for one, field names
included, so a reader of either side can find the other. Two deliberate differences:

- A reading the service reports as NaN (the pyrometer below ~140 C, IG1 warming up, a
  setpoint outside PID mode) is `None` here. JSON has no NaN.
- `raw_words` (every polled PLC word) is not carried: many of its bits are still
  unconfirmed, and nothing should be built on them without asking the REA side first.

An operation answers `PldReply`. `ok=False` is a refusal -- the service said no, and
`message` says why (an interlock, a limit, `read_only`, another client holding
control). A refusal is an answer, not an error, so it is returned rather than raised:
the caller decides whether to stop.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

from .common import ServerStateBase

# --- state ------------------------------------------------------------------------


class PldPressures(BaseModel):
    ig1: float | None = Field(None, description="Main chamber ion gauge, Torr; 0 with the filament off")
    ig3: float | None = Field(None, description="Load-lock ion gauge, Torr")
    cdg10: float | None = None
    cdg11: float | None = None
    tcg: list[float | None] = Field(default_factory=list, description="TCG1/2/3 (order not yet confirmed)")
    tcg31: float | None = None
    ig1_on: bool = False
    ig3_on: bool = False


class PldHeater(BaseModel):
    temperature: float | None = Field(None, description="Pyrometer, C; None below ~140 C")
    emissivity: float | None = None
    current_set: float | None = Field(None, description="Last current written to the LD, A")
    current_monitor: float | None = None
    power_on: bool = False
    ready: bool = Field(False, description="Valve interlock satisfied")
    started: bool = False
    temperature_setpoint: float | None = Field(None, description="The ramped setpoint the PID follows now")
    pid_on: bool = False
    key_on: bool = False
    start_on: bool = False
    threshold_on: bool = False
    current_min: float | None = Field(None, description="PID output limits, A (min: the 6 A threshold current)")
    current_max: float | None = None
    temperature_goal: float | None = Field(None, description="Final PID setpoint, C")
    ramp_c_per_min: float = Field(0.0, description="0 = jump")
    auto_tune: bool = Field(False, description="tune_heater is running")
    kp: float | None = Field(None, description="PID gains in use: A/C, A/(C s), A s/C")
    ki: float | None = None
    kd: float | None = None
    writes_failing: bool = Field(False, description="The per-cycle LD current writes are failing")
    tune_cycles_done: int = Field(0, description="tune_heater: relay cycles done (0 when not tuning)")
    tune_cycles: int = Field(0, description="tune_heater: relay cycles in all (0 when not tuning)")
    warming_up: bool = Field(
        False, description="set_temperature from below 200 C: LDmin (7.6 A) held until then, PID after")


class PldMotion(BaseModel):
    target_angle: float | None = None
    target: str = Field("", description="A..F, Clear, or empty between slots")
    sample_angle: float | None = Field(
        None, description="Degrees from sample_zero (the angle zero_sample set as 0)")
    sample_zero: float | None = Field(
        None, description="pld-service's [motion] sample_zero: the stage's raw angle that reads 0 deg "
                          "(raw = sample_angle + sample_zero, mod 360). None from a pld-service before REA "
                          "0a3b850. Added by the chamber node, so a recording's start state carries it")
    mask_position: float | None = None
    rheed_gun_x: float | None = None
    axes: dict[str, str] = Field(default_factory=dict, description="axis -> IDLE/MOVING/HOMING/SETTLING/STOPPED")
    target_spinning: bool = False
    target_twisting: bool = False
    motor_free: bool = Field(False, description="Holding lock released: axes back-driveable, not under servo")
    auto_spin: bool = False
    auto_twist: bool = False
    motors_stopped: bool = Field(False, description="Motor Stop latched (stop_motors): moves, homing, "
                                 "spin, twist and fires refused until reset_motors")
    homing_needed: list[str] = Field(default_factory=list, description="Axes left without a home "
                                     "reference (the ones moving when the motors were stopped): "
                                     "home_axis before relying on their position")
    sample_too_low: bool = Field(False, description="The sample is below its height threshold (Z "
                                 "sensor; set by hand): the PLC will not move Mask1, and pld-service "
                                 "refuses Mask1 moves and homing until a person raises it")


class PldLaser(BaseModel):
    """The PLC's trigger train (FireLaser), not the excimer itself."""

    status: str = Field("", description="idle, firing, finished, or stopped (after stop_fire)")
    pulses_fired: int = 0
    missed_shots: int = 0
    rate_hz: float = Field(0.0, description="The current or last train's rate as the PLC runs it "
                           "(1000 / the whole-ms period); 0 before the first train. A train "
                           "started by another program than pld-service does not show here.")
    pulses_requested: int = Field(0, description="The current or last train's requested pulse "
                                  "count; 0 before the first train.")
    stop_requested: bool = Field(False, description="StopFire was sent during the present train "
                                 "(cleared by the next fire)")


class PldLaserCode(BaseModel):
    code: int
    kind: str = Field("", description="interlock-hw, interlock-sw, warning")
    meaning: str = ""


class PldExcimer(BaseModel):
    """The COMPexPro as its own polls report it."""

    present: bool = Field(False, description="The service has a laser link")
    connected: bool = False
    opmode: str = ""
    waiting: bool = Field(False, description="OFF,WAIT: switching on, about 8 s")
    status: str = ""
    codes: list[PldLaserCode] = Field(default_factory=list)
    mode: str = Field("", description="Running mode, e.g. HV PGR, EGY PGR")
    hv: float | None = Field(None, description="HV set point, kV")
    energy_set: float | None = Field(None, description="Energy set point, mJ")
    energy: float | None = Field(None, description="Measured average while running, mJ")
    control: bool = Field(False, description="The laser takes settings from our port; false = the second PC has it")
    trigger: str = ""
    reprate: float | None = None
    counter: int = 0
    tube_temperature: float | None = None
    tube_pressure: float | None = None
    version: str = ""
    hv_min: float | None = None
    hv_max: float | None = None
    energy_min: float | None = None
    energy_max: float | None = None


class PldFlowPoint(BaseModel):
    sccm: float
    torr: float


class PldGas(BaseModel):
    mfc1_setpoint: float | None = None
    mfc1_flow: float | None = None
    pumping: str = Field("", description="full, throttled, closed (from MV10 / MV11)")
    pressure_control: bool = Field(False, description="regulating (not while armed or switching)")
    pressure_setpoint: float | None = Field(None, description="Torr; None when not set (off or armed)")
    pressure_gauge: str = Field("", description="IG1, CDG10 or CDG11")
    pressure_mode: str = Field("", description="off, armed, switching to low|high, then low (table), "
                                                "high (PID) or auto-tune")
    #: off, armed, switching or regulating: Lumi's reading of the three fields above.
    #: Never take it from pressure_mode alone: an older pld-service names the setpoint's
    #: regime there ("high (PID)") with control off.
    pressure_control_state: str = Field("off", description="off, armed, switching or regulating")
    flow_min: float | None = None
    flow_max: float | None = None
    pressure_kp: float | None = None
    pressure_ki: float | None = None
    pressure_kd: float | None = None
    pressure_table: list[PldFlowPoint] = Field(default_factory=list)
    pressure_switch_step: str = ""
    #: High regime with pld-service's [pressure] bypass_auto = 1 (REA 7b06047): the bypass
    #: valve takes a band by the setpoint, open (to 1e-2 Torr), middle (to 3e-2) or close
    #: (to 1e-1). A setpoint in another band holds the PID on the lower of the old and new
    #: setpoints while the valve turns, then goes to the new one (REA 68b9faf).
    bypass_band: str = Field("", description="open, middle or close: where pressure control last turned "
                                             "the bypass valve; '' = not known or not in use")
    bypass_band_state: str = Field(
        "", description="'turning to <band> (PID on <hold> Torr)', 'settling at <band>', 'steady at <band>', "
                        "'valve not turned to <band>: <why>', 'waiting for the bypass motor ...', or '' when "
                        "not in use. The pressure is reached only once it starts with 'steady'. 'valve not turned' "
                        "means no turn was started (the valve cannot move): a warning, control stays on "
                        "with the valve where it is. A turn that started and then failed or was stopped "
                        "sets MFC1 to 0 and switches pressure control off (an interlock event)")

    @model_validator(mode="after")
    def _control_state(self) -> "PldGas":
        self.pressure_control_state = pressure_control_state(
            self.pressure_control, self.pressure_mode)
        return self


def pressure_control_state(control: bool, mode: str) -> str:
    """Pressure control's state from pld-service's gas fields: enabled first ("armed",
    nothing moved), then a setpoint switches the valves and IG1 to its regime
    ("switching") and control regulates to it."""
    if control:
        return "regulating"
    if mode.startswith("switching"):
        return "switching"
    if mode == "armed":
        return "armed"
    return "off"


class PldPump(BaseModel):
    running: bool = Field(False, description="The PLC run bit (TMP1 keeps it ~4.5 min while it spins down)")
    at_speed: bool = Field(False, description="TMPs: NOR bit; dry pumps: running past the ~12 s acceleration")
    state: str = Field("", description="off, starting, at speed, stopping")


class PldLoadLock(BaseModel):
    hatch_closed: bool = False
    ready: bool = Field(False, description="The PLC's vent condition: a sequence may start")
    sequence: str = Field("", description='"", "auto vent" or "auto vac" (the service\'s or the PLC\'s own)')
    step: str = Field("", description="What the sequence is doing now")
    pump_down_complete: bool = False
    below_sp1: bool = Field(False, description="TCG31 below ~4e-2 Torr")
    below_sp2: bool = Field(False, description="TCG31 below SP2 (~400 Torr rising, ~55 falling)")
    ig3_disabled: bool = False
    by_service: bool = Field(False, description="The sequence is the service's (cancel_load_lock stops it)")
    gv1: str = Field("", description="Manual gate valve to the main chamber: closed, open, moving")


class PldSession(BaseModel):
    """pld-service's PLC host-link session."""

    plc_session: bool = Field(False, description="The session is open")
    watchdog: bool = Field(
        False, description="The service started the PLC watchdog (only with pld-service --plc-watchdog)")
    link_error: str = Field(
        "", description="Why the PLC/gauge/pyrometer polls are failing (the service reconnects); empty while they work")
    valves_locked: bool = Field(
        False, description="The PLC watchdog tripped (DM30146 bit 8 off): the PLC ignores the open relays "
                           "of MV10, MV11, MV20 and MV21, and opening them is refused until PLD Controller's "
                           "start-up clears it")


class PldLimits(BaseModel):
    """The safety limits pld-service enforces, from its config: check before a refusal."""

    ig1_max_torr: float = Field(0.0, description="IG1 on refused, and switched off, above this on CDG10")
    ig3_max_torr: float = Field(0.0, description="IG3 likewise, on TCG31")
    mv3_max_torr: float = Field(0.0, description="MV3 open refused above this on TCG31")
    heater_max_celsius: float = Field(0.0, description="Above this the heater trips off")
    heater_max_amps: float = Field(0.0, description="LD current ceiling; heater.current_max is the PID's limit within it")
    ig1_off_torr: float = Field(
        0.0, description="IG1 switches itself off when its own reading stays above this (also before MV10 is closed by hand)")


class PldRheed(BaseModel):
    """The RHEED gun's controller, on pld-service's own link. Read-outs are None when
    unknown; ramps run at filament_ramp_ma_per_s and hv_ramp_v_per_s (30 mA/s and
    500 V/s by default), done when set == target."""

    present: bool = Field(False, description="The service has a RHEED link")
    read_only: bool = Field(False, description="Hardware without --allow-operations: the port is not opened")
    link_ok: bool = Field(False, description="The controller answered the last cycle")
    interlock: bool = Field(False, description="The controller's interlock switched filament and HV off")
    filament_open: bool = Field(
        False, description="Burnt or broken filament suspected (handset E002); filament and HV switched off")
    filament_on: bool = False
    filament_set_ma: float | None = Field(None, description="Sent now, ramping toward the target")
    filament_target_ma: float | None = None
    filament_readback_ma: float | None = None
    filament_last_ma: float | None = Field(None, description="Remembered set point; None = none")
    hv_on: bool = False
    hv_set_kv: float | None = None
    hv_target_kv: float | None = None
    hv_readback_kv: float | None = None
    hv_last_kv: float | None = None
    emission_ua: float | None = None
    focus_on: bool = False
    focus_set_ma: float | None = None
    focus_readback_ma: float | None = None
    x_on: bool = False
    x_set_ma: float | None = None
    x_readback_ma: float | None = None
    y_on: bool = False
    y_set_ma: float | None = None
    y_readback_ma: float | None = None
    last_alert: str = Field("", description="The last link-level alert, kept until the next")
    hv_ramping_down: bool = Field(
        False, description="rheed_hv_off or rheed_filament_off is ramping HV to 0 before switching it off")
    filament_ramping_down: bool = Field(
        False, description="rheed_filament_off (or rheed_all_off_gentle) in progress: HV down and off, then the "
                           "filament to its floor, then off")
    all_ramping_down: bool = Field(
        False, description="rheed_all_off_gentle in progress: focus, X and Y go off at its end")
    hv_ramp_v_per_s: float | None = Field(None, description="The HV ramp in use, V/s ([rheed] setting)")
    filament_ramp_ma_per_s: float | None = Field(None, description="The filament ramp in use, mA/s ([rheed] setting)")
    hv_max_kv: float | None = None
    filament_min_ma: float | None = None
    filament_max_ma: float | None = None
    focus_min_ma: float | None = None
    focus_max_ma: float | None = None
    x_min_ma: float | None = None
    x_max_ma: float | None = None
    y_min_ma: float | None = None
    y_max_ma: float | None = None


class PldBypass(BaseModel):
    """The bypass-valve stepper (Arduino board) on pld-service's own link, turning the VAT
    angle valve in MV11's line. Positions, steps and speeds are at the valve (REA 68b9faf):
    full steps, 10000 per valve turn, + toward open; at most 4 valve rpm. pld-service
    refuses moves unless the board reports firmware 2.7 to 2.11, 2.13, 2.14 or 2.14-ca
    (REA 012aba7; 2.12 is refused).

    The frame depends on the firmware (see `firmware`):
    - 2.13 and 2.14: home is the OPEN end, position 0; positions below it are negative and closed is
      about -travel. bypass_move_to takes -travel..0.
    - 2.7 to 2.11: home is the close end, position 0 (250 steps above the close switch; 100
      on 2.9 and later); positions are positive up to open_position.
    Not yet run by pld-service on the board."""

    present: bool = Field(False, description="The service has a link to the board")
    connected: bool = Field(False, description="The board answered the last poll")
    port: str = ""
    firmware: str = Field("", description="The board's firmware; 2.13, 2.14 and 2.14-ca use the open-end frame, older the close-end one")
    state: str = Field("", description="IDLE, MOVE, SEEK_OPEN, BACKOFF_OPEN, SEEK_CLOSE, BACKOFF_CLOSE, JOG (a maintenance jog from "
                                        "pld-gui, firmware 2.8+; it clears homed), SETTLE")
    position: float | None = Field(
        None, description="Full steps at the valve (10000 per turn), + toward open; on 2.13+ 0 is the open end "
                           "and closed is about -travel. None right after a board reset or a lost link")
    homed: bool = Field(
        False, description="Position 0 is known: the open end on 2.13, else 250 steps above the close switch "
                           "(100 on 2.9+). False after a board reset, a lost link or a maintenance jog, and "
                           "bypass_move_to is refused until bypass_home")
    open_position: float | None = Field(
        None, description="The open end, where bypass_open_fully parks (homed); about 0 on 2.13+. None = not known")
    open_fraction: float | None = Field(
        None, description="How far open, from pld-service: 0 = closed, 1 = open. On 2.13+ (position + travel) "
                           "/ travel, None until homed with a calibrated travel; before, position / open_position, "
                           "None unless homed and both known")
    close_switch: bool = False
    open_switch: bool = False
    energized: bool = Field(
        False, description="Coils powered; the board powers them off 1 s after every move (no holding torque)")
    rpm: float | None = Field(
        None, description="The board's speed; it boots at 4 rpm, so a set speed is lost on a board reset")
    last_end: str = Field(
        "", description="The last move's end line: 'EVT DONE pos=<p>', 'EVT STOPPED reason=<...> pos=<p>' or "
                        "'EVT FAULT code=<n> reason=<...> pos=<p>' (code 5: home again / check the switch); "
                        "from 2.11 a back-off adds ' found_at=<p> release=<d> hyst=<d>', and on the close side "
                        "' old_pos=<p>' (drift since the last homing; ignore it when the move started unhomed). "
                        "'' = none yet")
    moves_ended: int = Field(
        0, description="Counts the end lines. A bypass_move_to that goes via a homing first (the backlash "
                       "workaround) adds 2")
    error: str = Field("", description="The last link or board error; '' = none")
    max_rpm: float | None = Field(None, description="[bypass] max_rpm, valve rpm (4): bypass_set_speed's cap")
    max_steps: float | None = Field(None, description="[bypass] max_steps")
    motion_enabled: bool = Field(
        False, description="[bypass] motion = 1 (the default again since REA 5cf0270). False: home, "
                           "open-fully, move-to and move-by are refused; stop, release and set-speed still work")
    soft_close: float | None = Field(
        None, description="2.13+: the soft close stop offset, steps (0 = off); None on older firmware")
    travel: float | None = Field(
        None, description="2.13+: the calibrated open-to-close travel, steps (0 = not calibrated); closed is "
                           "position -travel. None on older firmware")
    drift: float | None = Field(
        None, description="2.13+: the last measured drift, steps, at an open or close homing; None = none yet")
    drift_alarm: bool = Field(
        False, description="2.13+: |drift| over 250 steps at the last homing at either end; cleared by a later one "
                           "within the limit")
    last_alarm: str = Field("", description="2.13+: the last 'EVT ALARM ...' line; '' = none since pld-service started")
    last_travel: str = Field(
        "", description="2.13+: the last travel calibration's line, 'EVT TRAVEL steps=<n> prev=<old>' or 'EVT TRAVEL aborted'")
    travels_ended: int = Field(0, description="2.13+: counts the travel calibrations' end lines")
    approach: str = Field(
        "", description="How bypass_move_to approaches now: 'direct', 'from below (MC, then up)' (before 2.13) "
                        "or 'from above (MO, then down)' (2.13)")
    close_pos: float | None = Field(
        None, description="2.13+: where the last close-end measurement parked (about -travel); None = none")
    close_alarm: bool = Field(
        False, description="2.14-ca (the close-alarm variant): the close switch was pressed during a move (the "
                           "move goes on); latched until the next MO or MK. On 2.14-ca travel and close_pos are "
                           "the close end set by hand (MK), MC is a plain move there and soft_close is 0. False "
                           "on other firmware. A warning only (user, 2026-12-08): the lab's close end "
                           "(-18209) sits at the switch's edge, so a close-band turn often latches it, and "
                           "it can fire as MO leaves the close end. Never stop on it or wait for it to clear")


class PldSequenceStatus(BaseModel):
    """The sequence pld-service runs (or ran last): RunSequence's progress."""

    name: str = ""
    state: str = Field("", description="'', running, pausing, paused, finished, failed, cancelled")
    step: int = Field(0, description="The step running, 1-based")
    steps: int = Field(0, description="Steps in the list")
    label: str = ""
    message: str = Field("", description="The last step's reply, the pause message, or why it ended")
    client: str = Field("", description="The gRPC client that started it")
    started: float = Field(0.0, description="Unix s")
    loops: str = Field("", description="Open loops, outermost first, e.g. '2/5 1/3'")
    done: int = Field(0, description="Operations done, loops multiplied out")
    total: int = 0


class PldSequenceRequest(BaseModel):
    name: str = ""
    steps: list[dict[str, object]] = Field(
        description="pld.proto SequenceStep messages in proto JSON names, e.g. "
                    "{'mask': {'position': 20, 'wait': false, 'speed_mm_s': 0.5}}, {'loop_start': 3}")
    wait: bool = False


class PldChamberState(BaseModel):
    """One poll cycle of pld-service: everything it reads off the chamber."""

    time: float = Field(0.0, description="Unix seconds when the poll cycle finished")
    backend: str = Field("", description="TWIN or HARDWARE")
    connected: bool = Field(False, description="Every port answered in the last cycle")
    controller: str = Field("", description="Client holding control; empty = nobody")
    read_only: bool = Field(
        False, description="Hardware started without --allow-operations: every operation is refused")
    valves: dict[str, bool] = Field(default_factory=dict, description="name -> open")
    pressures: PldPressures = Field(default_factory=PldPressures)
    heater: PldHeater = Field(default_factory=PldHeater)
    motion: PldMotion = Field(default_factory=PldMotion)
    laser: PldLaser = Field(default_factory=PldLaser)
    gas: PldGas = Field(default_factory=PldGas)
    sample_shutter_away: bool = Field(False, description="True = open for deposition")
    interlocks: list[str] = Field(default_factory=list, description="Active interlocks")
    excimer: PldExcimer = Field(default_factory=PldExcimer)
    pumps: dict[str, PldPump] = Field(default_factory=dict, description="TMP1, TMP20, TMP21, TMP3, DP1-DP3")
    load_lock: PldLoadLock = Field(default_factory=PldLoadLock)
    session: PldSession = Field(default_factory=PldSession)
    limits: PldLimits = Field(default_factory=PldLimits)
    rheed: PldRheed = Field(default_factory=PldRheed)
    sequence: PldSequenceStatus = Field(default_factory=PldSequenceStatus)
    bypass: PldBypass = Field(default_factory=PldBypass)
    activity: list["PldActivity"] = Field(
        default_factory=list,
        description="The newest chamber.pld operations (up to 10, oldest first), on the state stream so a "
                    "client sees one within a poll; dedupe by seq, and recent_activity for more")


class PldActivity(BaseModel):
    """One chamber.pld operation this node handled: who asked, what, and how it went."""

    seq: int = Field(0, description="Increasing per node, kept across restarts")
    time: float = Field(0.0, description="Unix seconds when it was received")
    actor: str | None = Field(
        None, description="Who asked: a Deck user's name, 'mcp:<user>' for the agent, None if the caller said nothing")
    source: str | None = Field(None, description="Which client instance sent it")
    op: str = ""
    params: dict = Field(default_factory=dict, description="The request's fields")
    running: bool = Field(False, description="Still in progress (a ramp, a move with wait)")
    ok: bool | None = Field(None, description="The service's answer; None while running")
    message: str = ""
    duration_s: float | None = None


class PldActivityQuery(BaseModel):
    limit: int = Field(50, ge=1, le=500, description="At most this many, newest last")
    since_seq: int = Field(0, ge=0, description="Only entries with a larger seq")


class PldActivityList(BaseModel):
    entries: list[PldActivity] = Field(default_factory=list)
    latest_seq: int = Field(0, description="The newest seq this node has given out")


class PldEvent(BaseModel):
    time: float = 0.0
    kind: str = Field("", description="valve_changed, move_done, interlock, laser_done, error, control, ...")
    message: str = ""
    detail: dict[str, str] = Field(default_factory=dict)


class PldEventQuery(BaseModel):
    limit: int = Field(50, ge=1, le=1000, description="At most this many, newest last")


class PldEventList(BaseModel):
    events: list[PldEvent] = Field(default_factory=list)


#: Slots that hold a target, in pld-service's `[target_names]`.
TARGET_SLOTS = ("A", "B", "C", "D", "E", "F")


class PldSetting(BaseModel):
    """One of pld-service's settings (its .ini), as the service has it in effect."""

    section: str
    key: str
    value: str = ""
    unit: str = ""
    help: str = ""
    #: Takes effect at once when set; otherwise at the next service start.
    live: bool = False
    #: A value set that waits for the next start, if any.
    pending: str = ""


class PldSettings(BaseModel):
    settings: list[PldSetting] = Field(default_factory=list)
    #: The settings file the service reads and writes.
    file: str = ""

    def target_names(self) -> dict[str, str]:
        """The material in each slot A-F (`[target_names]`); "" for an empty slot."""
        names = {s.key: s.value for s in self.settings if s.section == "target_names"}
        return {slot: names.get(slot, "") for slot in TARGET_SLOTS}


class PldReadout(BaseModel):
    """What the chamber node knows about its driver connection."""

    driver: Literal["pld", "legacy-mi"] = Field(
        "pld", description="Which driver this chamber node runs. 'legacy-mi' = --use-legacy-mi-mode, "
                           "and every pld op is refused")
    address: str = ""
    connected: bool = False
    backend: str = ""
    controller: str = ""
    holds_control: bool = Field(False, description="This node (client 'lumi-pascal') holds control")
    read_only: bool = False
    laser_control: bool | None = Field(
        None, description="excimer.control: the laser takes settings from the PLD PC (CM=2). False = the "
                          "second PC has them and every laser op is refused; None = no laser link")
    log_file: str | None = Field(None, description="The growth-log CSV this node is writing")


class PldState(PldReadout, ServerStateBase):
    # Wire state = server lifecycle (ServerStateBase) + the driver's readout.
    pass


# --- control -----------------------------------------------------------------------


class PldControlRequest(BaseModel):
    force: bool = Field(
        False, description="Take control from another client. Explicit and logged by the service; "
                           "never needed unless someone else holds it")


class PldControlReply(BaseModel):
    granted: bool
    controller: str = ""
    message: str = ""


# --- operations --------------------------------------------------------------------


class PldReply(BaseModel):
    ok: bool = Field(description="False = refused; `message` says why")
    message: str = ""


class PldValveRequest(BaseModel):
    valve: str = Field(description="Reference name, e.g. MV10, CV301")
    open: bool
    wait: bool = Field(True, description="Return once the status bit confirms")


class PldTargetRequest(BaseModel):
    target: str = Field(description="A..F or Clear")
    wait: bool = True


class PldPositionRequest(BaseModel):
    position: float = Field(description="mm for the mask and RHEED gun, degrees 0..360 for the sample")
    wait: bool = True
    # Mask1 only (SetMaskPosition), for this one move; 0 = the service's [motion] default
    # (50000 p/s, ACC/DEC 1000). The other axes refuse a nonzero value.
    speed_mm_s: float = Field(0.0, ge=0, description="Mask1 only: speed for this move, mm/s; 0 = the service default")
    accel_mm_s_per_ms: float = Field(0.0, ge=0, description="Mask1 only: ACC/DEC for this move, mm/s per ms; 0 = the service default")


class PldAxisRequest(BaseModel):
    axis: Literal["TG", "Mask1", "RHEED gun X"]
    wait: bool = True


class PldSwitchRequest(BaseModel):
    on: bool


class PldCurrentRequest(BaseModel):
    amps: float


class PldCurrentLimitsRequest(BaseModel):
    min_amps: float
    max_amps: float


class PldTemperatureRequest(BaseModel):
    celsius: float
    ramp_c_per_min: float = Field(0.0, description="0 = jump")
    wait: bool = Field(False, description="Return once within `tolerance`")
    tolerance: float = Field(0.0, description="C; 0 = the service default, 0.5 C")


class PldShutterRequest(BaseModel):
    in_front: bool = Field(description="True = in front of the sample holder (closed)")


class PldAutoMotionRequest(BaseModel):
    spin: bool = True
    twist: bool = False


#: Lumi's soft cap on the fire rate; the excimer itself does up to 100 Hz (user, 2026-11-17).
LASER_RATE_MAX_HZ = 20.0


class PldFireRequest(BaseModel):
    pulses: int = Field(ge=1)
    rate_hz: float = Field(gt=0, le=LASER_RATE_MAX_HZ,
                           description=f"At most {LASER_RATE_MAX_HZ:g} Hz, Lumi's soft cap (the excimer does 100)")
    wait: bool = True


class PldFlowRequest(BaseModel):
    mfc: int = Field(1, description="1 (MFC2 is not used in this chamber)")
    sccm: float


class PldFlowLimitsRequest(BaseModel):
    min_sccm: float
    max_sccm: float


class PldPressureRequest(BaseModel):
    torr: float
    gauge: Literal["", "IG1", "CDG10", "CDG11"] = Field("", description="Empty keeps the present choice")
    wait: bool = False
    tolerance: float = Field(0.0, description="Fraction; 0 = the service default, 0.1")


class PldPumpRequest(BaseModel):
    pump: Literal["TMP1", "TMP20", "TMP21", "TMP3", "DP1", "DP2", "DP3"]
    on: bool


class PldIonGaugeRequest(BaseModel):
    gauge: Literal["IG1", "IG3"]
    on: bool


class PldLaserOnRequest(BaseModel):
    wait: bool = Field(True, description="Return once OPMODE is ON (up to 20 s)")


class PldLaserModeRequest(BaseModel):
    mode: Literal["hv", "energy"]


class PldLaserHvRequest(BaseModel):
    kv: float


class PldRheedFilamentOnRequest(BaseModel):
    ma: float | None = Field(None, description="Filament set point, mA; None = on at the 507 mA floor, held there")


class PldRheedHvOnRequest(BaseModel):
    kv: float | None = Field(None, description="HV set point, kV; None = on at 0 kV, held there")


class PldRheedFilamentRequest(BaseModel):
    ma: float


class PldRheedHvRequest(BaseModel):
    kv: float


class PldBypassMoveRequest(BaseModel):
    wait: bool = True


class PldBypassStepsRequest(BaseModel):
    steps: int = Field(description="Full steps at the valve, 10000 per turn. bypass_move_to: absolute "
                                   "(0 = home: on 2.13 the open end, targets -travel..0; before, 250 "
                                   "steps above the close switch, 100 on 2.9+); bypass_move_by: "
                                   "relative, + toward open")
    wait: bool = True


class PldBypassSpeedRequest(BaseModel):
    rpm: float = Field(gt=0, description="Valve rpm, up to bypass.max_rpm (4)")


class PldRheedFocusRequest(BaseModel):
    ma: float


class PldRheedDeflectionRequest(BaseModel):
    x_ma: float
    y_ma: float


class PldLaserEnergyRequest(BaseModel):
    mj: float


class PldLoggingRequest(BaseModel):
    file_name: str | None = Field(None, description="CSV name in the log folder; default chamber_log_<time>.csv")
    interval_s: float = Field(1.0, gt=0, description="Seconds between rows")


PldChamberState.model_rebuild()
