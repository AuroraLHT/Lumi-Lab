"""Building the chamber node's worker threads.

Lifted out of nodes/pascal.py, where the same three-way `if args.src == ...` branching
was written out inline for the log reader, the config reader, the MI server and the
camera.

Three sources now:

  path  the real chamber -- a PASCAL-written log file and MI folder on disk
  sim   the state-model simulator in `lumi.pascal.sim`
  test  replay of a recorded log, with an MI backend that ignores the script

`test` is kept for reproducing a specific recorded session. It is not a substitute for
`sim`: the recorded session is an idle chamber, so nothing that drives the chamber can
be exercised against it (see `lumi.pascal.sim.__init__`).
"""

from __future__ import annotations

import io
import logging
import time
from pathlib import Path

from lumi.base.camera.fiducials import FiducialStatsConfig, FiducialStatsWorker, FiducialStore
from lumi.base.camera.jpeg_stream import JpegEncoder, JpegEncoderConfig
from lumi.base.camera.sim_camera import SimCamera, SimCameraConfig
from lumi.base.camera.web_camera import WebCamera, WebCameraConfig
from lumi.config import settings
from lumi.pascal.config_reader import ConfigParser, ConfigReader, ConfigReaderConfig
from lumi.pascal.log_reader import (
    LogReader,
    LogReaderConfig,
    TestLogReader,
    TestLogReaderConfig,
)
from lumi.pascal.mi_mode import MIModeBackendSimulator, MIModeServer, MIModeServerConfig
from lumi.pascal.sim import ChamberSimConfig, build_chamber_sim
from lumi.pascal.sim.model import DEFAULT_TARGET_ANGLES, ChamberModel
from lumi.pascal.sim.scene import ChamberSceneRenderer, HolderGeometry, MaskGeometry
from lumi.path import PROJECT_ROOT

log = logging.getLogger(__name__)

ASSETS = PROJECT_ROOT / "src" / "lumi" / "pascal" / "assets"


def _resolve(path: str | Path) -> Path:
    path = Path(path)
    return path if path.is_absolute() else PROJECT_ROOT / path


def sim_log_dir(override: str | None = None) -> Path:
    """The *directory* the simulated controller writes its log into.

    A directory rather than a file because that is what `LogReader` watches: the real
    PASCAL starts a new file per session and the reader is told about it by a watchdog
    event, so pointing the simulator at a folder exercises the same discovery path.
    """
    return _resolve(override or settings.pascal.sim.log_dir)


def sim_mi_folder(override: str | None = None) -> Path:
    return _resolve(override or settings.pascal.sim.mi_folder)


def build_log_reader(src: str, log_path: str | None):
    if src == "path":
        if not log_path or not Path(log_path).exists():
            raise FileNotFoundError(f"chamber log not found: {log_path}")
        cfg = settings.pascal.log_reader
        return LogReader(
            config=LogReaderConfig(
                queue_size=cfg.queue_size, idle_time=cfg.idle_time, log_path=log_path
            ),
            name=cfg.name,
            daemon=True,
        )

    if src == "sim":
        cfg = settings.pascal.log_reader
        folder = sim_log_dir(log_path)
        # The watchdog observer refuses to schedule a path that does not exist, and it
        # is scheduled when the thread starts -- so create the folder now, not later.
        folder.mkdir(parents=True, exist_ok=True)
        return LogReader(
            config=LogReaderConfig(
                queue_size=cfg.queue_size, idle_time=cfg.idle_time, log_path=str(folder)
            ),
            name="sim_log_reader",
            daemon=True,
        )

    cfg = settings.pascal.log_reader.test
    return TestLogReader(
        config=TestLogReaderConfig(
            queue_size=cfg.queue_size,
            idle_time=cfg.idle_time,
            publish_interval=cfg.publish_interval,
            log_path=ASSETS / cfg.log_file,
        ),
        name="test_log_reader",
        daemon=True,
    )


def build_config_reader(src: str):
    # Anything that is not the real chamber reads the bundled INI. This used to test
    # `src == "test"`, which silently sent `--src sim` at the Windows PLDconfig path.
    cfg = settings.pascal.config_reader if src == "path" else settings.pascal.config_reader.test
    return ConfigReader(
        config=ConfigReaderConfig(idle_time=cfg.idle_time, config_path=cfg.config_path),
        name=cfg.name,
        daemon=True,
    )


