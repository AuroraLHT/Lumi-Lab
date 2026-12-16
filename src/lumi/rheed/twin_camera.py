"""The RHEED camera of a twin: the simulator's pattern for the chamber's live state.

    python -m nodes.rheed --src twincam

`--src simcam` shows a still lab frame; turning the stage or the deflection there
changes nothing, so the azimuth alignment (skills/lumi-lab/procedures/
rheed-azimuth-alignment.md) cannot be rehearsed on it. This camera renders the
pattern with lumi.rheedsim from pld-service's state instead, read off the chamber
node by nodes/rheed.py (`follow_twin`):

- the stage angle turns the sample: azimuth offset = ±(raw angle - `azimuth_zero_deg`),
  the angle at which the beam runs along `azimuth` (the mounting, which the agent
  does not know), through a stage `backlash_deg`;
- a sample not quite normal to the rotation axis: incidence = `incidence_deg` +
  `tilt_deg` cos(angle - `tilt_phase_deg`), so θ and θ+180 differ;
- clips on the holder block the beam over the `clips` angle ranges;
- the deflection X/Y has an acceptance window around (`deflection_x_ma`,
  `deflection_y_ma`), and moves the pattern a little;
- the gun: dark with the filament or HV off, brighter with the emission current, the
  energy from the HV read-back; the focus blurs the pattern away from `focus_ma`.

What it leaves out: the simulator is kinematic (no Kikuchi lines, no refraction, rod
intensities only qualitative; docs/RHEED_SIMULATION.md §13), the screen and camera are
[simulation.rheed.screen]'s, and the holder is a dim band near the shadow edge.

A render takes ~0.1 s (~0.3 s at full size), far too slow for 30 fps: a thread renders
each new view once, keyed by its quantised parameters, and keeps the last few; the
camera shows the newest render it has, with fresh noise on every frame, and never
waits for one.
"""

from __future__ import annotations

import collections
import datetime
import logging
import math
import threading
import time
import uuid
from dataclasses import dataclass, field, fields
from typing import Callable, Optional

import cv2
import numpy as np

from lumi.base.camera.generic_camera import GenericCameraConfig
from lumi.base.camera.sim_camera import SimCamera
from lumi.contracts.payloads.simulation import (BeamSpec, Morphology, RenderSpec,
                                                RheedSimRequest, ScreenSpec, StructureSpec,
                                                SurfaceSpec)
from lumi.rheed.hardware import GunBeam

log = logging.getLogger(__name__)


