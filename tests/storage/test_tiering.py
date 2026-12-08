"""Recording storage tiering and the disk-space guard (lumi.storage.tiering, and its use
in the storage handler): lookup across folders, the copy-verify-delete mover and who it
refuses, the routine and low-space rules, and what a recording does near a full disk.

T0: no broker; temp folders, fake free space, the real RecordingWriter. Nothing here
touches a real archive disk.
"""

from __future__ import annotations

import datetime as dt
import errno
import hashlib
import os
import time
from pathlib import Path

import pytest

from lumi.contracts.payloads.camera import CameraState
from lumi.contracts.payloads.common import Empty
from lumi.contracts.payloads.storage import ListRecordings, RecordingName, StorageRequest
from lumi.storage import tiering
from lumi.storage.archive import RecordingArchive, RecordingNotFound
from lumi.storage.handlers import ArchiveHandler, StorageHandler, is_disk_full
from lumi.storage.reader import open_recording
from lumi.storage.tiering import (FileLock, FreeTarget, MoveError, Pair, Tiering, TieringConfig,
                                  candidates, in_use, move_recording, read_sidecar, sidecar_path,
                                  write_sidecar)

from test_archive import write_recording

DAY = 86400.0


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def blob(folder: Path, name: str, size: int = 1000, *, age_s: float = 30 * DAY,
         now: float | None = None, checksum: bool = False) -> Path:
    """A stand-in recording: the mover never looks inside a file."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.hdf5"
    path.write_bytes(os.urandom(size))
    t = (now if now is not None else time.time()) - age_s
    os.utime(path, (t, t))
    if checksum:
        write_sidecar(path, sha(path))
    return path


@pytest.fixture
def hot(tmp_path):
    return tmp_path / "hot"


@pytest.fixture
def cold(tmp_path):
    return tmp_path / "cold"


# --- lookup across folders ------------------------------------------------------------


async def test_recordings_are_found_in_the_hot_folder_then_the_archive(hot, cold):
    hot.mkdir(), cold.mkdir()
    write_recording(hot, "a_new")
    write_recording(hot, "both")
    write_recording(cold, "both")
    write_recording(cold, "c_old")
    archive = RecordingArchive(hot, archive_roots=[cold, hot])  # a repeat is ignored
    assert archive.roots == [hot, cold]
    assert archive.names() == ["c_old", "both", "a_new"]
    assert archive.path("c_old") == cold / "c_old.hdf5"
    assert archive.path("both") == hot / "both.hdf5"  # hot wins

    handler = ArchiveHandler(archive)
    listed = {r.name: r for r in (await handler.list_recordings(ListRecordings())).recordings}
    assert (listed["c_old"].location, listed["c_old"].folder) == ("archive", str(cold))
    assert (listed["a_new"].location, listed["a_new"].folder) == ("hot", str(hot))
    info = await handler.recording_info(RecordingName(name="c_old"))
    assert info.location == "archive" and info.n_frames
    readout = handler.readout()
    assert readout.folders == [str(hot), str(cold)] and readout.n_recordings == 3


async def test_a_file_moved_by_hand_into_the_archive_is_still_found(hot, cold):
    hot.mkdir()
    write_recording(hot, "moved")
    archive = RecordingArchive(hot, archive_roots=[cold])
    assert archive.names() == ["moved"]
    cold.mkdir()
    os.rename(hot / "moved.hdf5", cold / "moved.hdf5")
    assert archive.names() == ["moved"]
    assert archive.summary("moved")["location"] == "archive"


@pytest.mark.parametrize("name", ["../x", "a/b", ".hidden", ""])
def test_names_outside_any_folder_are_refused(hot, cold, name):
    archive = RecordingArchive(hot, archive_roots=[cold])
    with pytest.raises(ValueError):
        archive.path(name)


def test_an_unknown_name_names_every_folder_searched(hot, cold):
    with pytest.raises(RecordingNotFound, match="cold"):
        RecordingArchive(hot, archive_roots=[cold]).path("nope")


def test_read_roots_pair_the_recorder_folder_with_its_cold_one(tmp_path):
    cfg = TieringConfig(pairs=(Pair(tmp_path / "h", tmp_path / "c"),
                               Pair(tmp_path / "other", tmp_path / "oc")),
                        archive_roots=(tmp_path / "extra",))
    assert cfg.read_roots(tmp_path / "h") == [tmp_path / "h", tmp_path / "c", tmp_path / "extra"]
    assert TieringConfig().read_roots(tmp_path / "h") == [tmp_path / "h"]


# --- the mover --------------------------------------------------------------------------


def test_a_move_copies_verifies_then_deletes(hot, cold):
    src = blob(hot, "r1", 3 * 1024 * 1024 + 17, checksum=True)
    digest, mtime = sha(src), src.stat().st_mtime
    result = move_recording(src, cold, chunk=1024 * 1024)
    dst = cold / "r1.hdf5"
    assert result.action == "moved" and result.dst == dst and result.bytes == dst.stat().st_size
    assert not src.exists() and not sidecar_path(src).exists()
    assert sha(dst) == digest == read_sidecar(dst)
    assert dst.stat().st_mtime == pytest.approx(mtime)  # the age rules keep working
    assert not list(cold.glob("*.partial")) and not list(hot.glob("*.lock"))


def test_a_move_without_a_checksum_writes_one(hot, cold):
    src = blob(hot, "r2")
    digest = sha(src)
    move_recording(src, cold)
    assert read_sidecar(cold / "r2.hdf5") == digest
    assert (cold / "r2.hdf5.sha256").read_text() == f"{digest}  r2.hdf5\n"  # sha256sum -c


def test_a_source_that_does_not_match_its_checksum_is_left_alone(hot, cold):
    src = blob(hot, "bad", checksum=True)
    with open(src, "r+b") as f:
        f.write(b"\x00\x01\x02")
    with pytest.raises(MoveError, match="does not match its own checksum"):
        move_recording(src, cold)
    assert src.exists() and not (cold / "bad.hdf5").exists()
    assert not list(cold.glob("*.partial"))


def test_the_live_recording_is_never_moved(hot, cold):
    src = blob(hot, "live")
    lock = FileLock(src)
    assert lock.acquire()
    try:
        assert in_use(src)
        with pytest.raises(MoveError, match="in use"):
            move_recording(src, cold)
        assert candidates([Pair(hot, cold)]) == []
    finally:
        lock.release()
    with pytest.raises(MoveError, match="being recorded"):
        move_recording(src, cold, live_names=["live"])
    assert src.exists() and not (cold / "live.hdf5").exists()


def test_a_recently_modified_file_is_not_moved(hot, cold):
    src = blob(hot, "fresh", age_s=60)
    with pytest.raises(MoveError, match="modified"):
        move_recording(src, cold, min_age_s=600)
    assert [c.path.name for c in candidates([Pair(hot, cold)], min_age_s=600)] == []


def test_a_different_file_at_the_destination_is_never_overwritten(hot, cold):
    src = blob(hot, "dup")
    other = blob(cold, "dup")
    before = sha(other)
    with pytest.raises(MoveError, match="different file"):
        move_recording(src, cold)
    assert src.exists() and sha(other) == before


def test_an_identical_file_at_the_destination_just_retires_the_source(hot, cold):
    src = blob(hot, "same", checksum=True)
    cold.mkdir()
    (cold / "same.hdf5").write_bytes(src.read_bytes())
    result = move_recording(src, cold)
    assert result.action == "deduplicated" and not src.exists()
    assert read_sidecar(cold / "same.hdf5") == sha(cold / "same.hdf5")


def test_only_hdf5_files_directly_in_the_hot_folder_are_candidates(hot, cold):
    blob(hot, "rec")
    blob(hot / "snapshots", "still")  # a subfolder: never touched
    (hot / "notes.txt").write_text("x")
    (hot / "rec.hdf5.sha256").write_text("x")
    assert [c.path.name for c in candidates([Pair(hot, cold)])] == ["rec.hdf5"]
    with pytest.raises(MoveError, match="not a recording"):
        move_recording(hot / "snapshots" / "still.hdf5", cold, hot=hot)


# --- the rules -----------------------------------------------------------------------------


def at(hour: int) -> float:
    """Today at `hour`:00 local, epoch seconds."""
    return dt.datetime.combine(dt.date.today(), dt.time(hour)).timestamp()


def test_the_routine_pass_moves_what_is_older_than_age_days(hot, cold):
    now = at(4)
    blob(hot, "old", age_s=100 * DAY, now=now)
    blob(hot, "recent", age_s=10 * DAY, now=now)
    cfg = TieringConfig(enabled=True, pairs=(Pair(hot, cold),), age_days=90, routine_hour=3)
    plenty = lambda p: (10 ** 15, 10 ** 15)  # noqa: E731 -- free space is no part of the routine
    t = Tiering(cfg, usage=plenty, clock=lambda: now)
    try:
        assert t.tick(recording=True) is None  # waits for no recording
        assert t.tick(recording=False) == "routine"
        report = t.wait(10)
        assert [m.name for m in report.moved] == ["old"]
        assert (cold / "old.hdf5").exists() and (hot / "recent.hdf5").exists()
        assert t.last_routine == dt.date.today() and t.state == "idle"
        assert t.tick(recording=False) is None  # once a day
    finally:
        t.close()


def test_the_routine_pass_waits_for_its_hour(hot, cold):
    now = at(2)
    blob(hot, "old", age_s=100 * DAY, now=now)
    cfg = TieringConfig(enabled=True, pairs=(Pair(hot, cold),), routine_hour=3)
    t = Tiering(cfg, usage=lambda p: (900, 1000), clock=lambda: now)
    assert t.tick(recording=False) is None
    t.close()


@pytest.mark.parametrize("hour, due", [(3, True), (6, True), (7, False), (15, False), (23, False)])
def test_the_routine_pass_runs_only_in_its_window(hot, cold, hour, due):
    # 2026-12-08: a node started at 15:16 began the whole pass at once. Started (or
    # restarted) outside routine_hour .. routine_hour + routine_window_h, it waits.
    now = at(hour)
    blob(hot, "old", age_s=100 * DAY, now=now)
    cfg = TieringConfig(enabled=True, pairs=(Pair(hot, cold),), routine_hour=3, routine_window_h=4)
    t = Tiering(cfg, usage=lambda p: (900, 1000), clock=lambda: now)
    try:
        assert (t.tick(recording=False) == "routine") is due
        if due:
            t.wait(10)
    finally:
        t.close()


def test_the_routine_window_may_run_past_midnight(hot, cold):
    cfg = TieringConfig(enabled=True, pairs=(Pair(hot, cold),), routine_hour=22, routine_window_h=4)
    t = Tiering(cfg, usage=lambda p: (900, 1000))
    try:
        on = lambda h: t.in_routine_window(dt.datetime.combine(dt.date.today(), dt.time(h)))  # noqa: E731
        assert [h for h in range(24) if on(h)] == [0, 1, 22, 23]
    finally:
        t.close()


def fake_disk(hot: Path, *, total: int, base: int):
    """The hot disk: `base` bytes of other things plus whatever is in `hot`. Anything
    else (the cold folder) has room to spare."""
    def usage(path):
        if Path(path).resolve() == hot.resolve():
            used = base + sum(p.stat().st_size for p in hot.glob("*.hdf5"))
            return total - used, total
        return 10 ** 15, 10 ** 15
    return usage


def test_low_space_moves_oldest_first_until_low_free_plus_margin(hot, cold):
    now = at(12)
    for i, name in enumerate(["d", "c", "b", "a"]):  # a is oldest
        blob(hot, name, 100, age_s=(i + 2) * DAY, now=now)
    usage = fake_disk(hot, total=1000, base=600)  # 0 free
    cfg = TieringConfig(enabled=True, pairs=(Pair(hot, cold),), low_free=0.10, margin=0.02,
                        age_days=90, routine_hour=0)
    t = Tiering(cfg, usage=usage, clock=lambda: now)
    try:
        assert t.tick(recording=True) == "low_space"  # allowed during a recording
        report = t.wait(10)
        # 100 free (10%) after one is not enough; 200 (20%) after two is >= 12%.
        assert [m.name for m in report.moved] == ["a", "b"]
        assert sorted(p.name for p in hot.glob("*.hdf5")) == ["c.hdf5", "d.hdf5"]
    finally:
        t.close()


def test_low_space_never_moves_todays_files_or_the_live_one(hot, cold):
    now = at(12)
    blob(hot, "today", 100, age_s=3600, now=now)
    blob(hot, "live", 100, age_s=2 * DAY, now=now)
    blob(hot, "yesterday", 100, age_s=DAY, now=now)
    usage = fake_disk(hot, total=1000, base=750)
    cfg = TieringConfig(enabled=True, pairs=(Pair(hot, cold),), routine_hour=23)
    t = Tiering(cfg, usage=usage, clock=lambda: now, live_name=lambda: "live")
    try:
        assert t.tick(recording=True) == "low_space"
        assert [m.name for m in t.wait(10).moved] == ["yesterday"]
        # Still low, and nothing left that may go: said, not looped on.
        assert t.tick(recording=True) is None
        assert "only today's" in t.last_error
        assert (hot / "today.hdf5").exists() and (hot / "live.hdf5").exists()
    finally:
        t.close()


def test_nothing_moves_on_its_own_when_tiering_is_disabled(hot, cold):
    blob(hot, "old", age_s=400 * DAY)
    t = Tiering(TieringConfig(pairs=(Pair(hot, cold),)), usage=lambda p: (0, 1000))
    assert t.tick(recording=False) is None
    assert (hot / "old.hdf5").exists()


def test_free_target_parsing():
    assert FreeTarget.parse("0.12") == FreeTarget(fraction=0.12)
    assert FreeTarget.parse("200G") == FreeTarget(bytes=200 * 10 ** 9)
    assert FreeTarget.parse("200GB") == FreeTarget(bytes=200 * 10 ** 9)
    assert FreeTarget.parse("50") == FreeTarget(bytes=50 * 10 ** 9)
    assert FreeTarget(fraction=0.1).met(100, 1000) and not FreeTarget(fraction=0.1).met(99, 1000)


# --- lumi-archive-move ---------------------------------------------------------------------


def test_the_command_dry_run_changes_nothing_then_moves(hot, cold, capsys):
    blob(hot, "old", 500, age_s=100 * DAY)
    blob(hot, "new", 500, age_s=DAY)
    pair = f"{hot}:{cold}"
    assert tiering.cli(["--pair", pair, "--older-than", "30", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "1 recording(s) to move" in out and "old.hdf5" in out and "new.hdf5" not in out
    assert (hot / "old.hdf5").exists() and not cold.exists()

    assert tiering.cli(["--pair", pair, "--older-than", "30"]) == 0
    assert (cold / "old.hdf5").exists() and not (hot / "old.hdf5").exists()
    assert (hot / "new.hdf5").exists()


def test_the_command_skips_a_file_being_written(hot, cold, capsys):
    src = blob(hot, "live", age_s=100 * DAY)
    lock = FileLock(src)
    lock.acquire()
    try:
        assert tiering.cli(["--pair", f"{hot}:{cold}", "--older-than", "1"]) == 0
        assert "0 recording(s) to move" in capsys.readouterr().out
        assert src.exists()
    finally:
        lock.release()


# --- settings -------------------------------------------------------------------------------


def test_the_example_settings_match_the_code_defaults():
    from dynaconf import Dynaconf
    from lumi.path import CONFIG_PATH
    example = TieringConfig.from_settings(Dynaconf(settings_files=[str(CONFIG_PATH / "settings.example.toml")]))
    assert example == TieringConfig()  # disabled, no pairs: today's behaviour


def test_pairs_are_read_from_settings(tmp_path):
    from dynaconf import Dynaconf
    toml = tmp_path / "s.toml"
    toml.write_text('[storage.tiering]\nenabled = true\nage_days = 30\n'
                    'pairs = [{ hot = "/a/hot", cold = "/b/cold" }]\n')
    cfg = TieringConfig.from_settings(Dynaconf(settings_files=[str(toml)]))
    assert cfg.enabled and cfg.age_days == 30.0 and cfg.pairs == (Pair(Path("/a/hot"), Path("/b/cold")),)
    assert cfg.low_free == 0.10  # the rest default


# --- the recorder near a full disk ------------------------------------------------------------


class FakeCamera:
    target = "camera"

    def __init__(self, dims=(540, 720), fps=5.0) -> None:
        self.state = CameraState(frame_dims=list(dims), fps=fps, is_streaming=True)
        self.callback = None

    async def get_state(self):
        return self.state

    async def on_frame(self, cb):
        self.callback = cb

    async def unsubscribe_stream(self):
        self.callback = None


class FrameMeta:
    def __init__(self, i: int) -> None:
        self.time, self.frame_idx = time.time(), i


class Disk:
    """Free space the test sets by hand."""

    def __init__(self, free: int, total: int = 10 ** 12) -> None:
        self.free, self.total = free, total

    def __call__(self, _path):
        return self.free, self.total

    def fraction(self, f: float) -> None:
        self.free = int(f * self.total)


def recorder(tmp_path, disk: Disk, **cfg) -> tuple[StorageHandler, FakeCamera]:
    camera = FakeCamera()
    handler = StorageHandler({"camera": camera}, root_folder=str(tmp_path),
                             tiering=TieringConfig(**cfg), usage=disk)
    return handler, camera


async def test_a_recording_that_would_not_fit_is_refused_before_its_file_exists(tmp_path):
    disk = Disk(int(0.06 * 10 ** 12))  # 60 GB of 1 TB
    handler, _ = recorder(tmp_path, disk)
    # 540 x 720 x 2 B x 5 fps x 2 h = 28 GB: 3.2% would be left, under 5%.
    status = await handler.start_recording(StorageRequest(project_name="big", save_frame=True))
    assert not status.ok and "not enough disk space" in status.message and "28.4 GB" in status.message
    assert list(tmp_path.iterdir()) == []  # no file, no lock
    # Ten minutes fits.
    status = await handler.start_recording(StorageRequest(project_name="short", save_frame=True,
                                                          expected_duration_s=600))
    assert status.ok, status.message
    await handler.stop_recording(Empty())
    await handler.wait_checksums()


async def test_the_guard_off_starts_regardless(tmp_path):
    handler, _ = recorder(tmp_path, Disk(10 ** 9), guard=False)
    assert (await handler.start_recording(StorageRequest(project_name="x", save_frame=True))).ok
    await handler.stop_recording(Empty())
    await handler.wait_checksums()


async def test_frames_stop_under_frames_off_and_resume_over_frames_on(tmp_path):
    import numpy as np
    disk = Disk(int(0.5 * 10 ** 12))
    handler, camera = recorder(tmp_path, disk)
    assert (await handler.start_recording(StorageRequest(project_name="g", save_frame=True,
                                                         expected_duration_s=60))).ok
    handler._frame_limit = None
    frame = np.zeros((540, 720), np.uint16)

    async def frames(n: int) -> None:
        for i in range(n):
            await camera.callback(FrameMeta(i), frame)
        handler._executor.submit(lambda: None).result()

    handler.update_disk(disk.free, disk.total)
    await frames(2)
    for f, paused in ((0.08, False), (0.015, True), (0.025, True), (0.035, False)):
        disk.fraction(f)
        handler.update_disk(disk.free, disk.total)
        assert handler.frames_paused is paused, f
        assert handler.readout().frames_paused is paused
        await frames(1)
    assert handler.readout().disk.level == "critical"
    assert handler.dropped["frames_paused"] == 2
    await handler.stop_recording(Empty())
    await handler.wait_checksums()
    with open_recording(tmp_path / "g.hdf5") as rec:
        assert rec.b.n_frames() == 4
        kinds = list(rec.events()["kind"])
    assert kinds.count("disk_space") == 3  # low, frames_off, critical: each change once
    assert "frames_paused" in kinds and "frames_resumed" in kinds and "dropped" in kinds


async def test_a_full_disk_drops_the_write_and_the_recording_goes_on(tmp_path):
    import numpy as np
    handler, camera = recorder(tmp_path, Disk(int(0.5 * 10 ** 12)))
    assert (await handler.start_recording(StorageRequest(project_name="full", save_frame=True,
                                                         expected_duration_s=60))).ok
    handler._frame_limit = None

    def no_space(*_args):
        raise OSError(errno.ENOSPC, "No space left on device")

    handler.writer.add_frame = no_space
    await camera.callback(FrameMeta(0), np.zeros((540, 720), np.uint16))
    handler._executor.submit(lambda: None).result()
    assert handler.disk_full and handler.frames_paused and handler.dropped["disk_full"] == 1
    assert handler.readout().disk_full
    await camera.callback(FrameMeta(1), np.zeros((540, 720), np.uint16))  # paused: not tried
    assert handler.dropped["frames_paused"] == 1
    status = await handler.stop_recording(Empty())
    assert status.ok
    await handler.wait_checksums()
    with open_recording(tmp_path / "full.hdf5") as rec:
        assert "disk_full" in list(rec.events()["kind"])


def test_disk_full_is_recognised_in_h5pys_words():
    assert is_disk_full(OSError(errno.ENOSPC, "x"))
    assert is_disk_full(OSError("Can't write data (file write failed: errno = 28, "
                                "error message = 'No space left on device')"))
    assert not is_disk_full(OSError(errno.EACCES, "Permission denied"))


async def test_a_stopped_recording_gets_its_checksum_and_its_lock_goes(tmp_path):
    handler, _ = recorder(tmp_path, Disk(int(0.5 * 10 ** 12)))
    assert (await handler.start_recording(StorageRequest(project_name="c", save_frame=True,
                                                         expected_duration_s=60))).ok
    path = tmp_path / "c.hdf5"
    assert in_use(path)  # nothing may move it while it is written
    await handler.stop_recording(Empty())
    await handler.wait_checksums()
    assert read_sidecar(path) == sha(path)
    assert not in_use(path) and not (tmp_path / "c.hdf5.lock").exists()


async def test_the_readout_reports_free_space_and_the_mover(tmp_path):
    disk = Disk(int(0.04 * 10 ** 12))
    handler, _ = recorder(tmp_path, disk, enabled=True)
    await handler.check_disk()
    r = handler.readout()
    assert r.disk.level == "critical" and r.disk.free_fraction == 0.04
    assert r.disk.free_bytes == 40 * 10 ** 9 and r.disk.total_bytes == 10 ** 12
    assert r.tiering.enabled and r.tiering.state == "idle"
    assert handler.disk_check_interval() == 10.0
