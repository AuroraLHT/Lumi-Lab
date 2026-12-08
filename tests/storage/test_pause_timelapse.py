"""Pausing a recording and keeping a frame every N seconds (the user, 2026-12-05):
for long gaps in a growth with nothing to watch, without ending the recording."""

from __future__ import annotations

import numpy as np

from lumi.contracts.payloads.common import Empty
from lumi.contracts.payloads.storage import FrameInterval, RecordingEventIn, StorageRequest
from lumi.storage.reader import open_recording

from test_tiering import Disk, recorder


class Meta:
    def __init__(self, t: float, i: int) -> None:
        self.time, self.frame_idx = t, i


async def started(tmp_path, **request):
    handler, camera = recorder(tmp_path, Disk(int(0.5 * 10 ** 12)))
    status = await handler.start_recording(StorageRequest(
        project_name="g", save_frame=True, expected_duration_s=60, **request))
    assert status.ok, status.message
    handler._frame_limit = None  # the 5 fps cap is wall-clock; these frames are not
    frame = np.zeros((540, 720), np.uint16)

    async def frames(times) -> None:
        for i, t in enumerate(times):
            await camera.callback(Meta(t, i), frame)
        handler._executor.submit(lambda: None).result()

    return handler, frames


async def finish(handler, tmp_path):
    await handler.stop_recording(Empty())
    await handler.wait_checksums()
    with open_recording(tmp_path / "g.hdf5") as rec:
        return rec.b.n_frames(), list(rec.events()["kind"])


async def test_a_paused_recording_keeps_events_but_no_frames(tmp_path):
    handler, frames = await started(tmp_path)
    await frames([1.0, 2.0])
    assert (await handler.pause_recording(Empty())).ok and handler.readout().paused
    await frames([3.0, 4.0, 5.0])
    await handler.add_recording_event(RecordingEventIn(kind="note", message="annealing"))
    assert (await handler.resume_recording(Empty())).ok and not handler.readout().paused
    await frames([6.0])
    assert handler.dropped["frames"] == 0  # a pause is asked for, not a drop
    n, kinds = await finish(handler, tmp_path)
    assert n == 3
    assert kinds.index("recording_paused") < kinds.index("note") < kinds.index("recording_resumed")
    assert "dropped" not in kinds


async def test_a_frame_interval_keeps_one_frame_per_interval(tmp_path):
    handler, frames = await started(tmp_path)
    await frames([0.0, 0.2, 0.4])  # every frame
    status = await handler.set_frame_interval(FrameInterval(interval_s=600))
    assert status.ok and "every 600 s" in status.message and handler.readout().frame_interval_s == 600
    # 600 s from the last frame kept (0.4): 700.0, then 1300.4 or later.
    await frames([100.0, 200.0, 700.0, 1000.0, 1300.0, 1301.0])
    await handler.set_frame_interval(FrameInterval(interval_s=0))
    await frames([1301.2, 1301.4])
    n, kinds = await finish(handler, tmp_path)
    assert n == 3 + 2 + 2
    assert kinds.count("frame_interval") == 2


async def test_a_recording_can_start_in_time_lapse(tmp_path):
    handler, frames = await started(tmp_path, frame_interval_s=10)
    assert handler.readout().frame_interval_s == 10
    await frames([0.0, 5.0, 10.0, 15.0, 20.0])
    n, _ = await finish(handler, tmp_path)
    assert n == 3
    assert handler.readout().frame_interval_s == 0  # reset with the recording


async def test_pause_and_interval_are_refused_when_not_recording(tmp_path):
    handler, _ = recorder(tmp_path, Disk(10 ** 11))
    assert not (await handler.pause_recording(Empty())).ok
    assert not (await handler.resume_recording(Empty())).ok
    assert not (await handler.set_frame_interval(FrameInterval(interval_s=5))).ok