@dataclass
class TwinScene:
    """The sample, its mounting and how the gun and holder show it: `[rheed.twincam]`.

    Angles are the stage's raw angle (the log's `Substrate` plus [motion] sample_zero):
    setting a zero turns nothing in the chamber, so it must not turn the pattern."""

    # The substrate: a structure the simulator knows (built in or saved), its surface
    # (hkl), and the in-plane [uvw] the beam runs along at `azimuth_zero_deg`.
    structure: str = "YSZ"
    normal: tuple[int, int, int] = (1, 1, 1)
    azimuth: tuple[int, int, int] = (1, -1, 0)
    azimuth_zero_deg: float = 234.4
    # Which way a rising stage angle turns the sample against the simulator's azimuth
    # offset: -1 as on the lab stage (ITO-YSZ-01: the rods' L-R falls as the angle rises).
    azimuth_sense: float = -1.0
    termination: int | str | None = None
    terrace_nm: float = 50.0
    # Incidence, and the wobble of a sample not normal to the rotation axis.
    incidence_deg: float = 1.7
    tilt_deg: float = 0.8
    tilt_phase_deg: float = 240.0
    min_incidence_deg: float = 0.2
    # Stage angle ranges [from, to] where a clip is in the beam.
    clips: tuple[tuple[float, float], ...] = ((0.0, 45.0), (180.0, 225.0))
    # Play in the stage drive: reversing moves the reading this far before the sample.
    backlash_deg: float = 0.2
    # The deflection's acceptance window (beam on the sample), a Gaussian of these
    # widths, and how far the pattern moves per mA off its centre (x, y px).
    deflection_x_ma: float = -54.0
    deflection_y_ma: float = 218.0
    deflection_sigma_x_ma: float = 3.0
    deflection_sigma_y_ma: float = 5.0
    deflection_shift_px_per_ma: tuple[float, float] = (0.5, 0.5)
    # Focus: sharpest at focus_ma, blur_px wide; each mA off adds defocus_px_per_ma,
    # up to max_blur_px (also with the focus off).
    focus_ma: float = 476.0
    blur_px: float = 1.0
    defocus_px_per_ma: float = 0.03
    max_blur_px: float = 6.0
    # The gun: energy from the HV read-back (energy_kev without one), no beam under
    # min_kv; the brightest point is peak_counts at gun_reference_ua of emission.
    energy_kev: float = 25.0
    min_kv: float = 5.0
    gun_reference_ua: float = 10.0
    peak_counts: float = 6000.0
    # The pattern's diffuse glow, relative to its brightest point (RenderSpec.background),
    # and the direct beam under the shadow edge (the lab holder blocks it).
    background: float = 0.1
    direct_beam: bool = False
    # The band at the shadow edge (holder, sample edge) whenever the gun is on, counts
    # at gun_reference_ua and its half-height in px; and the dark level.
    band_counts: float = 150.0
    band_width_px: float = 20.0
    dark_counts: float = 4.0

    @classmethod
    def from_settings(cls, cfg: dict) -> TwinScene:
        """From a `[rheed.twincam]` table: a missing key takes the default, the camera's
        own keys are skipped, and an unknown key is refused (a typo would otherwise
        quietly leave the default)."""
        names = {f.name for f in fields(cls)}
        out = {}
        for key, value in (cfg or {}).items():
            key = key.lower()
            if key in names:
                if key == "clips":
                    value = tuple(tuple(float(a) for a in c) for c in value)
                elif isinstance(value, list):
                    value = tuple(value)
                out[key] = value
            elif key not in CAMERA_KEYS:
                raise ValueError(f"[rheed.twincam] {key}: not a twincam setting")
        return cls(**out)

    def clipped(self, angle: float) -> bool:
        return any((angle - a) % 360 <= (b - a) % 360 for a, b in self.clips)

    def incidence(self, angle: float) -> float:
        inc = self.incidence_deg + self.tilt_deg * math.cos(math.radians(angle - self.tilt_phase_deg))
        return max(self.min_incidence_deg, inc)

    def view(self, state, angle: float | None, beam: GunBeam) -> View:
        """What the screen shows for a `PldChamberState` (None: nothing read yet) with
        the sample at the raw `angle`. `beam` is updated from the state's gun."""
        if state is None or angle is None:
            return View(reason="no chamber state")
        g = state.rheed
        beam.update(g)
        gun = beam.scale()
        kv = _first(g.hv_readback_kv, g.hv_set_kv)
        if gun > 0 and g.present and kv is not None and kv < self.min_kv:
            gun = 0.0
        if gun <= 0:
            return View(reason="gun off")
        energy = kv if g.present and kv is not None else self.energy_kev
        if g.present:
            # A coil switched off carries no current: the beam lands far off the sample.
            x = _first(g.x_readback_ma, g.x_set_ma) if g.x_on else 0.0
            y = _first(g.y_readback_ma, g.y_set_ma) if g.y_on else 0.0
            focus = _first(g.focus_readback_ma, g.focus_set_ma) if g.focus_on else None
        else:  # no gun on this pld-service (Lumi's stand-in): an aligned beam
            x, y, focus = self.deflection_x_ma, self.deflection_y_ma, self.focus_ma
        dx = (x if x is not None else 0.0) - self.deflection_x_ma
        dy = (y if y is not None else 0.0) - self.deflection_y_ma
        window = math.exp(-0.5 * ((dx / self.deflection_sigma_x_ma) ** 2
                                  + (dy / self.deflection_sigma_y_ma) ** 2))
        if focus is None:
            blur = self.max_blur_px
        else:
            blur = min(self.max_blur_px, math.hypot(self.blur_px,
                                                    self.defocus_px_per_ma * (focus - self.focus_ma)))
        kx, ky = self.deflection_shift_px_per_ma
        offset = (self.azimuth_sense * (angle - self.azimuth_zero_deg) + 180.0) % 360.0 - 180.0
        key = RenderKey(
            offset_deg=_q(offset, 0.1), incidence_deg=_q(self.incidence(angle), 0.05),
            energy_kev=_q(energy, 0.5), blur_px=_q(blur, 0.5),
            shift_px=(int(round(kx * dx)), int(round(ky * dy))))
        if self.clipped(angle):
            return View(gun=gun, reason="clip", key=key)
        if window < 1e-3:
            return View(gun=gun, reason="deflection", key=key)
        return View(gun=gun, diffraction=gun * window, reason="", key=key)


