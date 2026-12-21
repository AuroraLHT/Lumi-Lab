"""The Pascal chamber node: growth log, chamber config, the chamber driver (pld-service,
or MI mode as the legacy fallback), chamber camera, fiducial markers."""

from __future__ import annotations

from .payloads.camera import CameraConfig, CameraState, ImageMeta, JpegMeta
from .payloads.chamber import (
    AllConfigs,
    ChamberConfigState,
    ChamberLogState,
    ConfigEntry,
    ConfigQuery,
    ConfigSection,
    ConfigSections,
    ListLogFiles,
    LogBatch,
    LogEntry,
    LogFileList,
    LogSeries,
    LogWindowQuery,
    MICommands,
    MIExecution,
    MIExecutionList,
    MIModeState,
    SectionQuery,
)
from .payloads.common import Ack, Empty
from .payloads.fiducial import (
    FiducialMarker,
    FiducialState,
    MarkerHistory,
    MarkerHistoryQuery,
    MarkerId,
    MarkerList,
    MarkerStatsSample,
    RoleAssignment,
    RoleMap,
    RoleQuery,
)
from .payloads.pld import (
    PldAutoMotionRequest,
    PldAxisRequest,
    PldBypassMoveRequest,
    PldBypassSpeedRequest,
    PldBypassStepsRequest,
    PldChamberState,
    PldControlReply,
    PldControlRequest,
    PldCurrentLimitsRequest,
    PldCurrentRequest,
    PldActivityList,
    PldActivityQuery,
    PldEventList,
    PldSettings,
    PldEventQuery,
    PldFireRequest,
    PldFlowLimitsRequest,
    PldFlowRequest,
    PldIonGaugeRequest,
    PldPumpRequest,
    PldLaserEnergyRequest,
    PldLaserHvRequest,
    PldRheedDeflectionRequest,
    PldRheedFilamentOnRequest,
    PldRheedFilamentRequest,
    PldRheedFocusRequest,
    PldRheedHvOnRequest,
    PldRheedHvRequest,
    PldLaserModeRequest,
    PldLaserOnRequest,
    PldLoggingRequest,
    PldPositionRequest,
    PldPressureRequest,
    PldReply,
    PldSequenceRequest,
    PldShutterRequest,
    PldState,
    PldSwitchRequest,
    PldTargetRequest,
    PldTemperatureRequest,
    PldValveRequest,
)
from .spec import Capability, Codec, EquipmentContract, Kind, Op, StreamSpec

LOG = Capability(
    name="log",
    kind=Kind.DUPLEX,
    doc="The chamber's growth log, tailed from disk.",
    state=ChamberLogState,
    ops=(
        Op("log", Empty, LogBatch, doc="Latest log rows."),
        Op("list_log_files", ListLogFiles, LogFileList,
           doc="The log files in the chamber's log folder, newest name first, with the "
               "time span each covers."),
        Op("log_window", LogWindowQuery, LogSeries,
           doc="The log over a time window, as columns, across however many files it "
               "spans -- or one named file. For charting a past growth."),
    ),
    stream=StreamSpec("log", LogEntry),
)

CONFIG = Capability(
    name="config",
    kind=Kind.RPC,
    doc="PLDconfig.ini, parsed and watched for changes.",
    state=ChamberConfigState,
    ops=(
        Op("get_all_config", Empty, AllConfigs),
        Op("get_config", ConfigQuery, ConfigEntry),
        Op("get_configs_by_section", SectionQuery, ConfigSection),
        Op("get_sections", Empty, ConfigSections),
    ),
)

MI_MODE = Capability(
    name="mi_mode",
    kind=Kind.PUBSUB,
    doc="Machine-instruction mode: submit a command script, get an immediate "
        "acknowledgement, and receive the execution result later on the update "
        "channel, correlated by commands_uuid. The one genuinely pub/sub capability. "
        "The legacy driver, through PLD Controller: live only when the chamber node runs "
        "--use-legacy-mi-mode, and refused otherwise (pld drives the chamber).",
    state=MIModeState,
    ops=(
        Op("register_commands", MICommands, MIExecution,
           doc="Queue a script. Returns immediately; completion arrives as an update."),
        Op("list_execution", Empty, MIExecutionList),
    ),
    update=StreamSpec("execution", MIExecution),
)

