"""The twin's RHEED camera: the simulator's pattern for the chamber's state, as the
azimuth alignment needs it -- clips, the deflection window, the θ / θ+180 incidence,
rod offsets that match `rheed_spots`, the gun -- and a camera that never waits for a
render.

T0: no broker. The pattern tests run the real simulator (gemmi) at half size, a few
renders; the rest stub it.
"""

from __future__ import annotations

import math
import time

import numpy as np
import pytest

from lumi.contracts.payloads.pld import PldChamberState, PldMotion, PldRheed
from lumi.contracts.payloads.simulation import ScreenSpec
from lumi.rheed.hardware import GunBeam
from lumi.rheed.twin_camera import (Backlash, LatestState, TwinCamera, TwinCameraConfig,
                                    TwinRenderer, TwinScene)

#: The lab camera's screen ([simulation.rheed.screen]).
SCREEN = ScreenSpec(camera_length_mm=428.8, pixel_size_mm=0.1, width_px=720, height_px=540,
                    origin_x_px=375.0, origin_y_px=130.0, flip_y=True)
PX_PER_RAD = 4288.0


def state(angle: float = 234.4, *, x: float = -54.0, y: float = 218.0, ua: float | None = 10.0,
          filament: bool = True, hv: bool = True, kv: float = 25.0, focus: float = 476.0,
          zero: float = 0.0) -> PldChamberState:
    return PldChamberState(
        motion=PldMotion(sample_angle=angle, sample_zero=zero),
        rheed=PldRheed(present=True, link_ok=True, filament_on=filament, hv_on=hv,
                       hv_readback_kv=kv, emission_ua=ua, focus_on=True,
                       focus_readback_ma=focus, x_on=True, x_readback_ma=x, y_on=True,
                       y_readback_ma=y))


def spot_frame(req):
    """A stand-in for the simulator: one spot, peak 1, 30 px under the origin at full size."""
    s = req.screen
    yy, xx = np.mgrid[:s.height_px, :s.width_px]
    img = np.exp(-0.5 * (((xx - s.origin_x_px) / 3) ** 2 + ((yy - s.origin_y_px - 15) / 3) ** 2))
    return None, (img / img.max()).astype(np.float32)


def camera(scene: TwinScene | None = None, simulate=spot_frame, **kw) -> tuple[TwinCamera, LatestState]:
    box = LatestState()
    cam = TwinCamera(TwinCameraConfig(fps=30, idle_time=0.0, queue_size=1, frame_dims=(540, 720),
                                      scene=scene or TwinScene(backlash_deg=0.0), screen=SCREEN,
                                      state=box, **kw), name="twin-test")
    cam.renderer._simulate = simulate
    return cam, box


def settle(cam: TwinCamera) -> np.ndarray:
    """A frame once the present view's render is in."""
    cam.frame_counts()
    if cam.view.key is not None and cam.view.diffraction > 0:
        assert cam.renderer.wait(cam.view.key, timeout=30) is not None
    frame, header = cam.on_grab()
    assert set(header) == {"time", "uuid", "time_stamp"}
    return frame


# --- the scene ------------------------------------------------------------------------


def test_the_stage_angle_turns_the_sample_from_the_mounting():
    scene, beam = TwinScene(), GunBeam(10.0)
    assert scene.view(state(), 234.4, beam).key.offset_deg == 0.0
    assert scene.view(state(), 239.4, beam).key.offset_deg == -5.0  # as the lab stage turns
    assert scene.view(state(), 54.4, beam).key.offset_deg == -180.0
    assert scene.view(state(), 230.0, beam).key.offset_deg == 4.4
    assert TwinScene(azimuth_sense=1.0).view(state(), 239.4, beam).key.offset_deg == 5.0


