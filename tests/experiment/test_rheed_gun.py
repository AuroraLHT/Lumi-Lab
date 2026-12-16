"""rheed_on / rheed_off: the order, the emission search, and what a failure leaves.

T0: no broker. A fake pld-service gun whose ramps arrive at once and whose emission
current rises with the filament up to a saturation point.
"""

from __future__ import annotations

import time
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from lumi.contracts.payloads.pld import PldChamberState, PldEvent, PldRheed
from lumi.experiment.chamber import PldRefused
from lumi.experiment.rheed_gun import (
    RheedGun,
    RheedGunSettings,
    emission_table,
    frame_intensity,
    gun_summary,
    leading_digits,
    plateau_estimate,
    saturation_hint,
)

FAST = RheedGunSettings(emission_settle_s=0.0, poll_s=0.0, ramp_timeout_s=0.05, standby_poll_s=0.0)


class FakeGun:
    """pld-service's RHEED ops on a PldRheed; the emission saturates at `knee` mA."""

    driver = "pld"

    def __init__(self, knee: float = 1950.0, emission: bool = True, **rheed) -> None:
        self.r = PldRheed(present=True, link_ok=True, filament_min_ma=507, filament_max_ma=2500,
                          hv_max_kv=30, **rheed)
        self.knee, self.has_emission, self.calls = knee, emission, []
        self.refuse: dict[str, str] = {}
        self.stuck_hv: float | None = None

    async def state(self) -> PldChamberState:
        r = self.r
        if r.filament_on and r.hv_on and self.has_emission:
            # 30, 35, 40 ... uA: the second digit moves with each 50 mA step, until the knee.
            r.emission_ua = round((min(r.filament_set_ma, self.knee) - 1500) / 10.0 + 0.123, 3)
        else:
            r.emission_ua = None if not self.has_emission else 0.0
        return PldChamberState(rheed=r)

    async def _call(self, op: str, req=None):
        self.calls.append((op, req.model_dump() if req is not None else {}))
        if op in self.refuse:
            raise PldRefused(f"pld-service refused {op}: {self.refuse[op]}")
        r = self.r
        if op in ("rheed_filament_on", "set_rheed_filament"):
            r.filament_on = True
            r.filament_set_ma = r.filament_target_ma = r.filament_readback_ma = req.ma
        elif op in ("rheed_hv_on", "set_rheed_hv"):
            assert r.filament_on, "HV needs the filament"
            r.hv_on = True
            r.hv_set_kv = r.hv_target_kv = req.kv
            r.hv_readback_kv = self.stuck_hv if self.stuck_hv is not None else req.kv
        elif op == "set_rheed_focus":
            r.focus_on, r.focus_set_ma, r.focus_readback_ma = True, req.ma, req.ma
        elif op == "set_rheed_deflection":
            r.x_on, r.x_set_ma, r.x_readback_ma = True, req.x_ma, req.x_ma
            r.y_on, r.y_set_ma, r.y_readback_ma = True, req.y_ma, req.y_ma
        elif op == "rheed_all_off_gentle":
            r.hv_on = r.filament_on = False
            r.hv_readback_kv, r.filament_readback_ma = 0.0, 0.0
        else:
            raise AssertionError(op)

    def ops(self) -> list[str]:
        return [op for op, _ in self.calls]


async def test_on_goes_filament_hv_search_then_optics_and_stops_at_saturation():
    gun = FakeGun(knee=1950)
    result = await RheedGun(gun, FAST).on()
    assert gun.ops()[:2] == ["rheed_filament_on", "rheed_hv_on"]
    assert gun.calls[0][1] == {"ma": 1800.0} and gun.calls[1][1] == {"kv": 25.0}
    tried = [s["filament_ma"] for s in result["emission_steps"]]
    # 1850, 1900, 1950 still raise the emission; 2000 adds nothing and is taken back.
    assert tried == [1800, 1850, 1900, 1950, 2000]
    assert result["filament_ma"] == 1950 and gun.r.filament_set_ma == 1950
    assert "saturated" in result["saturation"]
    assert result["message"].endswith("1950 | 45.12\n       2000 | 45.12")
    assert gun.ops()[-2:] == ["set_rheed_focus", "set_rheed_deflection"]
    assert (gun.r.focus_set_ma, gun.r.x_set_ma, gun.r.y_set_ma) == (476.0, -61.0, 223.0)
    assert result["gun"]["hv_kv"] == 25.0 and result["gun"]["filament_on"]