#: How long a caller waits on an op that can block until the chamber gets there
#: (`wait=true`). A move is well under this; a 20 C/min ramp to 800 C, a long pulse
#: train or a pressure regime switch is not, hence the longer one.
_MOVE_S = 600.0
_LONG_S = 4 * 3600.0
#: A waited set_temperature lasts as long as the ramp: 25 to 800 C at 2 C/min is 6.5 h.
#: A stuck one is ended sooner by pld-service's own stall answer, or by cancel_task.
_RAMP_S = 24 * 3600.0
#: The heater LD ops that move its current: pld-service slews 0.2 A per control cycle
#: (PLD Controller's ramp), so threshold on/off at 6-7 A takes 11-12 s on the real
#: chamber, past the client's 10 s default (ITO-YSZ-01, 2026-12-09).
_HEATER_S = 60.0


def _pld_op(name: str, request, doc: str, *, timeout_s: float | None = None) -> Op:
    return Op(name, request, PldReply, doc=doc, journal=True, timeout_s=timeout_s)


PLD = Capability(
    name="pld",
    kind=Kind.DUPLEX,
    doc="The chamber driver: pld-service, the REA control service on the PLD PC, which "
        "owns the serial ports (PLC, gauges, pyrometer, excimer) and enforces every "
        "safety rule itself. One op per service operation. Every op answers "
        "{ok, message}; ok=false is a refusal (an interlock, a limit, read-only "
        "hardware, another client holding control) with the reason in message. "
        "Operations need control, which this node takes as client 'lumi-pascal' on "
        "first use. When the node runs --use-legacy-mi-mode every op here is refused "
        "and mi_mode drives the chamber instead.",
    state=PldState,
    ops=(
        Op("chamber_state", Empty, PldChamberState,
           doc="The latest poll of the chamber: valves, pressures, heater, motion, the "
               "laser trigger train, gas and pressure control, interlocks, the excimer. "
               "`read_only` true means the service was started on hardware without "
               "--allow-operations: every operation will be refused."),
        Op("get_settings", Empty, PldSettings,
           doc="pld-service's settings as in effect (its .ini): section, key, value, unit, "
               "help, live. `target_names` A-F is the material in each carousel slot, the "
               "one source for what is loaded."),
        Op("recent_events", PldEventQuery, PldEventList,
           doc="The service's latest discrete events (valve_changed, move_done, "
               "interlock, laser_done, error, control), oldest first."),
        Op("recent_activity", PldActivityQuery, PldActivityList,
           doc="The chamber.pld operations this node handled, oldest first: who asked "
               "(actor: a Deck user's name, 'mcp:<user>' for the agent), the request, and "
               "the service's answer; running while a ramp or a waited move is under way. "
               "`since_seq` for only the newer ones. The newest 10 also ride on every "
               "state-stream message as `activity`. pld-gui and other gRPC clients do not "
               "go through this node, so they are not here: see recent_events' control events."),
        Op("acquire_control", PldControlRequest, PldControlReply, journal=True,
           doc="Take control of the chamber as 'lumi-pascal'. Operations do this "
               "themselves; call it to see who holds control, or with force=true to take "
               "it from another client (logged by the service; never the default)."),
        Op("release_control", Empty, PldControlReply, journal=True,
           doc="Hand control back, e.g. so the REA GUI can drive. Release it when a run ends."),
        _pld_op("set_valve", PldValveRequest,
                "Open or close a valve by its reference name. The service refuses an order "
                "that breaks a valve lock (ok=false, the reason in message, nothing moved): "
                "open a turbo's fore valve before its main valve and close the main valve "
                "before the fore valve (FV1 with MV10/MV11, FV20-MV20, FV21-MV21, FV3-MV3); on "
                "the load lock, close MV3 and FV3 before opening RV3, and close RV3 before "
                "opening FV3, then MV3. Closing a main valve or RV3 is never refused. While "
                "state.session.valves_locked is true (the PLC watchdog tripped), opening MV10, "
                "MV11, MV20 or MV21 is refused too.",
                timeout_s=_MOVE_S),
        _pld_op("select_target", PldTargetRequest, "Revolve the carousel to target A..F or Clear.",
                timeout_s=_MOVE_S),
        _pld_op("set_mask_position", PldPositionRequest, "Mask1 to an absolute position, mm.",
                timeout_s=_MOVE_S),
        _pld_op("set_sample_position", PldPositionRequest,
                "Sample rotation to an absolute angle, 0..360 degrees, measured from the user's zero "
                "(see zero_sample).",
                timeout_s=_MOVE_S),
        _pld_op("zero_sample", Empty,
                "Call the substrate's present angle 0 degrees; nothing moves. The sample has no "
                "homing, so after aligning it (chamber camera, RHEED) this makes 0 and 180 the same "
                "places on the sample for every later run, and a sequence's absolute sample angles "
                "reusable. Sets pld-service's [motion] sample_zero (saved in its config file; every "
                "sample angle shown and moved to is measured from it), as pld-gui's 'Set 0 here'. "
                "Refused while the sample moves. Needs pld-service at REA 0a3b850 or later."),
        _pld_op("set_rheed_gun_x", PldPositionRequest, "RHEED gun X to an absolute position, mm.",
                timeout_s=_MOVE_S),
        _pld_op("home_axis", PldAxisRequest, "Home TG, Mask1 or RHEED gun X.", timeout_s=_MOVE_S),
        _pld_op("set_target_spin", PldSwitchRequest, "Target spin on or off."),
        _pld_op("set_target_twist", PldSwitchRequest, "Target twist on or off."),
        _pld_op("set_motor_free", PldSwitchRequest, "Release (on) or engage (off) the motor holding lock."),
        _pld_op("stop_motors", Empty,
                "PLD Controller's master Motor Stop: every axis halts at once, spin and twist "
                "go off, the bypass valve stops, a pulse train in progress is stopped and a sequence in progress is "
                "cancelled. Needs no control: the stop from any client. Until reset_motors, "
                "moves, homing, spin, twist, fire_laser and bypass moves are refused ('ResetMotors first'); "
                "state.motion.motors_stopped shows it. Already stopped: ok, nothing sent."),
        _pld_op("reset_motors", Empty,
                "Undo stop_motors (needs control). Spin and twist stay off. The axes that were "
                "moving have lost their home reference (state.motion.homing_needed): home_axis "
                "them before relying on their position. Not stopped: ok, nothing sent."),
        _pld_op("bypass_home", PldBypassMoveRequest,
                "Bypass-valve stepper (positions in full steps at the valve, 10000 per turn, + toward "
                "open): find home and call it position 0. Firmware 2.13 and 2.14 home at the OPEN end, so "
                "positions below it are negative and closed is about -state.bypass.travel; firmware 2.7 "
                "to 2.11 homes at the close end (250 steps above the switch; 100 on 2.9+) with positive "
                "positions. Works unhomed. Bypass ops refuse with ok=false (not homed, out of range, no "
                "board, firmware not 2.7 to 2.11, 2.13, 2.14 or 2.14-ca, Motor Stop latched, moves disabled: "
                "state.bypass.motion_enabled false, or pressure control turning the valve by band: "
                "state.gas.bypass_band_state not empty); state.bypass shows the board. bypass_stop "
                "always works.",
                timeout_s=_MOVE_S),
        _pld_op("bypass_open_fully", PldBypassMoveRequest,
                "Bypass valve: run to the open switch, back off it and park at the open end "
                "(state.bypass.open_position, if homed). Works unhomed.",
                timeout_s=_MOVE_S),
        _pld_op("bypass_move_to", PldBypassStepsRequest,
                "Bypass valve: go to an absolute position in full steps at the valve (0 = home; on 2.13 "
                "-travel..0). Refused unless state.bypass.homed (lost on every board restart): bypass_home "
                "first. With pld-service's backlash workaround (on by default) a target against the "
                "approach direction goes via a homing at one end first (2.13: the open end, then down; "
                "before: the close end, then up), so moves_ended goes up by 2 and a waited move replies "
                "after the second end.",
                timeout_s=_MOVE_S),
        _pld_op("bypass_move_by", PldBypassStepsRequest,
                "Bypass valve: move by full steps at the valve (10000 per turn), + toward open. "
                "Works unhomed; a homed move down may go via a homing first, as bypass_move_to does.",
                timeout_s=_MOVE_S),
        _pld_op("bypass_set_speed", PldBypassSpeedRequest,
                "Bypass valve speed in valve rpm, up to state.bypass.max_rpm (4). The board forgets "
                "it on a restart (boots at 4 rpm); this node sets it again before its next bypass move."),
        _pld_op("bypass_release", Empty,
                "Bypass valve: stop at once and power the coils off (the board also does so 1 s "
                "after every move: there is no holding torque)."),
        _pld_op("bypass_stop", Empty,
                "Stop a bypass-valve move. Needs no control: the stop from any client. "
                "stop_motors stops the bypass too and latches its moves until reset_motors."),
        _pld_op("set_target_auto_motion", PldAutoMotionRequest,
                "Auto mode: the chosen motions go on with each fire_laser and off when the "
                "train ends. Service default: spin on, twist off."),
        _pld_op("set_heater_key", PldSwitchRequest, "Heater LD key (MI: Heating Laser Lock ACTIVE/LOCKED).", timeout_s=_HEATER_S),
        _pld_op("set_heater_start", PldSwitchRequest, "Heater LD start (MI: Heating Laser ON/OFF).", timeout_s=_HEATER_S),
        _pld_op("set_heater_threshold", PldSwitchRequest, "Heater LD idle threshold current (MI: Heating Laser Threshold).", timeout_s=_HEATER_S),
        _pld_op("set_heating_current", PldCurrentRequest, "Manual LD current, A. Switches the temperature PID off.", timeout_s=_HEATER_S),
        _pld_op("set_heater_current_limits", PldCurrentLimitsRequest, "Limits on the PID output current, A."),
        _pld_op("set_temperature", PldTemperatureRequest,
                "PID towards `celsius` at `ramp_c_per_min` (0 = jump); with wait, returns "
                "once within `tolerance`.", timeout_s=_RAMP_S),
        _pld_op("set_temperature_control", PldSwitchRequest,
                "on = PID holding the present temperature (or the last setpoint); off = "
                "manual at the present current.", timeout_s=_HEATER_S),
        _pld_op("set_sample_shutter", PldShutterRequest, "Sample shutter in front of the holder, or away.",
                timeout_s=_MOVE_S),
        _pld_op("fire_laser", PldFireRequest,
                "A PLC trigger train of `pulses` at `rate_hz`. The excimer makes light only "
                "when it is ON; this does not check it.", timeout_s=_LONG_S),
        _pld_op("stop_fire", Empty,
                "Stop the present pulse train now (PLD Controller's stop): pulses fired are kept, "
                "the motions the fire started go off. Needs no control. A waited fire_laser it "
                "cuts short answers ok=false, 'stopped by request: fired N of M pulses' -- an "
                "abort, never re-fired. Not firing: ok=true, nothing sent. The excimer itself "
                "is laser_off.", timeout_s=60),
        _pld_op("set_mfc_flow", PldFlowRequest, "MFC setpoint, sccm (MFC1 only in this chamber)."),
        _pld_op("set_pressure", PldPressureRequest,
                "Pressure-control setpoint, Torr. The setpoint picks the regime: low "
                "(<= 2e-4, IG1, flow table) or high (3e-3..1e-1, CDG, PID); between them and above "
                "1e-1 is refused. Switching regimes moves valves and the ion gauge first. In the high "
                "regime pld-service turns the bypass valve by band (open to 1e-2, middle to 3e-2, close "
                "to 1e-1), holding the PID on the lower setpoint while it turns: the pressure is "
                "reached once state.gas.bypass_band_state starts with 'steady'.",
                timeout_s=_LONG_S),
        _pld_op("set_pressure_control", PldSwitchRequest, "Pressure control on or off."),
        _pld_op("set_pressure_flow_limits", PldFlowLimitsRequest, "Flow limits for pressure control, sccm."),
        _pld_op("tune_pressure", PldSwitchRequest, "Relay auto-tune of the high-regime PID (off cancels)."),
        _pld_op("set_ion_gauge", PldIonGaugeRequest,
                "IG1 or IG3 filament on or off. On is refused above the guard gauge's limit "
                "(IG1: CDG10, IG3: TCG31), and a filament is switched off when it rises above."),
        _pld_op("tune_heater", PldSwitchRequest,
                "Relay auto-tune of the temperature PID at its present setpoint (needs PID on; "
                "off cancels). ~3 cycles of +-0.2 A, then the PID runs on the new gains until "
                "the service restarts. A new setpoint, manual current or an interlock ends it."),
        _pld_op("auto_vent", Empty,
                "Load-lock Auto Vent, step by step as the PLC's own sequence. Refused unless GV1 "
                "is closed, the hatch closed and the PLC's vent condition on. Progress comes as "
                "load_lock events; the vents stay open until the hatch is opened by hand."),
        _pld_op("auto_vac", Empty,
                "Load-lock Auto Vac. Refused as auto_vent, and also with DP3 off, TMP3 not at "
                "speed or MV3 already open."),
        _pld_op("cancel_load_lock", Empty, "Stop the running Auto Vent / Auto Vac. Not running: nothing sent."),
        _pld_op("set_pump", PldPumpRequest,
                "Start or stop a pump. Refused: a TMP start while its dry pump is off, a dry-pump "
                "stop while a TMP it backs runs (DP1: TMP1, TMP20; DP2: TMP21; DP3: TMP3)."),
        _pld_op("take_laser_control", Empty,
                "Take the excimer's settings port from the second PC (CM=2). Every other "
                "laser op is refused without it."),
        _pld_op("laser_on", PldLaserOnRequest, "Excimer preflight, then OPMODE=ON (about 8 s in OFF,WAIT).",
                timeout_s=60.0),
        _pld_op("laser_standby", Empty, "Excimer to STANDBY."),
        _pld_op("laser_off", Empty, "Excimer OFF."),
        _pld_op("set_laser_mode", PldLaserModeRequest, "Excimer running mode: hv (HV PGR) or energy (EGY PGR)."),
        _pld_op("set_laser_hv", PldLaserHvRequest, "Excimer HV set point, 18.5..25.5 kV (hv mode only)."),
        _pld_op("set_laser_energy", PldLaserEnergyRequest, "Excimer energy set point, 100..400 mJ."),
        _pld_op("release_laser", Empty, "Hand the excimer's settings port back to the second PC (CM=1)."),
        # The RHEED gun's controller, on pld-service's own link. Its state is state.rheed;
        # its limits are there too (hv_max_kv, filament_min_ma..y_max_ma).
        # Everything ramps: on, set points and off (the off-ops ramp down first).
        _pld_op("rheed_filament_on", PldRheedFilamentOnRequest,
                "RHEED filament on at the 507 mA floor, ramping at 30 mA/s to `ma`. Unset, it "
                "holds at the floor until set_rheed_filament. During a ramp down it "
                "cancels the ramp. Returns when the ramp starts: "
                "done when state.rheed.filament_set_ma reaches filament_target_ma."),
        _pld_op("rheed_filament_off", Empty,
                "RHEED filament off, ramped: HV down at 500 V/s and off first (it cannot stay "
                "on without the filament), then the filament down at 30 mA/s to its floor and "
                "off (pld-service's ramp; state.rheed.filament_ramping_down meanwhile). Returns "
                "when it is off, about a minute from full; the remembered set points stay. "
                "Clears filament_open.",
                timeout_s=300.0),
        _pld_op("rheed_hv_on", PldRheedHvOnRequest,
                "RHEED HV on at 0 kV, ramping at 500 V/s to `kv`. Unset, it holds at 0 until "
                "set_rheed_hv. Needs the filament on, and is refused during a filament ramp down. "
                "Returns when the ramp starts."),
        _pld_op("rheed_hv_off", Empty,
                "RHEED HV off, ramped: down to 0 kV at 500 V/s, then off (pld-service's ramp; "
                "state.rheed.hv_ramping_down meanwhile). Returns when it is off.",
                timeout_s=180.0),
        _pld_op("set_rheed_filament", PldRheedFilamentRequest,
                "RHEED filament set point, mA, ramped at 30 mA/s. Returns when the ramp starts."),
        _pld_op("set_rheed_hv", PldRheedHvRequest,
                "RHEED HV set point, kV (up to state.rheed.hv_max_kv), ramped at 500 V/s. "
                "Returns when the ramp starts."),
        _pld_op("set_rheed_focus", PldRheedFocusRequest,
                "RHEED focus current, mA, ramped by this node at 50 mA/s in 0.2 s steps (from 0 "
                "when focus is off). Returns when it is there: up to about 14 s across the range.",
                timeout_s=120.0),
        _pld_op("set_rheed_deflection", PldRheedDeflectionRequest,
                "RHEED beam deflection X and Y together, mA, ramped by this node at 20 mA/s in "
                "0.2 s steps, both arriving together. Returns when they are there.",
                timeout_s=120.0),
        _pld_op("rheed_all_off_gentle", Empty,
                "RHEED all off, ramped: HV down at 500 V/s and off, the filament down at 30 mA/s "
                "to its floor and off (state.rheed.all_ramping_down meanwhile). Focus, X and Y "
                "are left on: the beam optics stay powered. The normal way to switch the gun "
                "off. Returns when HV and filament are off, about two minutes from full; set "
                "points are kept for the next on. Needs no control, like rheed_all_off.",
                timeout_s=300.0),
        _pld_op("rheed_all_off", Empty,
                "RHEED filament, HV, focus, X and Y off at once, unramped (\"ALL OFF BRUTAL\" in "
                "pld-gui): the emergency stop, for a fault; rheed_all_off_gentle is the normal "
                "way down. Set points are kept "
                "for the next on. Needs no control, like stop_fire: the stop from any client. "
                "An interlock, an open filament or an over-current held 1 s switches filament "
                "and HV off by itself; nothing comes back on by itself."),
        _pld_op("run_sequence", PldSequenceRequest,
                "Upload a step list for pld-service to run one step at a time (REA 38ca32e): each "
                "step one operation with its usual checks and waits, plus wait_s, pause, "
                "wait_axis_idle and loop_start/loop_end. Answers 'started' at once (wait=false). "
                "While it runs every other operation from every client is refused except "
                "stop_fire, stop_motors (which cancels the run), the RHEED all-offs and pause/cancel. Progress: state.sequence and "
                "'sequence' events. The experiment node's run_sequence is the vetted way in."),
        _pld_op("pause_sequence", Empty,
                "Pause the running sequence, from any client: a wait stops counting, a waited fire "
                "stops its train (resume fires the pulses left), any other step finishes first "
                "('pausing', then 'paused'). While paused the controller may operate as usual."),
        _pld_op("resume_sequence", Empty, "Carry on a paused sequence (also ends a `pause` step). Needs control."),
        _pld_op("cancel_sequence", Empty,
                "End the sequence now, from any client: a fire train is stopped; a move or ramp "
                "under way carries on; nothing is undone."),
        Op("start_logging", PldLoggingRequest, PldReply, journal=True,
           doc="Start a new growth-log CSV in the chamber's log folder, one row every "
               "interval_s, written by this node from the service's state (PLD "
               "Controller's columns). `message` is the file's path."),
        Op("stop_logging", Empty, PldReply, journal=True,
           doc="Close the growth-log CSV. Nothing is logged until start_logging."),
    ),
    stream=StreamSpec("state", PldChamberState,
                      doc="Every poll of the chamber, as chamber_state returns it: 2 Hz by "
                          "default (`[pascal.pld] state_rate_hz`)."),
)