def _mi_config(mi_folder: str | Path) -> MIModeServerConfig:
    cfg = settings.pascal.mi_mode_server
    return MIModeServerConfig(
        queue_size=cfg.queue_size,
        idle_time=cfg.idle_time,
        mi_folder=str(mi_folder),
        assist_file_name=cfg.assist_file_name,
    )


def build_mi_mode(src: str, mi_folder: str | None):
    """Returns (mi_server, simulator_or_None). `sim` builds its backend in
    `build_simulated_chamber` instead, because it shares the chamber model."""
    cfg = settings.pascal.mi_mode_server

    if src == "path":
        if not mi_folder:
            raise ValueError("--mi is required when --src=path")
        return MIModeServer(config=_mi_config(mi_folder), name=cfg.name, daemon=True), None

    folder = ASSETS / "mi_mode"
    folder.mkdir(parents=True, exist_ok=True)
    log.info("simulating MI mode in %s", folder)
    config = _mi_config(folder)
    return (
        MIModeServer(config=config, name=cfg.name, daemon=True),
        MIModeBackendSimulator(config),
    )


def target_angles_from_config(config_path: str | Path) -> tuple[dict[str, float], dict[str, int]]:
    """Read the carousel geometry out of PLDconfig.ini.

    `settings.experiment.target_mapper` maps a slot letter to a `TG<n>name` field, so
    slot n is `TG<n>angle`. Taking the angles from the same INI the config capability
    serves keeps `Select Target C` and `get_target_name_by_id("C")` talking about the
    same target instead of two independent guesses.
    """
    angles = dict(DEFAULT_TARGET_ANGLES)
    numbers: dict[str, int] = {}
    try:
        with _resolve(config_path).open() as handle:
            parsed = ConfigParser(io.StringIO(handle.read())).get_configs_by_section("TGsettings")
    except (OSError, KeyError):
        log.warning("could not read [TGsettings] from %s; using the built-in angles", config_path)
        return angles, {}

    for slot, field in settings.experiment.target_mapper.items():
        # "TG3name" -> 3. The log's `TG No.` counts from 0, so slot C is 2.
        index = int(str(field).removeprefix("TG").removesuffix("name"))
        numbers[slot] = index - 1
        angle = parsed.get(f"TG{index}angle")
        if angle is not None:
            angles[slot] = float(angle)
    return angles, numbers


_OLD_HEATER_KEYS = ("current_at_temperature_min", "current_at_temperature_max", "temperature_min", "temperature_max")


def _check_heater_settings(cfg) -> None:
    """Refuse a `[pascal.sim]` from before the heater became a table of points.

    settings.toml is machine-local, so a checkout elsewhere keeps the old two-point
    keys after a pull. Say what to change rather than fail on a missing key.
    """
    missing = [key for key in ("ld_min", "heater_calibration", "current_max") if cfg.get(key) is None]
    stale = [key for key in _OLD_HEATER_KEYS if cfg.get(key) is not None]
    if missing or stale:
        problems = []
        if missing:
            problems.append(f"missing {', '.join(missing)}")
        if stale:
            problems.append(f"no longer used: {', '.join(stale)}")
        raise RuntimeError(
            f"cfg/settings.toml [pascal.sim] has the old heater calibration ({'; '.join(problems)}). "
            "Copy the heater block (ld_min, heater_calibration, current_max) from "
            "cfg/settings.example.toml into it and delete the old keys."
        )