async def test_the_search_stops_at_the_maximum_while_still_rising():
    gun = FakeGun(knee=5000)
    result = await RheedGun(gun, FAST).on()
    assert result["filament_ma"] == 2100 and "maximum" in result["saturation"]


async def test_no_emission_reading_leaves_the_filament_at_the_start():
    gun = FakeGun(emission=False)
    result = await RheedGun(gun, FAST).on()
    assert result["filament_ma"] == 1800 and "no emission reading" in result["saturation"]
    assert "set_rheed_filament" not in gun.ops()


async def test_overrides_are_for_this_call():
    gun = FakeGun()
    result = await RheedGun(gun, FAST).on(hv_kv=20, focus_ma=450, deflection_x_ma=-50,
                                          deflection_y_ma=None)
    assert gun.r.hv_set_kv == 20 and gun.r.focus_set_ma == 450 and gun.r.x_set_ma == -50
    assert gun.r.y_set_ma == 223.0 and result["settings"]["hv_kv"] == 20


async def test_a_gun_already_on_is_set_rather_than_switched_on():
    gun = FakeGun(filament_on=True, filament_set_ma=1000.0, hv_on=True, hv_set_kv=15.0)
    await RheedGun(gun, FAST).on()
    assert gun.ops()[:2] == ["set_rheed_filament", "set_rheed_hv"]


@pytest.mark.parametrize("state, why", [
    ({"present": False}, "no RHEED link"),
    ({"read_only": True}, "read-only"),
    ({"link_ok": False}, "did not answer"),
    ({"interlock": True}, "interlock"),
    ({"filament_open": True}, "open"),
    ({"all_ramping_down": True}, "ramping down"),
])
async def test_on_is_refused_with_the_reason(state, why):
    gun = FakeGun()
    for k, v in state.items():
        setattr(gun.r, k, v)
    with pytest.raises(RuntimeError, match=why):
        await RheedGun(gun, FAST).on()
    assert gun.calls == []


async def test_values_past_the_guns_limits_are_refused_before_anything_moves():
    gun = FakeGun()
    with pytest.raises(ValueError, match="above the gun's limit"):
        await RheedGun(gun, FAST).on(filament_max_ma=3000)
    with pytest.raises(ValueError, match="above filament_max_ma"):
        await RheedGun(gun, FAST).on(filament_start_ma=2200)
    assert gun.calls == []


async def test_a_ramp_that_does_not_arrive_fails_saying_where_and_leaves_the_gun_on():
    gun = FakeGun()
    gun.stuck_hv = 12.0
    with pytest.raises(RuntimeError, match=r"stopped at the HV step.*not there.*left as it is.*HV on 12 kV"):
        await RheedGun(gun, FAST).on()
    assert gun.r.filament_on and gun.r.hv_on
    assert "rheed_all_off_gentle" not in gun.ops()


async def test_a_refusal_midway_is_reported_with_the_stage():
    gun = FakeGun()
    gun.refuse["set_rheed_focus"] = "focus link down"
    with pytest.raises(RuntimeError, match="stopped at the focus step: pld-service refused set_rheed_focus"):
        await RheedGun(gun, FAST).on()


async def test_off_is_the_gentle_all_off_and_waits_for_filament_and_hv():
    gun = FakeGun(filament_on=True, filament_set_ma=1950.0, hv_on=True, hv_set_kv=25.0)
    result = await RheedGun(gun, FAST).off()
    assert gun.ops() == ["rheed_all_off_gentle"]
    assert not result["gun"]["filament_on"] and not result["gun"]["hv_on"]


@pytest.mark.parametrize("before, after, saturated", [
    (8.41, 8.47, True),     # 8.4 and 8.4
    (8.41, 8.52, False),    # 8.4 -> 8.5
    (8.4036, 8.6652, False),  # the twin at 2050 -> 2100 mA
    (9.95, 10.02, False),   # into the next decade
    (12.3, 12.9, True),
    (0.0324, 0.0329, True),
])
def test_saturation_is_the_first_two_digits_not_changing(before, after, saturated):
    assert (leading_digits(after, 2) <= leading_digits(before, 2)) is saturated