#: [rheed.twincam] keys that are the camera's, not the scene's.
CAMERA_KEYS = {"fps", "height", "width", "name", "idle_time", "queue_size", "exposure_time",
               "gain", "gamma", "max_intensity", "noise_read", "noise_shot", "noise_flicker",
               "render_scale", "cache_size", "poll_s"}


@dataclass(frozen=True)
class RenderKey:
    """A render's parameters, quantised: 0.1 deg of azimuth, 0.05 deg of incidence,
    0.5 keV, 0.5 px of blur, whole pixels of shift."""

    offset_deg: float
    incidence_deg: float
    energy_kev: float
    blur_px: float
    shift_px: tuple[int, int]

    @property
    def pattern(self) -> tuple[float, float, float]:
        """What the simulator is asked; blur and shift are done on its picture."""
        return self.offset_deg, self.incidence_deg, self.energy_kev


@dataclass(frozen=True)
class View:
    """What the screen shows: the gun's brightness (0 = off), the pattern's (gun x the
    deflection window; 0 = none) and which pattern."""

    gun: float = 0.0
    diffraction: float = 0.0
    #: Why there is no pattern: "gun off", "clip", "deflection", "no chamber state".
    reason: str = ""
    key: RenderKey | None = None


def _q(x: float, step: float) -> float:
    return round(round(x / step) * step, 6)


def _first(*values):
    return next((v for v in values if v is not None), None)


class Backlash:
    """The sample's angle from the drive's reading, through `width_deg` of play: the
    sample follows only once the reading has moved the play out, so one angle reached
    from below and from above leaves the sample `width_deg` apart. The twin's stage has
    none of its own; this is where the camera puts it."""

    def __init__(self, width_deg: float = 0.0) -> None:
        self.width_deg = width_deg
        self._angle: float | None = None

    def __call__(self, reading: float) -> float:
        if self._angle is None or self.width_deg <= 0:
            self._angle = reading % 360
            return self._angle
        half = self.width_deg / 2
        ahead = (reading - self._angle + 180.0) % 360.0 - 180.0
        if ahead > half:
            self._angle = (self._angle + ahead - half) % 360
        elif ahead < -half:
            self._angle = (self._angle + ahead + half) % 360
        return self._angle


class LatestState:
    """The chamber's latest state, set by the node's follow task and read per frame."""

    def __init__(self) -> None:
        self.state = None

    def update(self, state) -> None:
        self.state = state

    def __call__(self):
        return self.state


