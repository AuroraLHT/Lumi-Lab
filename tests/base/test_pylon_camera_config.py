"""PylonCamera.apply_camera_config against pylon's emulated camera (PYLON_CAMEMU).

GainRaw and BlackLevelRaw are integer nodes. The contract's CameraConfig carries
floats, so the Deck's gain (120 -> 120.0) reached pylon as a float, pylon refused it,
and update_camera_config rolled the change back: the gain could not be changed from
the Deck (ITO-YSZ-01, 2026-12-09).
"""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("PYLON_CAMEMU", "1")
pylon = pytest.importorskip("pypylon.pylon")

from lumi.base.camera.pylon_camera import PylonCamera  # noqa: E402


@pytest.fixture
def camera():
    try:
        device = pylon.TlFactory.GetInstance().CreateFirstDevice()
    except Exception as exc:  # no emulated device on this machine
        pytest.skip(f"no pylon (emulated) camera: {exc}")
    cam = pylon.InstantCamera(device)
    cam.Open()
    yield cam
    cam.Close()


class _Node:
    def __init__(self, value=None):
        self.Value = value


class _IntNode:
    """An integer node as pylon's: a float is refused, as IntegerParameter_SetValue does."""

    def __init__(self, value=0):
        self._value = value

    @property
    def Value(self):
        return self._value

    @Value.setter
    def Value(self, value):
        if not isinstance(value, int):
            raise TypeError("Wrong number or type of arguments for overloaded function "
                            "'IntegerParameter_SetValue'")
        self._value = value


class _Selector:
    def GetSymbolics(self):
        return []


class _Emulated:
    """The emulated camera, with stand-ins for the nodes an acA has and the emulator
    lacks (gamma, black level, the auto-function AOIs). Gain and exposure are pylon's."""

    def __init__(self, cam):
        self._cam = cam
        self.GammaEnable, self.Gamma = _Node(), _Node()
        self.BlackLevelRaw = _IntNode()
        self.AutoFunctionAOISelector = _Selector()

    def __getattr__(self, name):
        return getattr(self._cam, name)


def _pylon_camera(cam, **config) -> PylonCamera:
    pc = object.__new__(PylonCamera)  # no thread, no grab loop: only the config path
    pc.camera = _Emulated(cam)
    pc._pause_grabbing = pc._resume_grabbing = lambda: None

    class Config:
        exposure_time = 5000.0
        gain = 200.0
        gamma = 1.0
        black_level = 32.0
        auto_exposure = False
        auto_gain = False
        camera_max_num_buffer = 10
        auto_aoi_intensity = True
        auto_aoi_whitebalance = 0

    cfg = Config()
    for k, v in config.items():
        setattr(cfg, k, v)
    pc.config = cfg
    return pc


def test_a_float_gain_and_black_level_are_applied_as_whole_numbers(camera):
    # The emulator's GainRaw starts at 192; a real acA's range differs, not the type.
    pc = _pylon_camera(camera, gain=210.4, black_level=40.0)
    ok, err = pc.apply_camera_config()
    assert ok, err
    assert camera.GainRaw.Value == 210
    assert pc.camera.BlackLevelRaw.Value == 40


def test_an_out_of_range_gain_is_refused_with_the_cameras_reason(camera):
    ok, err = _pylon_camera(camera, gain=10_000.0).apply_camera_config()
    assert not ok
    assert "GainRaw" in str(err)