def test_the_emission_table_lists_current_against_emission():
    table = emission_table([{"filament_ma": 1800.0, "emission_ua": 6.3108},
                            {"filament_ma": 1850.0, "emission_ua": None}])
    assert table.splitlines() == ["filament mA | emission uA", "       1800 | 6.311", "       1850 | -"]


async def test_by_person_stops_after_filament_and_hv_and_steps_only_when_asked():
    gun = FakeGun()
    g = RheedGun(gun, FAST)
    result = await g.on(judge="person")
    assert result["searching"] and g.searching
    assert gun.ops() == ["rheed_filament_on", "rheed_hv_on"]
    assert result["message"].endswith("filament mA | emission uA\n       1800 | 30.12")
    result = await g.step_up()
    assert [s["filament_ma"] for s in result["emission_steps"]] == [1800, 1850]
    assert "still rising (emission rising (30.12 -> 35.12 uA, +16.6%; no plateau estimate yet" in result["message"]
    for _ in range(3):
        result = await g.step_up()  # 1900, 1950, then 2000: past the knee
    assert "emission flat (45.12 -> 45.12 uA, +0.0%" in result["saturation"]
    assert "stop at 1950 mA?" in result["saturation"]
    assert "set_rheed_focus" not in gun.ops()  # nothing past the search until the person says stop

    result = await g.finish(1950)
    assert not g.searching and not result["searching"]
    assert gun.r.filament_set_ma == 1950 and "the person stopped the search at 1950 mA" in result["message"]
    assert gun.ops()[-2:] == ["set_rheed_focus", "set_rheed_deflection"]


async def test_the_person_can_only_finish_at_a_tried_step():
    g = RheedGun(FakeGun(), FAST)
    await g.on(judge="person")
    with pytest.raises(ValueError, match="not one of the tried steps"):
        await g.finish(1825)
    assert g.searching


async def test_the_search_stops_at_the_maximum_for_a_person_too():
    g = RheedGun(FakeGun(knee=5000), FAST.with_overrides(filament_max_ma=1850))
    await g.on(judge="person")
    await g.step_up()
    result = await g.step_up()
    assert "at its maximum, 1850 mA" in result["message"] and len(result["emission_steps"]) == 2


async def test_no_search_no_step_and_off_ends_a_search():
    gun = FakeGun()
    g = RheedGun(gun, FAST)
    with pytest.raises(RuntimeError, match="no emission search is open"):
        await g.step_up()
    await g.on(judge="person")
    with pytest.raises(RuntimeError, match="already open"):
        await g.on(judge="person")
    await g.off()
    assert not g.searching


def test_settings_from_the_toml_section():
    s = RheedGunSettings.from_settings({"hv_kv": 20, "filament_judge": "person", "emission_digits": 2})
    assert s.hv_kv == 20.0 and s.filament_judge == "person" and s.focus_ma == 476.0
    assert RheedGunSettings().filament_judge == "agent"
    with pytest.raises(ValueError, match="not one of agent, person, rule"):
        RheedGunSettings.from_settings({"filament_judge": "nobody"})
    with pytest.raises(RuntimeError, match="unknown keys: hv"):
        RheedGunSettings.from_settings({"hv": 20})


class FakeCamera:
    """The RHEED image's mean follows the beam current, up to `knee` (None: no saturation)."""

    def __init__(self, gun: FakeGun, knee: float | None = None, fail: bool = False) -> None:
        self.gun, self.knee, self.fail, self.calls = gun, knee, fail, 0

    async def __call__(self, frames: int, bright_fraction: float = 0.1) -> dict:
        self.calls += 1
        self.bright_fraction = bright_fraction
        if self.fail:
            raise RuntimeError("no new camera frame")
        e = self.gun.r.emission_ua or 0.0
        f = self.gun.r.filament_set_ma
        if self.knee is not None and f is not None:
            e = (min(f, self.knee) - 1500) / 10.0 + 0.123
        return {"rheed_signal": round(e * 20, 3), "rheed_noise": 0.001, "rheed_headroom": 0.25,
                "rheed_clipped_px": 0}