class TwinRenderer(threading.Thread):
    """Renders the views the camera asks for, one at a time, newest first.

    `image(key)` never waits: it asks for `key` and returns the newest picture it has
    (that one if done, else the last one done; None before the first). Pictures are in
    units of the pattern's brightest point, at the screen's full size. The simulator's
    output is kept for the last `cache_size` patterns; blur and shift are cheap and
    redone on a miss."""

    def __init__(self, scene: TwinScene, screen: ScreenSpec, render_scale: int = 2,
                 cache_size: int = 48, simulate: Callable | None = None) -> None:
        super().__init__(name="twincam-render", daemon=True)
        self.scene = scene
        self.screen = screen
        self.cache_size = cache_size
        h, w = screen.height_px, screen.width_px
        if render_scale < 1 or h % render_scale or w % render_scale:
            render_scale = 1
        self.render_scale = render_scale
        self._simulate = simulate
        self._patterns: collections.OrderedDict = collections.OrderedDict()
        self._latest: tuple[RenderKey, np.ndarray] | None = None
        self._wanted: RenderKey | None = None
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self.render_ms: float | None = None  # the last simulator call's

    # --- the camera's side ----------------------------------------------------------

    def image(self, key: RenderKey) -> np.ndarray | None:
        with self._cond:
            latest = self._latest
            if latest is not None and latest[0] == key:
                return latest[1]
            if self._wanted != key:
                self._wanted = key
                self._cond.notify_all()
            return latest[1] if latest is not None else None

    def wait(self, key: RenderKey, timeout: float = 10.0) -> np.ndarray | None:
        """The picture for `key`, waiting up to `timeout` s for it (tests, examples)."""
        self.image(key)
        with self._cond:
            self._cond.wait_for(lambda: self._latest is not None and self._latest[0] == key,
                                timeout)
            return self._latest[1] if self._latest is not None and self._latest[0] == key else None

    def stop(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()

    # --- the thread -----------------------------------------------------------------

    def run(self) -> None:
        while not self._stop.is_set():
            with self._cond:
                self._cond.wait_for(lambda: self._stop.is_set() or (
                    self._wanted is not None
                    and (self._latest is None or self._latest[0] != self._wanted)))
                key = self._wanted
            if self._stop.is_set():
                break
            img = self.compose(key)
            with self._cond:
                self._latest = (key, img)
                self._cond.notify_all()

    def compose(self, key: RenderKey) -> np.ndarray:
        img = self.pattern(key.pattern)
        extra = math.sqrt(max(0.0, key.blur_px ** 2 - self.scene.blur_px ** 2))
        if extra > 0.25:
            img = cv2.GaussianBlur(img, (0, 0), sigmaX=extra)
        dx, dy = key.shift_px
        if dx or dy:
            h, w = img.shape
            img = cv2.warpAffine(img, np.float32([[1, 0, dx], [0, 1, dy]]), (w, h),
                                 flags=cv2.INTER_NEAREST, borderValue=0.0)
        return img

    def pattern(self, pattern: tuple[float, float, float]) -> np.ndarray:
        img = self._patterns.get(pattern)
        if img is not None:
            self._patterns.move_to_end(pattern)
            return img
        t0 = time.perf_counter()
        try:
            img = self.render(*pattern)
        except Exception as exc:  # a scene the simulator refuses: show none, say so once
            log.warning("twincam: no pattern for %s: %s", pattern, exc)
            img = np.zeros((self.screen.height_px, self.screen.width_px), np.float32)
        self.render_ms = (time.perf_counter() - t0) * 1e3
        self._patterns[pattern] = img
        while len(self._patterns) > self.cache_size:
            self._patterns.popitem(last=False)
        return img

    def render(self, offset_deg: float, incidence_deg: float, energy_kev: float) -> np.ndarray:
        """The pattern at the screen's full size. Rendered `render_scale` times smaller
        and scaled up: the small screen's origin is placed so cv2.resize's pixel centres
        put every spot back where the full-size screen has it."""
        s, sc = self.render_scale, self.scene
        ox, oy = _origin(self.screen)
        small = self.screen.model_copy(update={
            "pixel_size_mm": self.screen.pixel_size_mm * s,
            "width_px": self.screen.width_px // s, "height_px": self.screen.height_px // s,
            "origin_x_px": (ox - (s - 1) / 2) / s, "origin_y_px": (oy - (s - 1) / 2) / s,
        })
        req = RheedSimRequest(
            structure=StructureSpec(name=sc.structure),
            surface=SurfaceSpec(normal=list(sc.normal), azimuth=list(sc.azimuth),
                                azimuth_offset_deg=offset_deg, termination=sc.termination),
            beam=BeamSpec(energy_kev=energy_kev, incidence_deg=incidence_deg),
            screen=small,
            morphology=Morphology(terrace_nm=sc.terrace_nm),
            render=RenderSpec(background=sc.background, blur_px=sc.blur_px / s,
                              direct_beam=sc.direct_beam),
        )
        simulate = self._simulate
        if simulate is None:
            from lumi.rheedsim import simulate  # gemmi: only where twincam runs
        _, img = simulate(req)
        img = np.asarray(img, np.float32)
        if s > 1:
            img = cv2.resize(img, (self.screen.width_px, self.screen.height_px),
                             interpolation=cv2.INTER_LINEAR)
        return img


def _origin(spec: ScreenSpec) -> tuple[float, float]:
    """The screen's origin (the shadow-edge centre), the simulator's default where it
    names none."""
    from lumi.rheedsim.geometry import Screen

    return Screen.resolve(spec).origin


@dataclass
class TwinCameraConfig(GenericCameraConfig):
    scene: TwinScene = field(default_factory=TwinScene)
    #: The lab camera's view of the screen ([simulation.rheed.screen]): what
    #: `rheed_spots` uses with no screen, so its rod offsets match this camera's.
    screen: ScreenSpec = field(default_factory=ScreenSpec)
    #: `() -> PldChamberState | None`, read per frame (LatestState).
    state: Optional[Callable[[], object]] = None
    #: Renders are this many times smaller than the frame, then scaled up.
    render_scale: int = 2
    cache_size: int = 48
    # As SimCamera's: gain and exposure scale the frame, then noise, then the clip.
    exposure_time: float = 60000.0
    gain: float = 200.0
    gamma: float = 1.0
    max_intensity: int = 4095
    noise_read: float = 0.0
    noise_shot: float = 0.0
    noise_flicker: float = 0.0
    #: Optional factor on the pattern (not the band), read per frame: the growth
    #: oscillations (lumi.rheed.hardware.GrowthClock.scale).
    feature_scale: Optional[Callable[[], float]] = None


class TwinCamera(SimCamera):
    """SimCamera's gain, noise and clip, on a frame rendered from the twin's state
    instead of a still source image."""

    config: TwinCameraConfig

    def on_initiate(self, config: TwinCameraConfig):
        h, w = config.screen.height_px, config.screen.width_px
        if (h, w) != tuple(config.frame_dims):
            raise ValueError(f"twincam: the screen is {w}x{h} px, the frame {config.frame_dims[1]}"
                             f"x{config.frame_dims[0]}: [simulation.rheed.screen] must match")
        self.source_img = np.zeros((h, w), np.uint16)  # SimCamera's dtype and shape
        self._base_exposure_time = config.exposure_time
        self._exposure_scale = 1
        self._base_gain = config.gain
        self._gain_scale = 1
        self._base_gamma = config.gamma
        self._gamma_scale = 1
        self.beam = GunBeam(config.scene.gun_reference_ua)
        self.stage = Backlash(config.scene.backlash_deg)
        self.view: View = View(reason="no chamber state")
        self._band = self._shadow_band(config)
        self.renderer = TwinRenderer(config.scene, config.screen, config.render_scale,
                                     config.cache_size)
        self.renderer.start()

    @staticmethod
    def _shadow_band(config: TwinCameraConfig) -> np.ndarray:
        """1 along the shadow edge, fading over band_width_px up and down and towards
        the sides."""
        h, w = config.screen.height_px, config.screen.width_px
        ox, oy = _origin(config.screen)
        sigma = config.scene.band_width_px / math.sqrt(2 * math.log(2))
        ys = np.exp(-0.5 * ((np.arange(h) - oy) / sigma) ** 2)
        xs = np.exp(-0.5 * ((np.arange(w) - ox) / (0.4 * w)) ** 2)
        return (ys[:, None] * xs[None, :]).astype(np.float32)

    def angle(self, state) -> float | None:
        """The sample's raw angle: the stage's reading plus its zero, through backlash."""
        motion = getattr(state, "motion", None)
        if motion is None or motion.sample_angle is None:
            return None
        return self.stage((motion.sample_angle + (motion.sample_zero or 0.0)) % 360)

    def frame_counts(self) -> np.ndarray:
        """This frame's picture in counts, before gain, noise and the clip."""
        cfg, sc = self.config, self.config.scene
        state = cfg.state() if cfg.state is not None else None
        view = self.view = sc.view(state, self.angle(state), self.beam)
        frame = np.full(self._band.shape, sc.dark_counts, np.float32)
        if view.gun > 0:
            frame += (sc.band_counts * view.gun) * self._band
        if view.diffraction > 0 and view.key is not None:
            img = self.renderer.image(view.key)
            if img is not None:
                level = sc.peak_counts * view.diffraction
                if cfg.feature_scale is not None:
                    level *= cfg.feature_scale()
                frame += level * img
        return frame

    def on_grab(self):
        frame_time = time.time()
        frame = self.frame_counts() * (self._exposure_scale * self._gain_scale * self._gamma_scale)
        frame = self.add_noise(frame)
        frame = frame.clip(0, self.config.max_intensity).astype(np.uint16)
        frame_header = {"time": str(frame_time), "uuid": str(uuid.uuid4()),
                        "time_stamp": str(datetime.datetime.fromtimestamp(frame_time))}
        return frame, frame_header

    def on_stop(self):
        self.renderer.stop()