def sim_model_config() -> ChamberSimConfig:
    """The chamber simulator's parameters from `[pascal.sim]`: the measured heater and
    pressure calibrations, the axis speeds, and the target layout of the bundled INI."""
    cfg = settings.pascal.sim
    angles, numbers = target_angles_from_config(settings.pascal.config_reader.test.config_path)
    _check_heater_settings(cfg)
    sim_config = ChamberSimConfig(
        target_angles=angles,
        missed_pulse_rate=float(cfg.missed_pulse_rate),
        temperature_noise=float(cfg.temperature_noise),
        # The measured calibration. Overridable because it is a measurement.
        ld_min=float(cfg.ld_min),
        heater_calibration=tuple((float(i), float(t)) for i, t in cfg.heater_calibration),
        current_max=float(cfg.current_max),
        flow_at_pressure_min=float(cfg.flow_at_pressure_min),
        flow_at_pressure_max=float(cfg.flow_at_pressure_max),
        pressure_at_flow_min=float(cfg.pressure_at_flow_min),
        pressure_at_flow_max=float(cfg.pressure_at_flow_max),
        # Measured axis speeds, likewise.
        target_rotation_speed=float(cfg.target_rotation_speed),
        sample_rotation_speed=float(cfg.sample_rotation_speed),
        sample_spin_speed=float(cfg.sample_spin_speed),
        mask_speed=float(cfg.mask_speed),
        rheed_gun_speed=float(cfg.rheed_gun_speed),
        shutter_travel_time=float(cfg.shutter_travel_time),
        gate_travel_time=float(cfg.gate_travel_time),
        pressure_tau=float(cfg.pressure_tau),
    )
    if numbers:
        sim_config.target_numbers = numbers
    return sim_config


def build_simulated_chamber(log_path: str | None, mi_folder: str | None, time_scale: float = 1.0):
    """The `--src sim --use-legacy-mi-mode` bundle: one model, the log writer, and the
    MI backend.

    Returns `(model, log_writer, mi_server, mi_backend)`. The log *reader* is built
    separately by `build_log_reader("sim", ...)` -- it is the production reader tailing
    what the writer produces, and knows nothing about the simulator.
    """
    cfg = settings.pascal.sim
    folder = sim_mi_folder(mi_folder)
    folder.mkdir(parents=True, exist_ok=True)
    sim_config = sim_model_config()

    mi_config = _mi_config(folder)
    model, writer, backend = build_chamber_sim(
        sim_log_dir(log_path),
        mi_config,
        sim_config=sim_config,
        time_scale=time_scale,
        log_interval=float(cfg.log_interval),
        tick_interval=float(cfg.tick_interval),
        command_timeout=float(cfg.command_timeout),
    )
    mi_server = MIModeServer(
        config=mi_config, name=settings.pascal.mi_mode_server.name, daemon=True
    )
    log.info(
        "simulated chamber: log -> %s, MI -> %s, time scale %gx",
        sim_log_dir(log_path), folder, time_scale,
    )
    return model, writer, mi_server, backend


def build_scene_renderer(model: ChamberModel) -> ChamberSceneRenderer:
    """The sim camera's per-frame overlay: the sample rotating with `Substrate`, the
    slit mask sliding with `Mask1`. `.get(..., default)` throughout, so a
    settings.toml predating `[pascal.simcam.holder]`/`[pascal.simcam.mask]` still
    starts -- with geometry tuned to the bundled `YSZ.bmp`, see `lumi.pascal.sim.scene`.
    """
    holder = HolderGeometry(
        center_x=float(settings.get("pascal.simcam.holder.center_x", 293.0)),
        center_y=float(settings.get("pascal.simcam.holder.center_y", 225.0)),
        inner_circle_diameter=float(
            settings.get("pascal.simcam.holder.inner_circle_diameter", 240.0)
        ),
        edge_angle=float(settings.get("pascal.simcam.holder.edge_angle", -39.0)),
    )
    mask = MaskGeometry(
        center_position_mm=float(settings.get("pascal.simcam.mask.center_position_mm", 96.0)),
        hidden_position_mm=float(settings.get("pascal.simcam.mask.hidden_position_mm", 50.0)),
        direction=float(settings.get("pascal.simcam.mask.direction", 1.0)),
        arm_length=float(settings.get("pascal.simcam.mask.arm_length", 500.0)),
        color=float(settings.get("pascal.simcam.mask.color", 100.0)),
        alpha=float(settings.get("pascal.simcam.mask.alpha", 1.0)),
    )
    return ChamberSceneRenderer(model, holder, mask)