async def test_the_agent_judges_without_a_confirmation_from_emission_and_intensity():
    gun = FakeGun(knee=1950)
    camera = FakeCamera(gun)
    g = RheedGun(gun, FAST, intensity=camera)
    result = await g.on(judge="agent")
    assert result["searching"] and result["judge"] == "agent" and g.judge == "agent"
    assert result["emission_steps"][0]["rheed_signal"] == 602.46
    assert result["message"].endswith(
        "filament mA | emission uA | RHEED signal | noise | peak/full\n"
        "       1800 | 30.12       |        602.5 |  0.1% |       25%")
    result = await g.step_up()
    assert "still rising" in result["saturation"] and "RHEED signal rising" in result["saturation"]
    assert "image peak at 25% of full scale" in result["saturation"]
    for _ in range(3):
        result = await g.step_up()  # to 2000, past the knee: both flat
    assert result["saturation"].startswith("saturated: stop at 1950 mA?")
    result = await g.finish(1950)
    assert "the agent stopped the search at 1950 mA" in result["message"] and not g.searching
    assert gun.r.filament_set_ma == 1950 and camera.calls == 5
    # The signal's share of pixels is the settings', so it can be tuned on real data.
    assert camera.bright_fraction == FAST.bright_fraction == 0.1
    await RheedGun(gun, replace(FAST, bright_fraction=0.03), intensity=camera)._reading(
        replace(FAST, bright_fraction=0.03, emission_settle_s=0))
    assert camera.bright_fraction == 0.03


async def test_a_camera_that_fails_leaves_the_emission_alone():
    gun = FakeGun()
    g = RheedGun(gun, FAST, intensity=FakeCamera(gun, fail=True))
    result = await g.on(judge="agent")
    assert result["emission_steps"] == [{"filament_ma": 1800.0, "emission_ua": 30.123}]


@pytest.mark.parametrize("emission, signal, noise, clipped, verdict", [
    ((8.41, 8.47), (500, 505), 0.0, 0, "saturated: stop at 1800 mA?"),
    ((8.41, 8.52), (500, 540), 0.0, 0, "still rising"),
    ((8.41, 8.47), (500, 560), 0.0, 0, "the two disagree: one more step, or stop at 1800 mA?"),
    ((8.41, 8.62), (500, 505), 0.0, 0, "the two disagree"),
    ((8.41, 8.47), (None, None), 0.0, 0, "saturated: stop at 1800 mA?"),   # no camera: the digits
    ((None, None), (500, 505), 0.0, 0, "saturated: stop at 1800 mA?"),     # no emission: the image
    ((None, None), (None, None), 0.0, 0, "nothing to compare"),
    # Clipped: the image is not judged, the emission decides.
    ((8.41, 8.52), (4000, 4090), 0.0, 35, "still rising (emission rising"),
    ((8.41, 8.52), (4000, 4090), 0.0, 35, "RHEED image not judged: 35 pixels at full scale"),
    # A dim, fast image: +8% inside twice its 5% scatter is flat, not a rise.
    ((8.41, 8.47), (50, 54), 0.05, 0, "saturated: stop at 1800 mA?"),
    ((8.41, 8.47), (50, 54), 0.05, 0, "a step under 10.0% (2x the frame-to-frame noise) is flat"),
])
def test_the_hint_sets_emission_and_intensity_side_by_side(emission, signal, noise, clipped, verdict):
    steps = [{"filament_ma": 1800.0, "emission_ua": emission[0], "rheed_signal": signal[0],
              "rheed_noise": noise},
             {"filament_ma": 1850.0, "emission_ua": emission[1], "rheed_signal": signal[1],
              "rheed_noise": noise, "rheed_clipped_px": clipped}]
    hint = saturation_hint(steps, RheedGunSettings())
    assert verdict in hint
    assert ("not judged" in hint) == bool(clipped)


@pytest.mark.parametrize("emission, signal, verdict", [
    # DRY-STO-10 at 2100 mA: no "one more step" at the cap.
    ((8.404, 8.665), (2878, 2952), "at the filament cap (2100 mA), no step left: the two disagree; "
                                   "stop at 2100 mA, or back at 2050 mA?"),
    ((8.404, 8.665), (2878, 3200), "at the filament cap (2100 mA), no step left: still rising; stop at 2100"),
    ((None, None), (None, None), "at the filament cap (2100 mA), no step left: nothing to compare"),
    ((8.41, 8.47), (2878, 2900), "saturated: stop at 2050 mA?"),
])
def test_the_hint_offers_no_step_past_the_filament_cap(emission, signal, verdict):
    steps = [{"filament_ma": 2050.0, "emission_ua": emission[0], "rheed_signal": signal[0]},
             {"filament_ma": 2100.0, "emission_ua": emission[1], "rheed_signal": signal[1]}]
    hint = saturation_hint(steps, RheedGunSettings(filament_max_ma=2100.0))
    assert hint.startswith(verdict) and "one more step" not in hint