CAMERA = Capability(
    name="camera",
    kind=Kind.DUPLEX,
    doc="Chamber-facing webcam. Shares the RHEED camera's ops -- which is why there "
        "is one camera handler and one generated camera client, not two -- but "
        "streams MJPEG rather than raw arrays.",
    state=CameraState,
    ops=(
        # Lossless, and deliberately so: this is the op to call when the pixels are
        # the point (a saved still, a measurement). The *stream* is for looking at.
        Op("image", Empty, ImageMeta, response_codec=Codec.NPY),
        Op("get_camera_config", Empty, CameraConfig),
        Op("update_camera_config", CameraConfig, Ack),
    ),
    # MJPEG, not raw arrays. At 640x480x3 and 25fps the NPY stream was ~23 MB/s per
    # subscriber, which saturated the websocket bridge and cost the browser a full
    # decode-and-widen on the main thread for every frame.
    #
    # JPEG rather than H.264 (which is what rheed.video does) because every stage of
    # this pipeline drops frames on purpose -- the camera's fan-out queues, the
    # bridge's per-subscription prefetch, and the frontend's keep-only-the-newest
    # buffer. Dropping an independent JPEG costs one frame; dropping an H.264
    # fragment corrupts playback until the next keyframe, and dropping an init
    # segment means the player never starts at all. It also keeps a subscriber
    # stateless (no init segment to fetch first, so late joiners just work), keeps
    # each frame's uuid/time_stamp aligned 1:1 with its pixels, and has no muxer
    # timeline to desynchronise -- the exact failure that killed the RHEED encoder
    # thread with a non-monotonic DTS.
    stream=StreamSpec("frame", JpegMeta, codec=Codec.RAW),
)