class PldSceneSource:
    """The sim camera's scene from pld-service's live state, for `--camera sim` against
    a pld-service twin: the overlay reads `Substrate` and `Mask1` off `snapshot()`, as
    it does off the simulator's ChamberModel. Without it the twin's sim camera showed a
    still image, so nothing on it moved with the mask and auto_align_center_mask could
    find no slit (HZO twin dry run, 2026-11-20).

    The sample is drawn at the raw angle, the one shown plus [motion] sample_zero: setting
    a zero moves nothing in the chamber, so it must not turn the picture either. The zero
    is read from the service's settings at most every `ZERO_EVERY_S`, so a "Set 0 here"
    from pld-gui shows within that."""

    ZERO_EVERY_S = 2.0

    def __init__(self, state_monitor, client=None) -> None:
        self.state_monitor = state_monitor
        self.client = client
        self._zero = 0.0
        self._zero_read = float("-inf")

    def _sample_zero(self) -> float:
        now = time.monotonic()
        if self.client is not None and now - self._zero_read >= self.ZERO_EVERY_S:
            self._zero_read = now
            try:
                reply = self.client.settings(timeout=1.0)
                self._zero = next((float(s.value) for s in reply.settings
                                   if (s.section, s.key) == ("motion", "sample_zero")), 0.0)
            except Exception:  # unreachable for now: keep the last zero
                pass
        return self._zero

    def snapshot(self) -> dict:
        from lumi.pascal.pld.columns import values_from_state  # no grpc in columns

        latest = self.state_monitor.latest
        if latest is None:
            return {}
        values = values_from_state(latest)
        values["Substrate"] = (values["Substrate"] + self._sample_zero()) % 360
        return values


def build_camera(src: str, model: ChamberModel | None = None, kind: str | None = None):
    """The chamber's own webcam. Returns (camera, height, width).

    `kind` is "webcam" or "sim"; None picks the webcam for `path` and the simulated
    camera otherwise. "sim" with `path` is for a pld-service twin on a PC with no webcam.

    `model` is the live chamber model from `build_simulated_chamber` for `--src sim`,
    or a `PldSceneSource` for a pld-service twin; it drives the rotation/mask overlay
    (see `build_scene_renderer`). Without it the sim camera shows the plain asset.
    """
    if (kind or ("webcam" if src == "path" else "sim")) == "webcam":
        cfg = settings.pascal.webcam
        camera = WebCamera(
            config=WebCameraConfig(
                fps=cfg.fps,
                queue_size=cfg.queue_size,
                idle_time=cfg.idle_time,
                frame_dims=(cfg.height, cfg.width),
                device=cfg.device,
            ),
            name=cfg.name,
            daemon=True,
        )
        return camera, cfg.height, cfg.width

    cfg = settings.pascal.simcam
    source = Path(cfg.source)
    if not source.is_absolute():
        source = PROJECT_ROOT / source
    camera = SimCamera(
        config=SimCameraConfig(
            frame_dims=(cfg.height, cfg.width),
            source=str(source),  # str, not Path: SimCamera does source.endswith(".npy")
            fps=cfg.fps,
            queue_size=cfg.queue_size,
            idle_time=cfg.idle_time,
            is_base_oscillation=cfg.is_base_oscillation,
            base_oscillation_frequency=cfg.base_oscillation_frequency,
            base_oscillation_amplitude=cfg.base_oscillation_amplitude,
            is_feature_oscillation=cfg.is_feature_oscillation,
            feature_bbox=cfg.feature_bbox,
            feature_oscillation_frequency=cfg.feature_oscillation_frequency,
            feature_oscillation_amplitude=cfg.feature_oscillation_amplitude,
            exposure_time=cfg.exposure_time,
            gain=cfg.gain,
            gamma=cfg.gamma,
            max_intensity=cfg.max_intensity,
            frame_transform=build_scene_renderer(model).render if model is not None else None,
            noise_read=float(cfg.get("noise_read", 0.0) or 0.0),
            noise_shot=float(cfg.get("noise_shot", 0.0) or 0.0),
            noise_flicker=float(cfg.get("noise_flicker", 0.0) or 0.0),
        ),
        name=cfg.name,
        daemon=True,
    )
    return camera, cfg.height, cfg.width


def build_jpeg_encoder(camera, camera_queue) -> JpegEncoder:
    """The chamber camera's live stream encoder. See CHAMBER's camera capability."""
    cfg = settings.pascal.jpeg_encoder
    return JpegEncoder(
        camera=camera,
        camera_queue=camera_queue,
        config=JpegEncoderConfig(
            quality=cfg.quality,
            queue_size=cfg.queue_size,
            idle_time=cfg.idle_time,
            max_intensity=cfg.max_intensity,
        ),
        name=cfg.name,
        daemon=True,
    )