def saturating(k, plateau=10.0, r=0.5):
    """A reading levelling off exponentially: each step adds r times the one before."""
    return plateau * (1 - 0.6 * r ** k)


def test_plateau_estimate_finds_where_an_exponential_levels_off():
    values = [saturating(k) for k in range(5)]
    plateau, reached = plateau_estimate(values)
    assert plateau == pytest.approx(10.0, rel=1e-3) and reached == pytest.approx(values[-1] / 10.0, rel=1e-3)
    assert plateau_estimate(values[:2]) is None                       # too few steps
    assert plateau_estimate([1.0, 2.0, 3.0, 4.0, 5.0]) is None        # rising steadily
    assert plateau_estimate([100.0, 100.5, 100.8], noise=0.05) is None  # within the scatter


def test_the_hint_stops_at_the_first_step_within_the_plateau_fraction():
    s = RheedGunSettings(filament_max_ma=2300.0)
    steps = [{"filament_ma": 1800.0 + 50 * k, "emission_ua": saturating(k),
              "rheed_signal": 300 * saturating(k)} for k in range(6)]
    hint = saturation_hint(steps, s)
    # 10 * (1 - 0.6 * 0.5**k): 4, 7, 8.5, 9.25, 9.63, 9.81 -- 90% of 10 first at k = 3, 1950 mA.
    assert hint.startswith("saturated: stop at 1950 mA?")
    assert "emission at 98% of its plateau (~10 uA); within 10% of it" in hint
    hint = saturation_hint(steps[:3], s)  # k = 2: 85%
    assert hint.startswith("still rising") and "not yet within 10%" in hint
    # The fraction is a setting: within 2% needs k = 5 (9.81).
    assert saturation_hint(steps, RheedGunSettings(filament_max_ma=2300.0, plateau_fraction=0.02)
                           ).startswith("saturated: stop at 2050 mA?")


def test_the_hint_on_dry_sto_10s_twin_gun_says_not_yet_at_the_cap():
    emission = [6.311, 6.899, 7.357, 7.75, 8.142, 8.404, 8.665]
    signal = [2161, 2370, 2516, 2638, 2776, 2878, 2952]
    clipped = [0, 0, 0, 0, 0, 19, 461]
    steps = [{"filament_ma": 1800.0 + 50 * k, "emission_ua": e, "rheed_signal": i, "rheed_noise": 0.004,
              "rheed_clipped_px": c} for k, (e, i, c) in enumerate(zip(emission, signal, clipped))]
    hint = saturation_hint(steps, RheedGunSettings())
    assert hint.startswith("at the filament cap (2100 mA), no step left: still rising")
    assert "not yet within 10%" in hint and "RHEED image not judged: 461 pixels" in hint