FIDUCIAL = Capability(
    name="fiducial",
    kind=Kind.DUPLEX,
    doc="Fiducial markers -- crosses, rectangles, polygons -- the operator sets on the "
        "chamber webcam image, and the intensity statistics (mean, min, max, std) of the "
        "pixels under each one. Geometry is in camera-frame pixels, the same space the "
        "`camera` stream is encoded in, so a frontend draws it straight over the feed. "
        "The statistics are for calibration: a marker's intensity trace dips as the mask "
        "edge crosses it, which locates the mask.",
    state=FiducialState,
    ops=(
        Op("list_markers", Empty, MarkerList,
           doc="Every marker, with the frame size they were drawn against."),
        Op("set_marker", FiducialMarker, Ack,
           doc="Add a marker, or replace the one with this id. Persisted across restarts."),
        Op("remove_marker", MarkerId, Ack),
        Op("marker_stats", Empty, MarkerStatsSample,
           doc="Statistics of every marker on the latest frame."),
        Op("marker_history", MarkerHistoryQuery, MarkerHistory,
           doc="One marker's retained intensity trace, oldest first."),
        Op("set_role", RoleAssignment, Ack,
           doc="Name a marker for a purpose (e.g. role='mask-center'), so an "
               "automated step can look it up by what it is for. Replaces whatever "
               "marker the role previously pointed at."),
        Op("remove_role", RoleQuery, Ack),
        Op("list_roles", Empty, RoleMap,
           doc="Every role -> marker_id assignment, plus `known`: the predefined "
               "roles, to offer as choices when tagging. Those with `required` are ones an "
               "automated step cannot run without."),
    ),
    stream=StreamSpec("stats", MarkerStatsSample),
)

CHAMBER = EquipmentContract(
    name="chamber",
    exchange="CHAMBER",
    version="2.0",
    capabilities=(LOG, CONFIG, PLD, MI_MODE, CAMERA, FIDUCIAL),
)