def build_fiducials(camera_queue, store_path: str | None = None, simulated: bool = False):
    """The chamber camera's fiducial markers. Returns (store, stats_worker).

    A simulated camera keeps its own file (`sim_store_path`): a marker drawn on the
    twin's image means nothing on the real webcam's, and a production start must not
    pick one up (DRY-FULL-02's mask-center was drawn on the twin).

    `.get(..., default)` rather than attribute access, so a machine-local settings.toml
    that predates this section keeps working.
    """
    if store_path is None:
        store_path = (settings.get("pascal.fiducials.sim_store_path", "cfg/chamber_fiducials.sim.json")
                      if simulated else settings.get("pascal.fiducials.store_path", "cfg/chamber_fiducials.json"))
    path = _resolve(store_path)
    log.info("chamber fiducial markers: %s (%s camera)", path, "simulated" if simulated else "real")
    store = FiducialStore(path)
    worker = FiducialStatsWorker(
        store,
        camera_queue,
        config=FiducialStatsConfig(
            queue_size=int(settings.get("pascal.fiducials.queue_size", 4)),
            history=int(settings.get("pascal.fiducials.history", 5000)),
            idle_time=float(settings.get("pascal.fiducials.idle_time", 0.1)),
        ),
        name="Fiducial Stats",
        daemon=True,
    )
    return store, worker


# --- the pld-service driver --------------------------------------------------------


def build_sim_pld_service(time_scale: float = 1.0):
    """`--src sim`/`test` under the pld driver: the chamber simulator behind a stand-in
    pld-service on an ephemeral loopback port. Returns `(model, service)`; connect a
    PldClient to `service.address`."""
    from lumi.pascal.pld.sim_service import SimPldService

    cfg = settings.pascal.sim
    model = ChamberModel(sim_model_config())
    service = SimPldService(
        model, time_scale=time_scale, tick_interval=float(cfg.tick_interval),
        command_timeout=float(cfg.command_timeout),
    )
    return model, service


def build_pld_driver(address: str, log_dir: str | Path | None):
    """The pld driver's pieces against a pld-service at `address`: the gRPC client, the
    state and event monitors, the growth-log writer (into `log_dir`, which the log
    reader watches; None for --src test, whose log is a replay), and the handler.

    Returns `(handler, workers)`; the workers are threads for `node.thread`.
    """
    from lumi.pascal.pld.activity import ActivityLog
    from lumi.pascal.pld.client import PldClient
    from lumi.pascal.pld.handler import PldHandler
    from lumi.pascal.pld.monitor import GrowthLog, PldEventMonitor, PldStateMonitor

    cfg = settings.pascal.get("pld", {})
    interval = float(cfg.get("log_interval", 1.0))
    client = PldClient(address, client=str(cfg.get("client", "lumi-pascal")))
    growth_log = GrowthLog(log_dir if log_dir is not None else PROJECT_ROOT / "run" / "pld_unused_log")
    if log_dir is not None:
        # PLD Controller is not running under this driver, so nothing else writes the
        # log every consumer reads. Start one now rather than waiting for a
        # start_logging: the experiment node reads its every reading from it.
        growth_log.start()
    state_monitor = PldStateMonitor(client, growth_log, interval_s=interval,
                                    rate_hz=float(cfg.get("state_rate_hz", 2.0)))
    event_monitor = PldEventMonitor(client)
    # Who did what through chamber.pld, kept on this PC across restarts: beside the
    # growth logs by default (the log archive lists only *.csv), in memory only for
    # --src test.
    path = cfg.get("activity_log") or (Path(log_dir) / "lumi_pld_activity.jsonl" if log_dir is not None else None)
    activity = ActivityLog(_resolve(path) if path is not None else None)
    handler = PldHandler(client, state_monitor, event_monitor, growth_log, activity)
    if client.wait_ready(timeout=float(cfg.get("connect_timeout", 5.0))):
        log.info("pld-service at %s is up", address)
    else:
        # Not fatal: the monitors keep retrying, and `chamber.pld` reports connected=false
        # until it answers. The service may simply be started after the node.
        log.warning("pld-service at %s is not answering yet; will keep trying", address)
    return handler, [state_monitor, event_monitor]