def test_frame_intensity_from_the_pixel_spread_alone():
    import numpy as np

    rng = np.random.default_rng(0)
    # Any pattern: 1% of the pixels bright, wherever they are, on a background of 100.
    frames = []
    for gain in (1.0, 1.02, 0.98):
        frame = np.full((100, 100), 100.0)
        frame.flat[rng.choice(frame.size, 100, replace=False)] = 100 + 900 * gain
        frames.append(frame.astype(np.uint16))
    out = frame_intensity(frames, full_scale=4095, bright_fraction=0.01)
    assert out["rheed_background"] == 100 and out["rheed_signal"] == pytest.approx(900, rel=1e-3)
    assert out["rheed_noise"] == pytest.approx(0.02, rel=0.01)
    assert (out["rheed_full_scale"], out["rheed_clipped_px"]) == (4095, 0)
    assert out["rheed_headroom"] == round(1018 / 4095, 4)

    # Moved somewhere else: the same numbers. No mask, no positions.
    moved = [np.roll(f, (37, 11), axis=(0, 1)) for f in frames]
    assert frame_intensity(moved, full_scale=4095, bright_fraction=0.01) == out
    # The default takes the brightest 10%: here the 1% of spots and 9% of background.
    wide = frame_intensity(frames, full_scale=4095)
    assert wide["rheed_bright_fraction"] == 0.1
    assert wide["rheed_signal"] == pytest.approx(90, rel=1e-3)

    clipped = np.full((10, 10), 100, dtype=np.uint16)
    clipped[0, :5] = 4095
    out = frame_intensity([clipped], full_scale=4095)
    assert (out["rheed_clipped_px"], out["rheed_headroom"], out["rheed_noise"]) == (5, 1.0, None)
    # One pixel clipped in one frame of five still counts: the search must not judge it.
    frames = [np.full((10, 10), 100, dtype=np.uint16) for _ in range(5)]
    frames[2][3, 3] = 4095
    out = frame_intensity(frames, full_scale=4095)
    assert (out["rheed_clipped_px"], out["rheed_headroom"]) == (1, 1.0)
    # Short exposure: the image never comes near full scale, and says how near it is.
    dim = frame_intensity([np.full((4, 4), 300, dtype=np.uint16)], full_scale=4095)
    assert (dim["rheed_clipped_px"], dim["rheed_headroom"]) == (0, round(300 / 4095, 4))
    # A camera that does not say: uint8 is 255; wider is unknown, not guessed.
    assert frame_intensity([np.full((4, 4), 255, dtype=np.uint8)])["rheed_clipped_px"] == 16
    unknown = frame_intensity([np.full((4, 4), 300, dtype=np.uint16)])
    assert (unknown["rheed_full_scale"], unknown["rheed_headroom"], unknown["rheed_clipped_px"]) == (None, None, None)
    assert frame_intensity([]) is None


class StandbyGun(FakeGun):
    """The emission falls off below 1500 mA: 4 uA there, 1 uA less per 50 mA."""

    async def state(self) -> PldChamberState:
        state = await super().state()
        r = self.r
        if r.filament_on and r.hv_on and r.filament_set_ma < 1600:
            r.emission_ua = max(0.0, (r.filament_set_ma - 1300) / 50.0)
        return state


async def test_standby_steps_the_filament_down_to_about_2_ua_and_resume_returns_it():
    # The user, 2026-12-05: 1000-1500 mA, the emission down to about 1-2 uA, HV left on.
    gun = StandbyGun(knee=1950)
    rheed = RheedGun(gun, FAST)
    await rheed.on(judge="rule")
    working = gun.r.filament_set_ma
    result = await rheed.standby()
    assert [s["filament_ma"] for s in result["emission_steps"]] == [1500, 1450, 1400]
    assert result["standby"]["filament_ma"] == 1400 and result["standby"]["emission_ua"] == 2.0
    assert result["standby"]["working_ma"] == working and gun.r.hv_on
    assert "standby" in result["message"] and "still above" not in result["message"]
    with pytest.raises(RuntimeError, match="in standby"):
        await rheed.on(judge="rule")

    again = await rheed.standby(filament_ma=1200)  # moves the standby, keeps the working current
    assert again["standby"]["working_ma"] == working and gun.r.filament_set_ma == 1200

    back = await rheed.resume()
    assert gun.r.filament_set_ma == working and back["standby"] is None
    assert back["emission_steps"][0]["emission_ua"] == result["standby"]["working_emission_ua"]
    assert rheed.standby_view is None
    with pytest.raises(RuntimeError, match="not in standby"):
        await rheed.resume()


async def test_standby_stops_at_the_floor_and_says_the_emission_is_still_high():
    gun = StandbyGun(knee=1950)  # no emission reaches the (impossible) target
    rheed = RheedGun(gun, replace(FAST, standby_emission_ua=-1.0))
    await rheed.on(judge="rule")
    result = await rheed.standby()
    assert result["emission_steps"][-1]["filament_ma"] == 1000
    assert "still above" in result["message"]