def test_theta_and_theta_plus_180_see_different_incidence():
    scene = TwinScene()  # base 1.7, tilt 0.8 at 240: the lab's 0.65 / 2.5
    assert scene.incidence(60.0) == pytest.approx(0.9)
    assert scene.incidence(240.0) == pytest.approx(2.5)
    assert TwinScene(tilt_deg=3.0).incidence(60.0) == 0.2  # never at or under the surface


def test_the_clips_and_the_deflection_window():
    scene, beam = TwinScene(), GunBeam(10.0)
    assert [scene.view(state(a), a, beam).reason for a in (0.0, 30.0, 45.0, 200.0)] == ["clip"] * 4
    assert [scene.view(state(a), a, beam).reason for a in (46.0, 120.0, 234.4, 359.0)] == [""] * 4
    assert scene.view(state(y=218 + 15), 234.4, beam).diffraction < 0.02  # Y: gone at 15 mA
    assert scene.view(state(x=-80), 234.4, beam).reason == "deflection"
    lab = scene.view(state(x=-61, y=223), 234.4, beam).diffraction
    best = scene.view(state(), 234.4, beam).diffraction
    assert 0.01 < lab / best < 0.1  # the lab's start values: dim, but there
    assert scene.view(state(x=-51), 234.4, beam).key.shift_px == (2, 0)


def test_the_gun_and_the_focus():
    scene, beam = TwinScene(), GunBeam(10.0)
    assert scene.view(state(filament=False), 234.4, beam).reason == "gun off"
    assert scene.view(state(hv=False), 234.4, beam).reason == "gun off"
    assert scene.view(state(kv=2.0), 234.4, beam).reason == "gun off"
    assert scene.view(state(ua=5.0), 234.4, beam).diffraction == pytest.approx(0.5)
    assert scene.view(state(kv=20.2), 234.4, beam).key.energy_kev == 20.0
    assert scene.view(state(), 234.4, beam).key.blur_px == 1.0
    assert scene.view(state(focus=376.0), 234.4, beam).key.blur_px == 3.0
    assert scene.view(None, None, beam).reason == "no chamber state"


def test_settings_are_checked():
    scene = TwinScene.from_settings({"Structure": "SrTiO3", "normal": [0, 0, 1],
                                     "clips": [[10, 20]], "fps": 30})
    assert (scene.structure, scene.normal, scene.clips) == ("SrTiO3", (0, 0, 1), ((10.0, 20.0),))
    with pytest.raises(ValueError, match="azimuth_zero"):
        TwinScene.from_settings({"azimuth_zero": 10})


def test_backlash_lands_one_angle_differently_from_either_side():
    play = Backlash(0.4)
    assert play(10.0) == 10.0
    for a in (10.2, 10.6, 11.0):
        from_below = play(a)
    assert from_below == pytest.approx(10.8)
    assert play(10.9) == pytest.approx(10.8)  # reversing takes up the play first
    for a in (12.0, 11.4, 11.0):
        from_above = play(a)
    assert from_above == pytest.approx(11.2)
    assert Backlash(0.4)(359.9) == pytest.approx(359.9)
    wrap = Backlash(0.4)
    wrap(359.9)
    assert wrap(0.5) == pytest.approx(0.3)  # across 0 the short way


def test_the_angle_is_the_raw_one():
    cam, _ = camera()
    try:
        assert cam.angle(state(100.0, zero=150.0)) == 250.0
        assert cam.angle(PldChamberState()) is None
    finally:
        cam.on_stop()


# --- the camera -----------------------------------------------------------------------


def test_dark_with_the_gun_off_and_brighter_with_the_emission():
    cam, box = camera()
    try:
        box.update(state(filament=False))
        frame = settle(cam)
        assert frame.max() == cam.config.scene.dark_counts  # no noise configured
        box.update(state(ua=2.0))
        dim = settle(cam).astype(float)
        box.update(state(ua=4.0))
        bright = settle(cam).astype(float)
        # the spot at (375, 160): 6000 counts x 0.2 and x 0.4, over band and dark
        assert dim[160, 375] == pytest.approx(4 + 150 * 0.2 * math.exp(-0.5 * (30 / 17) ** 2)
                                             + 1200, rel=0.02)
        assert bright[160, 375] - dim[160, 375] == pytest.approx(1200, rel=0.05)
        box.update(state(ua=12.0))
        saturated = settle(cam)
        assert saturated.max() == 4095 and saturated.dtype == np.uint16
        assert cam.full_scale() == 4095
    finally:
        cam.on_stop()


