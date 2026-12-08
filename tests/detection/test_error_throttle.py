"""The detection loop's error logging: once per distinct error, then a count a minute
(an error on every frame filled 6 GB of log, 2026-09..12)."""

import logging

import pytest

model = pytest.importorskip("lumi.detection.model")


def test_a_repeating_error_is_logged_once_then_counted(caplog):
    now = [0.0]
    t = model.ErrorThrottle(every_s=60.0, clock=lambda: now[0])
    with caplog.at_level(logging.INFO):
        for _ in range(300):  # a minute at 5 fps
            now[0] += 0.2
            t.report(RuntimeError("Numpy is not available"))
        lines = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(lines) == 1 and lines[0].exc_info  # the first, with its traceback
        now[0] += 0.2
        t.report(RuntimeError("Numpy is not available"))  # past a minute: one summary
        lines = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(lines) == 2 and "repeated 300 more time(s) (301 in all)" in lines[1]
        t.recovered()
        assert "recovered after 301 failed frame(s)" in caplog.records[-1].getMessage()


def test_a_different_error_is_logged_at_once(caplog):
    t = model.ErrorThrottle(clock=lambda: 0.0)
    with caplog.at_level(logging.ERROR):
        t.report(ValueError("a"))
        t.report(ValueError("a"))
        t.report(KeyError("b"))
    messages = [r.getMessage() for r in caplog.records]
    assert messages == ["Detection Error: ValueError: a",
                        "Detection Error repeated 1 more time(s) (2 in all): ValueError: a",
                        "Detection Error: KeyError: 'b'"]


def test_torch_and_numpy_must_work_together():
    np = pytest.importorskip("numpy")
    torch = pytest.importorskip("torch")
    try:
        torch.from_numpy(np.zeros(1))
    except RuntimeError:
        with pytest.raises(RuntimeError, match=".venv-detection"):
            model.check_torch_numpy()
    else:
        model.check_torch_numpy()