async def test_hv_switched_off_by_pld_service_is_a_fault_and_resume_does_not_bring_it_back():
    # REA 218e83c: HV read-back below half the set point for 1 s -> pld-service switches the
    # HV off, leaves the filament and says "HV lost" (2026-12-14, a 662 ms link stall).
    gun = StandbyGun(knee=1950)
    rheed = RheedGun(gun, FAST)
    await rheed.on(judge="rule")
    await rheed.standby()
    gun.r.hv_on, gun.r.hv_readback_kv = False, 0.0
    gun.r.last_alert = "22:27:59 HV lost (read-back 0.1 kV with 25 kV set)"
    assert gun_summary(gun.r)["hv_lost"] == gun.r.last_alert
    with pytest.raises(RuntimeError, match="switched the HV off itself.*person"):
        await rheed.resume()
    assert rheed.standby_view is None and "rheed_hv_on" not in gun.ops()[-1:]


async def test_hv_lost_is_found_in_the_events_once_a_later_alert_overwrites_last_alert():
    gun = StandbyGun(knee=1950)
    rheed = RheedGun(gun, FAST)
    await rheed.on(judge="rule")
    await rheed.standby()
    lost = PldEvent(time=time.time(), kind="warning",
                    message="RHEED HV lost: read-back 0.1 kV with 25 kV set")
    gun.recent_events = AsyncMock(return_value=[lost])
    gun.r.hv_on, gun.r.last_alert = False, "22:28:01 link quiet (612 ms)"
    with pytest.raises(RuntimeError, match="switched the HV off itself.*HV lost"):
        await rheed.resume()


async def test_hv_on_with_no_read_back_is_a_fault_too():
    # 2026-12-14 22:27:58, before the watchdog: hv_on true, 0 kV read back, a black image.
    gun = StandbyGun(knee=1950)
    rheed = RheedGun(gun, FAST)
    await rheed.on(judge="rule")
    await rheed.standby()
    gun.r.hv_readback_kv = 0.0
    with pytest.raises(RuntimeError, match="read-back 0 kV with 25 kV set"):
        await rheed.resume()


def test_a_stale_hv_lost_alert_is_no_fault_once_the_hv_is_on_again():
    r = PldRheed(hv_on=True, hv_set_kv=25.0, hv_readback_kv=25.0,
                 last_alert="22:27:59 HV lost (read-back 0.1 kV with 25 kV set)")
    assert gun_summary(r)["hv_lost"] is None


class LaggingGun(StandbyGun):
    """A filament that cools slowly: after a step down the emission falls a fifth of the
    way to its steady value at each read (the real gun, ITO-YSZ-01, 2026-12-09)."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.shown: float | None = None
        self.reads = 0

    async def state(self) -> PldChamberState:
        state = await super().state()
        r = self.r
        if r.filament_on and r.hv_on and r.filament_set_ma < 1600:
            steady = r.emission_ua
            self.shown = steady if self.shown is None or self.shown < steady else self.shown + 0.2 * (steady - self.shown)
            r.emission_ua = round(self.shown, 4)
            self.reads += 1
        return state


async def _standby_from_hot(settings: RheedGunSettings) -> dict:
    gun = LaggingGun(knee=1950)
    rheed = RheedGun(gun, settings)
    await rheed.on(judge="rule")
    gun.shown = 30.0  # still hot from the working current
    return await rheed.standby()


async def test_standby_waits_for_a_cooling_filament_before_stepping_further_down():
    settled = await _standby_from_hot(FAST)
    # Steady emission is 2 uA at 1400 mA: waiting for each reading to stop falling ends
    # within a step of it, not at the floor.
    assert settled["standby"]["filament_ma"] >= 1350
    assert "still above" not in settled["message"]
    # One read a step (no time to settle, as before) runs on further down.
    hurried = await _standby_from_hot(replace(FAST, standby_settle_max_s=0.0))
    assert hurried["standby"]["filament_ma"] < settled["standby"]["filament_ma"]


async def test_standby_is_refused_with_the_gun_off_or_out_of_range():
    rheed = RheedGun(FakeGun(), FAST)
    with pytest.raises(RuntimeError, match="not on"):
        await rheed.standby()
    with pytest.raises(ValueError, match="outside 1000..1500"):
        await rheed.standby(filament_ma=1800)


async def test_rheed_off_ends_the_standby():
    gun = StandbyGun()
    rheed = RheedGun(gun, FAST)
    await rheed.on(judge="rule")
    await rheed.standby()
    await rheed.off()
    assert rheed.standby_view is None