def test_a_clip_or_the_deflection_leave_only_the_band():
    cam, box = camera()
    try:
        for s in (state(20.0), state(x=-90.0)):
            box.update(s)
            frame = settle(cam)
            assert cam.view.diffraction == 0
            assert frame.max() <= 4 + 150 + 1
            assert frame[300:].max() <= 5  # nothing below the shadow edge
            assert frame[130].max() > 100  # the band along it
        assert cam.renderer._wanted is None  # nothing was even rendered
    finally:
        cam.on_stop()


def test_the_camera_gain_scales_the_frame():
    cam, box = camera()
    try:
        box.update(state(ua=2.0))
        base = settle(cam).astype(float)[160, 375]
        cam.update_camera_config(gain=400)
        assert settle(cam).astype(float)[160, 375] == pytest.approx(base * math.e, rel=0.01)
    finally:
        cam.on_stop()


def test_a_grab_never_waits_for_a_render():
    def slow(req):
        time.sleep(1.0)
        return spot_frame(req)

    cam, box = camera(simulate=slow, noise_read=3.0, noise_shot=1.0, noise_flicker=0.005)
    try:
        box.update(state())
        t0 = time.perf_counter()
        frame, _ = cam.on_grab()
        assert time.perf_counter() - t0 < 0.3
        assert frame[160, 375] < 200  # no pattern yet, just the band
        box.update(state(239.4))  # a newer view while the first is still rendering
        for _ in range(5):
            t0 = time.perf_counter()
            cam.on_grab()
            assert time.perf_counter() - t0 < 0.3
        assert cam.renderer.wait(cam.view.key, timeout=5) is not None
        assert settle(cam)[160, 375] > 3000
    finally:
        cam.on_stop()


def test_the_renderer_keeps_the_last_patterns():
    calls = []

    def counted(req):
        calls.append(abs(req.surface.azimuth_offset_deg))
        return spot_frame(req)

    renderer = TwinRenderer(TwinScene(), SCREEN, render_scale=2, cache_size=2, simulate=counted)
    renderer.start()
    try:
        scene, beam = TwinScene(), GunBeam(10.0)
        keys = [scene.view(state(), a, beam).key for a in (234.4, 235.4, 234.4, 236.4, 234.4)]
        for key in keys:
            assert renderer.wait(key) is not None
        assert calls == [0.0, 1.0, 2.0]  # 234.4 again from the cache, twice
        assert renderer.wait(scene.view(state(), 235.4, beam).key) is not None
        assert calls == [0.0, 1.0, 2.0, 1.0]  # pushed out by 236.4
        shifted = scene.view(state(x=-50), 234.4, beam).key  # 2 px right, from the cache
        img = renderer.wait(shifted)
        assert calls == [0.0, 1.0, 2.0, 1.0]
        assert np.unravel_index(img.argmax(), img.shape) == (160, 377)
    finally:
        renderer.stop()


# --- the real simulator ---------------------------------------------------------------


@pytest.fixture(scope="module")
def simulate():
    pytest.importorskip("gemmi")
    from lumi.rheedsim import simulate

    return simulate


def test_rod_offsets_match_rheed_spots_at_the_target_azimuth(simulate):
    from lumi.contracts.payloads.simulation import (BeamSpec, RheedSimRequest, StructureSpec,
                                                    SurfaceSpec)

    cam, box = camera(simulate=simulate)
    try:
        box.update(state(234.4))
        settle(cam)
        img = cam.renderer.wait(cam.view.key)
        meta, _ = simulate(RheedSimRequest(
            structure=StructureSpec(name="YSZ"), surface=SurfaceSpec(normal=[1, 1, 1], azimuth=[1, -1, 0]),
            beam=BeamSpec(energy_kev=25.0, incidence_deg=2.5), screen=SCREEN), image=False)
        rods = {s.label: s for s in meta.spots if s.kind == "rod" and s.laue_zone == 0}
        spec_x = meta.specular_px[0]
        for label in ("1 0", "-1 0"):
            s = rods[label]
            assert abs(abs(s.x_px - spec_x) - 104.4) < 1.0  # the skill's ±105 px
            row = int(round(s.y_px))
            band = img[row - 6:row + 7, int(s.x_px) - 20:int(s.x_px) + 21].max(axis=0)
            x = int(s.x_px) - 20 + int(band.argmax())
            assert abs(x - s.x_px) <= 2, (label, x, s.x_px)
        spec_col = img[140:, int(spec_x) - 2:int(spec_x) + 3].max(axis=1)
        assert abs(140 + int(spec_col.argmax()) - meta.specular_px[1]) <= 3
    finally:
        cam.on_stop()


def test_theta_plus_180_puts_the_specular_deeper(simulate):
    cam, box = camera(simulate=simulate)
    try:
        depth = {}
        for angle in (54.4, 234.4):
            box.update(state(angle))
            settle(cam)
            img = cam.renderer.wait(cam.view.key)
            col = img[135:, 370:381].max(axis=1)  # below the shadow edge, at the specular
            depth[angle] = 135 + int(col.argmax()) - 130
        assert depth[54.4] == pytest.approx(PX_PER_RAD * math.tan(math.radians(0.9)), abs=3)
        assert depth[234.4] == pytest.approx(PX_PER_RAD * math.tan(math.radians(2.5)), abs=3)
    finally:
        cam.on_stop()


def test_build_camera_takes_the_settings_or_a_sim_frame():
    from lumi.rheed.hardware import build_camera

    cam, _, height, width = build_camera("twincam", twin_state=LatestState())
    try:
        assert (height, width) == (540, 720)
        assert cam.config.scene.structure == "YSZ"  # [rheed.twincam], or the defaults
    finally:
        cam.on_stop()
    cam, _, _, _ = build_camera("twincam", sim_frame="sto", twin_state=LatestState())
    try:
        scene = cam.config.scene
        assert (scene.structure, scene.normal, scene.azimuth) == ("SrTiO3", (0, 0, 1), (1, 0, 0))
        assert cam.config.screen.origin_x_px == 374.6  # where the sto frame has it
    finally:
        cam.on_stop()
    with pytest.raises(ValueError, match="sim-frame"):
        build_camera("twincam", sim_frame="some.npy", twin_state=LatestState())


async def test_the_node_keeps_the_latest_chamber_state(monkeypatch):
    import asyncio
    import importlib.util
    import types

    from lumi.path import PROJECT_ROOT

    # By path: `nodes` on sys.path is tests/nodes.py here.
    spec = importlib.util.spec_from_file_location("rheed_node", PROJECT_ROOT / "nodes" / "rheed.py")
    rheed_node = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rheed_node)

    states = [state(100.0), state(110.0)]

    class FakeClient:
        def __init__(self, *args, **kw):
            pass

        async def start(self):
            pass

        async def stop(self):
            pass

        async def chamber_state(self):
            return states.pop(0) if states else state(120.0)

    async def declare_exchange(*args, **kw):
        return None

    monkeypatch.setattr(rheed_node, "ChamberPldClient", FakeClient)
    twin = LatestState()
    node = types.SimpleNamespace(channel=types.SimpleNamespace(declare_exchange=declare_exchange))
    task = asyncio.ensure_future(rheed_node.follow_twin(None, None, 0.01, twin)(node))
    await asyncio.sleep(0.1)
    task.cancel()
    assert twin().motion.sample_angle == 120.0
