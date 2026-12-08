"""Recording storage tiering: a fast disk for recording, a big one for keeping.

New recordings are written to a *hot* folder on the SSD; old ones belong in a *cold*
folder on the HDD. This module is everything that moves them, and is shared by the
storage node (which moves on its own, when `storage.tiering.enabled`) and by the
`lumi-archive-move` command (which moves when someone asks):

- Where to look. A recording is named by its file stem only (growth.db keeps nothing
  else), so moving a file changes nothing anyone stored: RecordingArchive looks in the
  hot folder first, then its cold folder(s) -- see TieringConfig.read_roots.

- Checksums. A recording's sha256 is written beside it as `<name>.hdf5.sha256`
  (sha256sum's format, so `sha256sum -c` checks it by hand) once it is closed. It is
  what lets a move prove the copy is the file, and lets anyone prove it years later.

- Moving one file: copy to `<cold>/<name>.hdf5.partial` while hashing the source,
  fsync, read the copy back and hash it, then link it to its final name (which cannot
  replace an existing file, unlike rename), and only then delete the source. A crash
  anywhere leaves at worst a stray .partial and the source intact; never a half file
  under a recording's name and never a source deleted before its copy is proven.

- Who may be moved. Only `*.hdf5` files directly in a hot folder -- never a subfolder,
  so the experiment's `snapshots/` beside the recordings is safe -- and never the file
  being written. The writer holds an flock on `<name>.hdf5.lock` for as long as the
  file is open (and until its checksum is written); a move takes the same lock, so a
  recording, a node's move and a command-line move can never touch the same file at
  once, across processes. The kernel drops an flock when its process dies, so a crash
  cannot leave a file locked forever. As a second guard, for files written by
  anything that does not take the lock, a file modified in the last few minutes is not
  moved by default.

- Rules. Routine: once a day, recordings older than `age_days` go to the cold
  folder whatever the free space. Low space: when a hot folder's disk is below
  `low_free`, the oldest recordings go -- newer ones too, but never one modified today
  -- until it is back above `low_free + margin`. The routine pass waits for no
  recording to be running; the low-space pass does not, since freeing space in the
  middle of a deposition is exactly what it is for.

The copy runs on its own thread at the lowest CPU and I/O priority the kernel offers
(best effort, Linux only), in chunks, so a recording on the same disk wins every
contest for it.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import ctypes
import datetime as _dt
import errno
import hashlib
import logging
import os
import platform
import shutil
import sys
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

try:  # flock is POSIX; on Windows the lock is a no-op and the age guard is all there is.
    import fcntl
except ImportError:  # pragma: no cover - not on the lab's Linux machines
    fcntl = None  # type: ignore[assignment]

log = logging.getLogger(__name__)

SUFFIX = ".hdf5"
#: Copy and hash this much at a time: big enough to stream at disk speed, small enough
#: that a cancel (the node shutting down) is noticed within a fraction of a second.
CHUNK_BYTES = 8 * 1024 * 1024
#: A cold folder must keep this much free after a copy; a full archive disk is a
#: worse problem than a hot one that stays a little fuller.
COLD_RESERVE_BYTES = 1024 ** 3
#: A file the node failed to move is not tried again for this long: a damaged file or
#: a full archive disk would otherwise be re-read every check.
RETRY_FAILED_S = 3600.0
#: The fastest the RHEED camera runs, fps: the frame rate assumed when it does not say.
MAX_CAMERA_FPS = 30.0
#: Disk levels, from best to worst; StorageReadout.disk.level carries one.
LEVELS = ("ok", "low", "critical", "frames_off")


# --- configuration -----------------------------------------------------------------


@dataclass(frozen=True)
class Pair:
    """A hot folder (where recordings are written) and the cold folder its old ones go to."""

    hot: Path
    cold: Path

    @classmethod
    def parse(cls, text: str) -> "Pair":
        """`hot:cold`, as `lumi-archive-move --pair` takes it."""
        hot, sep, cold = text.partition(":")
        if not sep or not hot or not cold:
            raise ValueError(f"a pair is hot:cold, not {text!r}")
        return cls(Path(hot).expanduser(), Path(cold).expanduser())


@dataclass
class TieringConfig:
    """`[storage.tiering]`. Every key has a default, so a settings.toml without the
    section (every one written before it existed) behaves as before: nothing moves on
    its own and only the recorder's own folder is searched."""

    #: The node moves recordings on its own (routine and low-space passes). Off, the
    #: folders below are still searched and are what lumi-archive-move uses.
    enabled: bool = False
    pairs: tuple[Pair, ...] = ()
    #: More folders searched for recordings, read-only: never written or moved from.
    archive_roots: tuple[Path, ...] = ()
    age_days: float = 90.0
    #: Local hour from which the day's routine pass may run...
    routine_hour: int = 3
    #: ...and for how many hours after it: a node started (or restarted) outside the
    #: window waits for the next one, rather than moving in the working day
    #: (2026-12-08: a 15:16 start began a 340 GB pass at once). A pass a recording
    #: stopped picks up again within the window; a missed day, the next night.
    routine_window_h: float = 4.0
    low_free: float = 0.10
    margin: float = 0.02
    #: A recording is refused if its estimated size would leave less than this free.
    #: Also the "critical" level.
    start_floor: float = 0.05
    frames_off: float = 0.02
    frames_on: float = 0.03
    check_every_s: float = 60.0
    #: The deposition protections (pre-start check, frames off, warnings). Independent
    #: of `enabled`: they only act near a full disk, where recording blind is worse.
    guard: bool = True
    #: The size estimate for a recording whose caller gave no expected_duration_s.
    default_expected_duration_s: float = 7200.0
    #: Bytes kept per raw frame byte. 1.0 = as if uncompressed, an upper bound:
    #: bitshuffle+zstd typically halves a RHEED frame, but a noisy one much less.
    frame_bytes_ratio: float = 1.0
    #: Everything that is not a frame or a detection pattern -- log rows, integration
    #: traces, events -- per hour of recording.
    other_bytes_per_hour: float = 200e6
    #: A file modified this recently is not moved (the guard for writers that do not
    #: take the lock -- the v1 recorder, a copy in progress).
    min_age_s: float = 600.0

    @classmethod
    def from_settings(cls, s=None) -> "TieringConfig":
        if s is None:
            from lumi.config import settings as s
        t = s.get("storage.tiering", None) or {}
        get = (lambda k, d: t.get(k, d)) if hasattr(t, "get") else (lambda k, d: d)
        d = cls()
        pairs = []
        for p in get("pairs", []) or []:
            if isinstance(p, str):
                pairs.append(Pair.parse(p))
            else:
                pairs.append(Pair(Path(p["hot"]).expanduser(), Path(p["cold"]).expanduser()))
        return cls(
            enabled=bool(get("enabled", d.enabled)),
            pairs=tuple(pairs),
            archive_roots=tuple(Path(r).expanduser() for r in (get("archive_roots", []) or [])),
            **{k: type(getattr(d, k))(get(k, getattr(d, k)))
               for k in ("age_days", "routine_hour", "routine_window_h", "low_free", "margin", "start_floor",
                         "frames_off", "frames_on", "check_every_s", "guard",
                         "default_expected_duration_s", "frame_bytes_ratio",
                         "other_bytes_per_hour", "min_age_s")},
        )

    def pairs_for(self, hot: str | Path) -> list[Pair]:
        h = _resolved(hot)
        return [p for p in self.pairs if _resolved(p.hot) == h]

    def read_roots(self, hot: str | Path) -> list[Path]:
        """Where recordings are looked for, in order: the folder the recorder writes,
        its cold folder(s), then the extra read-only folders. A name in more than one
        is the first one's."""
        out: list[Path] = []
        for root in (Path(hot), *(p.cold for p in self.pairs_for(hot)), *self.archive_roots):
            if all(_resolved(root) != _resolved(r) for r in out):
                out.append(root)
        return out

    def level(self, fraction: float | None) -> str:
        """ok / low / critical / frames_off for a free fraction; "unknown" if None."""
        if fraction is None:
            return "unknown"
        if fraction < self.frames_off:
            return "frames_off"
        if fraction < self.start_floor:
            return "critical"
        if fraction < self.low_free:
            return "low"
        return "ok"


def _resolved(p: str | Path) -> Path:
    try:
        return Path(p).expanduser().resolve()
    except OSError:
        return Path(p).expanduser().absolute()


# --- disk space ---------------------------------------------------------------------


def disk_usage(path: str | Path) -> tuple[int, int]:
    """(free, total) bytes of the filesystem holding `path` (or its nearest existing
    parent). Free is what an unprivileged process may still write (statvfs f_bavail),
    which on ext4 is ~5% less than the raw free count -- the root reserve."""
    p = Path(path)
    while not p.exists() and p.parent != p:
        p = p.parent
    u = shutil.disk_usage(p)
    return int(u.free), int(u.total)


def estimate_bytes(cfg: TieringConfig, *, duration_s: float | None, frame_shape=None,
                   fps: float | None = None, frame_rate_limit: float = 5.0,
                   pattern_shape=None, detection_rate: float = 0.0) -> int:
    """What a recording is expected to take on disk.

    Frames: rows x cols x 2 bytes (uint16) at the rate storage keeps them -- the
    camera's fps (MAX_CAMERA_FPS if it does not say) capped at the recorder's limit --
    times `frame_bytes_ratio`. Detection patterns the same, at the detection rate
    (never above the camera's). Everything else at `other_bytes_per_hour`. Over
    `duration_s`, or the configured default.
    """
    seconds = float(duration_s if duration_s else cfg.default_expected_duration_s)
    camera = float(fps) if fps and fps > 0 else MAX_CAMERA_FPS
    per_s = cfg.other_bytes_per_hour / 3600.0
    if frame_shape:
        rate = min(camera, frame_rate_limit)
        per_s += int(frame_shape[0]) * int(frame_shape[1]) * 2 * rate * cfg.frame_bytes_ratio
    if pattern_shape and detection_rate > 0:
        rate = min(camera, detection_rate)
        per_s += int(pattern_shape[0]) * int(pattern_shape[1]) * 2 * rate * cfg.frame_bytes_ratio
    return int(per_s * seconds)


# --- locks: who is using a file -----------------------------------------------------


def lock_path(path: Path) -> Path:
    return path.with_name(path.name + ".lock")


class FileLock:
    """An exclusive, non-blocking flock on `<file>.lock`, held by whoever is writing
    or moving the file. A lock file rather than the .hdf5 itself: HDF5 takes its own
    flock on the file it opens, and two flocks on one file from different descriptors
    conflict even within a process, so locking the .hdf5 would stop h5py opening it."""

    def __init__(self, target: str | Path) -> None:
        self.path = lock_path(Path(target))
        self._fd: int | None = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def acquire(self) -> bool:
        if self._fd is not None:
            return True
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(fd)
                return False
        self._fd = fd
        try:
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()} {platform.node()}\n".encode())
        except OSError:
            pass  # the lock is what matters, not the note of who holds it
        return True

    def release(self) -> None:
        """Remove the lock file and let go. Removed while still held, so nobody can
        take a lock on a file that is about to vanish and think they hold the live one."""
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass
        os.close(fd)


def in_use(path: Path) -> bool:
    """Someone holds `path`'s lock: it is being recorded, checksummed or moved."""
    lock = lock_path(path)
    if fcntl is None or not lock.exists():
        return False
    try:
        fd = os.open(lock, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


# --- checksums -----------------------------------------------------------------------


def sidecar_path(path: Path) -> Path:
    return path.with_name(path.name + ".sha256")


def file_sha256(path: Path, *, chunk: int = CHUNK_BYTES, cancel: threading.Event | None = None) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(chunk):
            if cancel is not None and cancel.is_set():
                raise MoveError("cancelled")
            h.update(block)
    return h.hexdigest()


def read_sidecar(path: Path) -> str | None:
    """The digest recorded beside `path`, or None if there is none (or it is garbled)."""
    try:
        text = sidecar_path(path).read_text().strip()
    except OSError:
        return None
    digest = text.split()[0].lower() if text else ""
    return digest if len(digest) == 64 and all(c in "0123456789abcdef" for c in digest) else None


def write_sidecar(path: Path, digest: str) -> Path:
    """`<digest>  <name>` beside `path`, written whole or not at all."""
    out = sidecar_path(path)
    tmp = out.with_name(out.name + ".tmp")
    with open(tmp, "w") as f:
        f.write(f"{digest}  {path.name}\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, out)
    return out


def checksum_recording(path: str | Path) -> str:
    """Hash a closed recording and write its sidecar. Run off the event loop."""
    path = Path(path)
    t0 = time.monotonic()
    digest = file_sha256(path)
    write_sidecar(path, digest)
    log.info("sha256 of %s: %s (%.1f s)", path.name, digest, time.monotonic() - t0)
    return digest


# --- low priority ---------------------------------------------------------------------

#: ioprio_set's syscall number by machine; absent = not attempted.
_IOPRIO_SET = {"x86_64": 251, "amd64": 251, "aarch64": 30, "arm64": 30, "i386": 289, "i686": 289}
_IOPRIO_WHO_PROCESS = 1
_IOPRIO_CLASS_IDLE = 3
_IOPRIO_CLASS_SHIFT = 13


def lower_priority() -> None:
    """Make the calling thread as polite as the kernel allows: nice 19, and the idle
    I/O class (it gets the disk only when nobody else wants it). Linux applies both
    per thread, which is why the mover gets a thread of its own -- a shared pool
    thread would carry the low priority into unrelated work. Best effort: anything
    that fails is left as it is."""
    tid = threading.get_native_id()
    try:
        os.setpriority(os.PRIO_PROCESS, tid, 19)
    except (AttributeError, OSError):
        pass
    number = _IOPRIO_SET.get(platform.machine().lower())
    if number is None or not hasattr(ctypes, "CDLL"):
        return
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.syscall(number, _IOPRIO_WHO_PROCESS, tid, _IOPRIO_CLASS_IDLE << _IOPRIO_CLASS_SHIFT)
    except Exception:
        pass


def low_priority_executor(name: str) -> concurrent.futures.ThreadPoolExecutor:
    """One dedicated, low-priority worker thread."""
    return concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix=name,
                                                 initializer=lower_priority)


# --- moving one file -----------------------------------------------------------------


class MoveError(Exception):
    """A move that was refused or failed; the source is untouched."""


@dataclass
class MoveResult:
    name: str
    src: Path
    dst: Path
    bytes: int
    seconds: float = 0.0
    #: moved | deduplicated (an identical copy was already there; the source was
    #: removed) | would_move (dry run)
    action: str = "moved"
    sha256: str | None = None

    def describe(self) -> str:
        return (f"{self.name}: {self.action} {self.src} -> {self.dst} "
                f"({self.bytes / 1e9:.2f} GB, {self.seconds:.1f} s)")


def movable(path: Path, hot: Path) -> bool:
    """A `*.hdf5` regular file directly in `hot` -- nothing else is ever moved."""
    return (path.suffix == SUFFIX and path.parent == hot and path.is_file()
            and not path.is_symlink())


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _drop_cache(fd: int) -> None:
    """Ask the kernel to forget the copy's pages, so reading it back reads the disk and
    not the memory it was just written from. Best effort."""
    try:
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    except (AttributeError, OSError):
        pass


def move_recording(src: str | Path, cold: str | Path, *, min_age_s: float = 0.0,
                   live_names: Iterable[str] = (), cancel: threading.Event | None = None,
                   chunk: int = CHUNK_BYTES, now: float | None = None,
                   usage: Callable[[Path], tuple[int, int]] = disk_usage,
                   hot: str | Path | None = None) -> MoveResult:
    """Move one recording (and its checksum) from its hot folder to `cold`: copy,
    verify, then delete. Raises MoveError, with the source untouched, if it may not or
    could not be moved. Given `hot`, the file must be directly in it."""
    src, cold = Path(src), Path(cold)
    if hot is not None and _resolved(src.parent) != _resolved(hot):
        raise MoveError(f"{src} is not a recording file directly in {hot}")
    hot = src.parent
    if not movable(src, hot):
        raise MoveError(f"{src} is not a recording file")
    name = src.stem
    if name in set(live_names):
        raise MoveError(f"{name} is being recorded")
    lock = FileLock(src)
    if not lock.acquire():
        raise MoveError(f"{name} is in use (being recorded, checksummed or moved)")
    try:
        if not src.is_file():
            raise MoveError(f"{name} is gone (moved by someone else?)")
        st = src.stat()
        age = (now if now is not None else time.time()) - st.st_mtime
        if age < min_age_s:
            raise MoveError(f"{name} was modified {age / 60:.0f} min ago; it may still be "
                            f"being written (minimum age {min_age_s / 60:.0f} min)")
        if _resolved(cold) == _resolved(hot):
            raise MoveError(f"the cold folder is the hot one ({cold})")
        cold.mkdir(parents=True, exist_ok=True)
        dst = cold / src.name
        expected = read_sidecar(src)
        t0 = time.monotonic()

        if dst.exists():
            return _deduplicate(src, dst, expected, st.st_size, t0, cancel, chunk)

        free, _total = usage(cold)
        if free - st.st_size < COLD_RESERVE_BYTES:
            raise MoveError(f"not enough room in {cold}: {free / 1e9:.1f} GB free for "
                            f"{st.st_size / 1e9:.1f} GB")

        partial = cold / (src.name + ".partial")
        try:
            digest = _copy(src, partial, chunk, cancel)
            after = src.stat()
            if (after.st_size, after.st_mtime_ns) != (st.st_size, st.st_mtime_ns):
                raise MoveError(f"{name} changed while it was copied")
            if expected is not None and digest != expected:
                raise MoveError(f"{name} does not match its own checksum ({sidecar_path(src).name}): "
                                "the file changed after it was closed, or is damaged; left as it is")
            copied = _hash_back(partial, chunk, cancel)
            if copied != digest:
                raise MoveError(f"the copy of {name} in {cold} does not match the original")
            os.utime(partial, ns=(st.st_atime_ns, st.st_mtime_ns))
            try:
                shutil.copymode(src, partial)
            except OSError:
                pass
            _place(partial, dst)
        finally:
            partial.unlink(missing_ok=True)
        _fsync_dir(cold)
        write_sidecar(dst, digest)
        src.unlink()
        sidecar_path(src).unlink(missing_ok=True)
        _fsync_dir(hot)
        result = MoveResult(name, src, dst, st.st_size, time.monotonic() - t0, "moved", digest)
        log.info("archived %s", result.describe())
        return result
    finally:
        lock.release()


def _copy(src: Path, partial: Path, chunk: int, cancel) -> str:
    """Copy `src` to `partial`, fsynced, returning the source's sha256 as read."""
    h = hashlib.sha256()
    with open(src, "rb") as fin, open(partial, "wb") as fout:
        while block := fin.read(chunk):
            if cancel is not None and cancel.is_set():
                raise MoveError("cancelled")
            h.update(block)
            fout.write(block)
        fout.flush()
        os.fsync(fout.fileno())
        _drop_cache(fout.fileno())
    return h.hexdigest()


def _hash_back(path: Path, chunk: int, cancel) -> str:
    with open(path, "rb") as f:
        _drop_cache(f.fileno())
    return file_sha256(path, chunk=chunk, cancel=cancel)


def _place(partial: Path, dst: Path) -> None:
    """Give the verified copy its name without ever replacing a file already there:
    link() fails if the name exists, where rename() would silently overwrite."""
    try:
        os.link(partial, dst)
    except FileExistsError:
        raise MoveError(f"{dst} appeared while copying; left both as they are") from None
    except OSError as exc:
        if exc.errno not in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV):
            raise
        # A filesystem without hard links: the check and the rename are not atomic,
        # but nothing else writes recordings into a cold folder.
        if dst.exists():
            raise MoveError(f"{dst} appeared while copying; left both as they are") from None
        os.rename(partial, dst)


def _deduplicate(src: Path, dst: Path, expected, size: int, t0: float, cancel, chunk) -> MoveResult:
    """The destination already has a file of this name: if it is the same bytes, the
    hot copy is redundant and goes; if not, nothing is touched."""
    name = src.stem
    source = file_sha256(src, chunk=chunk, cancel=cancel)
    if expected is not None and source != expected:
        raise MoveError(f"{name} does not match its own checksum; left as it is")
    there = file_sha256(dst, chunk=chunk, cancel=cancel)
    if there != source:
        raise MoveError(f"{dst} already exists and is a different file; left both as they are")
    if read_sidecar(dst) is None:
        write_sidecar(dst, source)
    src.unlink()
    sidecar_path(src).unlink(missing_ok=True)
    _fsync_dir(src.parent)
    result = MoveResult(name, src, dst, size, time.monotonic() - t0, "deduplicated", source)
    log.info("archived %s", result.describe())
    return result


# --- choosing what to move ----------------------------------------------------------


@dataclass
class Candidate:
    path: Path
    cold: Path
    size: int
    mtime: float
    hot: Path | None = None


@dataclass
class FreeTarget:
    """Stop once a disk has this much free: a fraction of it, or bytes."""

    fraction: float | None = None
    bytes: int | None = None

    @classmethod
    def parse(cls, text: str) -> "FreeTarget":
        """`0.12` (a fraction) or `200`, `200G`, `200GB` (gigabytes)."""
        t = text.strip().upper().removesuffix("B").removesuffix("G")
        value = float(t)
        if value <= 0:
            raise ValueError(f"not a free-space target: {text!r}")
        if value < 1 and not text.strip().upper().endswith(("G", "GB")):
            return cls(fraction=value)
        return cls(bytes=int(value * 1e9))

    def met(self, free: int, total: int) -> bool:
        if self.fraction is not None:
            return total > 0 and free / total >= self.fraction
        return free >= (self.bytes or 0)

    def __str__(self) -> str:
        return f"{self.fraction:.1%}" if self.fraction is not None else f"{(self.bytes or 0) / 1e9:g} GB"


def _local_date(t: float) -> _dt.date:
    return _dt.datetime.fromtimestamp(t).date()


def candidates(pairs: Iterable[Pair], *, live_names: Iterable[str] = (), min_age_s: float = 0.0,
               older_than_s: float | None = None, skip_today: bool = False,
               now: float | None = None) -> list[Candidate]:
    """What may be moved, oldest first: `*.hdf5` directly in each hot folder, not
    live, not in use, not modified in the last `min_age_s` -- and, as asked, older
    than `older_than_s` or not modified today (local date)."""
    now = time.time() if now is None else now
    live = set(live_names)
    today = _local_date(now)
    out: list[Candidate] = []
    for pair in pairs:
        hot = Path(pair.hot)
        if not hot.is_dir():
            continue
        for path in hot.iterdir():
            if not movable(path, hot) or path.stem in live:
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            if now - st.st_mtime < min_age_s:
                continue
            if older_than_s is not None and now - st.st_mtime < older_than_s:
                continue
            if skip_today and _local_date(st.st_mtime) >= today:
                continue
            if in_use(path):
                continue
            out.append(Candidate(path, Path(pair.cold), st.st_size, st.st_mtime, hot))
    out.sort(key=lambda c: (c.mtime, c.path.name))
    return out


def plan_until_free(found: list[Candidate], target: FreeTarget,
                    usage: Callable[[Path], tuple[int, int]] = disk_usage) -> list[Candidate]:
    """The oldest of `found`, per hot disk, that would bring each disk up to `target`
    (assuming each move frees its file's size). Disks already there contribute none."""
    by_disk: dict[int, list[Candidate]] = {}
    for c in found:
        by_disk.setdefault(_device(c.path.parent), []).append(c)
    picked: list[Candidate] = []
    for group in by_disk.values():
        free, total = usage(group[0].path.parent)
        for c in group:
            if target.met(free, total):
                break
            picked.append(c)
            if _device(c.cold) != _device(c.path.parent):
                free += c.size
    picked.sort(key=lambda c: (c.mtime, c.path.name))
    return picked


def _device(path: Path) -> int:
    p = Path(path)
    while not p.exists() and p.parent != p:
        p = p.parent
    return p.stat().st_dev


@dataclass
class PassReport:
    moved: list[MoveResult] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    stopped: str | None = None

    @property
    def bytes(self) -> int:
        return sum(m.bytes for m in self.moved)


def run_moves(plan: list[Candidate], *, target: FreeTarget | None = None,
              usage: Callable[[Path], tuple[int, int]] = disk_usage, min_age_s: float = 0.0,
              live_names: Callable[[], Iterable[str]] = lambda: (),
              should_stop: Callable[[], str | None] = lambda: None,
              cancel: threading.Event | None = None,
              on_start: Callable[[Candidate], None] = lambda c: None,
              on_done: Callable[[MoveResult | None, str | None], None] = lambda r, e: None) -> PassReport:
    """Move `plan` in order. With a `target`, each disk is re-measured before each of
    its moves and left alone once it has reached it. A failed move is reported and the
    pass goes on to the next file; `should_stop` (asked between files) ends it."""
    report = PassReport()
    for c in plan:
        if cancel is not None and cancel.is_set():
            report.stopped = "cancelled"
            break
        if (reason := should_stop()) is not None:
            report.stopped = reason
            break
        if target is not None and target.met(*usage(c.path.parent)):
            continue
        on_start(c)
        try:
            result = move_recording(c.path, c.cold, min_age_s=min_age_s, live_names=live_names(),
                                    cancel=cancel, usage=usage, hot=c.hot)
        except Exception as exc:  # one bad file must not stop the rest
            message = str(exc) if isinstance(exc, MoveError) else f"{type(exc).__name__}: {exc}"
            if message != "cancelled":
                log.warning("not archived: %s: %s", c.path.name, message)
            report.failed.append((c.path.name, message))
            on_done(None, message)
            if message == "cancelled":
                report.stopped = "cancelled"
                break
            continue
        report.moved.append(result)
        on_done(result, None)
    return report


# --- the node's mover ------------------------------------------------------------------


class Tiering:
    """The storage node's side: free space, and the routine and low-space passes run
    on a low-priority thread of their own. `tick()` is called by the node's disk check
    and never blocks: it starts a pass if one is due and none is running."""

    def __init__(self, cfg: TieringConfig, *, live_name: Callable[[], str | None] = lambda: None,
                 usage: Callable[[Path], tuple[int, int]] = disk_usage,
                 clock: Callable[[], float] = time.time) -> None:
        self.cfg = cfg
        self.live_name = live_name
        self.usage = usage
        self.clock = clock
        self._executor: concurrent.futures.ThreadPoolExecutor | None = None
        self._future: concurrent.futures.Future | None = None
        self._cancel = threading.Event()
        self.last_routine: _dt.date | None = None
        #: Status for StorageReadout.tiering; written by the mover thread.
        self.state = "idle"
        self.pass_kind: str | None = None
        self.moving: str | None = None
        self.last_move: str | None = None
        self.last_move_time: float | None = None
        self.last_error: str | None = None
        #: name -> when a move of it last failed (see RETRY_FAILED_S).
        self._failed: dict[str, float] = {}

    @property
    def busy(self) -> bool:
        return self._future is not None and not self._future.done()

    def _live(self) -> list[str]:
        name = self.live_name()
        return [name] if name else []

    def _retryable(self, found: list[Candidate], now: float) -> list[Candidate]:
        return [c for c in found if now - self._failed.get(c.path.name, -RETRY_FAILED_S) >= RETRY_FAILED_S]

    def low_pairs(self) -> list[Pair]:
        """Pairs whose hot disk is below `low_free`."""
        out = []
        for p in self.cfg.pairs:
            try:
                free, total = self.usage(p.hot)
            except OSError:
                continue
            if total > 0 and free / total < self.cfg.low_free:
                out.append(p)
        return out

    def tick(self, *, recording: bool) -> str | None:
        """Start whichever pass is due: "low_space", "routine", or None."""
        if not self.cfg.enabled or not self.cfg.pairs or self.busy:
            return None
        now = self.clock()
        low = self.low_pairs()
        if low:
            target = FreeTarget(fraction=self.cfg.low_free + self.cfg.margin)
            found = candidates(low, live_names=self._live(), min_age_s=self.cfg.min_age_s,
                               skip_today=True, now=now)
            found = self._retryable(found, now)
            plan = plan_until_free(found, target, self.usage)
            if not plan:
                message = ("disk below {:.0%} free and nothing left that may be moved "
                           "(only today's recordings, the live one, or ones that failed to "
                           "move in the last hour remain)").format(self.cfg.low_free)
                if self.last_error != message:
                    log.warning("%s", message)
                self.last_error = message
                return None
            self._start("low_space", plan, target, lambda: None)
            return "low_space"
        local = _dt.datetime.fromtimestamp(now)
        if (not recording and self.in_routine_window(local)
                and self.last_routine != local.date()):
            found = candidates(self.cfg.pairs, live_names=self._live(),
                               min_age_s=self.cfg.min_age_s,
                               older_than_s=self.cfg.age_days * 86400.0, now=now)
            found = self._retryable(found, now)
            if not found:
                self.last_routine = local.date()
                return None
            day = local.date()
            self._start("routine", found, None,
                        lambda: "a recording started" if self.live_name() else None, day)
            return "routine"
        return None

    def in_routine_window(self, local: _dt.datetime) -> bool:
        """Whether `local` is within routine_window_h hours from routine_hour."""
        since = (local.hour + local.minute / 60.0 - self.cfg.routine_hour) % 24.0
        return since < self.cfg.routine_window_h

    def _start(self, kind: str, plan, target, should_stop, day=None) -> None:
        if self._executor is None:
            self._executor = low_priority_executor("storage-tiering")
        log.info("%s pass: %d recording(s), %.1f GB", kind.replace("_", "-"), len(plan),
                 sum(c.size for c in plan) / 1e9)
        self.state, self.pass_kind = "moving", kind

        def on_start(c: Candidate) -> None:
            self.moving = c.path.name

        def on_done(result: MoveResult | None, error: str | None) -> None:
            name, self.moving = self.moving, None
            if result is not None:
                self.last_move, self.last_move_time = result.describe(), self.clock()
            elif error and error != "cancelled":
                self.last_error = f"{name}: {error}"
                if name:
                    self._failed[name] = self.clock()

        def job() -> PassReport:
            try:
                report = run_moves(plan, target=target, usage=self.usage,
                                   min_age_s=self.cfg.min_age_s, live_names=self._live,
                                   should_stop=should_stop, cancel=self._cancel,
                                   on_start=on_start, on_done=on_done)
                if kind == "routine" and report.stopped is None:
                    self.last_routine = day
                if kind == "low_space" and target is not None:
                    for hot in {c.path.parent for c in plan}:
                        if not target.met(*self.usage(hot)):
                            self.last_error = (f"moved {len(report.moved)} recording(s) but "
                                               f"{hot} is still below {target} free")
                log.info("%s pass done: %d moved (%.1f GB), %d not%s", kind.replace("_", "-"),
                         len(report.moved), report.bytes / 1e9, len(report.failed),
                         f"; stopped: {report.stopped}" if report.stopped else "")
                return report
            except Exception as exc:
                log.exception("the %s pass failed", kind)
                self.last_error = f"{type(exc).__name__}: {exc}"
                raise
            finally:
                self.state, self.pass_kind, self.moving = "idle", None, None

        self._future = self._executor.submit(job)

    def wait(self, timeout: float | None = None) -> PassReport | None:
        """Block until the pass in progress (if any) ends; for tests and shutdown."""
        future = self._future
        if future is None:
            return None
        return future.result(timeout)

    def close(self) -> None:
        """Stop a pass in progress at the next chunk (its partial copy is removed and
        the source kept) and let the thread go."""
        self._cancel.set()
        if self._executor is not None:
            self._executor.shutdown(wait=True, cancel_futures=True)
            self._executor = None


# --- lumi-archive-move -----------------------------------------------------------------


def _gb(n: int) -> str:
    return f"{n / 1e9:.2f} GB"


def cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="lumi-archive-move",
        description="Move recordings from the fast (hot) disk to the archive (cold) disk: "
                    "copy, verify the sha256, then delete. Pairs come from "
                    "[storage.tiering] in settings unless --pair is given.")
    parser.add_argument("--pair", action="append", default=[], metavar="HOT:COLD",
                        help="a hot folder and its archive folder (repeatable)")
    parser.add_argument("--older-than", type=float, metavar="DAYS",
                        help="only recordings last modified more than DAYS ago")
    parser.add_argument("--until-free", metavar="FRACTION_OR_GB",
                        help="oldest first until the hot disk has this free: 0.12 = 12%%, "
                             "200G = 200 GB")
    parser.add_argument("--min-age-minutes", type=float, default=None,
                        help="never move a file modified this recently (default from "
                             "settings, 10 min): the guard for writers that take no lock")
    parser.add_argument("--dry-run", action="store_true", help="list what would move; change nothing")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):  # the listing and the move log, in order
        sys.stdout.reconfigure(line_buffering=True)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")

    try:
        cfg = TieringConfig.from_settings()
    except Exception as exc:  # no settings.toml: --pair and the defaults still work
        if not args.pair:
            parser.error(f"cannot read settings ({exc}); give --pair HOT:COLD")
        cfg = TieringConfig()
    pairs = [Pair.parse(p) for p in args.pair] if args.pair else list(cfg.pairs)
    if not pairs:
        parser.error("no pairs: give --pair HOT:COLD or set storage.tiering.pairs")
    for p in pairs:
        if not p.hot.is_dir():
            parser.error(f"hot folder {p.hot} does not exist")
    min_age_s = (args.min_age_minutes * 60.0 if args.min_age_minutes is not None
                 else cfg.min_age_s)

    target = FreeTarget.parse(args.until_free) if args.until_free else None
    older = args.older_than
    if older is None and target is None:
        older = cfg.age_days
    found = candidates(pairs, min_age_s=min_age_s,
                       older_than_s=older * 86400.0 if older is not None else None)
    plan = plan_until_free(found, target) if target is not None else found

    for p in pairs:
        free, total = disk_usage(p.hot)
        print(f"{p.hot} -> {p.cold}: {_gb(free)} free of {_gb(total)} ({free / total:.1%})")
    rule = " and ".join(r for r in (f"older than {older:g} days" if older is not None else "",
                                    f"until {target} free" if target is not None else "") if r)
    print(f"{len(plan)} recording(s) to move ({rule}), {_gb(sum(c.size for c in plan))}:")
    for c in plan:
        print(f"  {c.path}  {_gb(c.size)}  modified {_dt.datetime.fromtimestamp(c.mtime):%Y-%m-%d %H:%M}"
              f"  -> {c.cold}")
    if args.dry_run or not plan:
        return 0

    cancel = threading.Event()
    report_box: dict = {}

    def work() -> None:
        lower_priority()
        report_box["r"] = run_moves(plan, target=target, min_age_s=min_age_s, cancel=cancel)

    worker = threading.Thread(target=work, name="archive-move")
    worker.start()
    try:
        while worker.is_alive():
            worker.join(0.5)
    except KeyboardInterrupt:
        print("interrupted: stopping after the current chunk (the source is kept)")
        cancel.set()
        worker.join()
    report: PassReport = report_box.get("r") or PassReport(stopped="interrupted")
    print(f"moved {len(report.moved)} ({_gb(report.bytes)}); {len(report.failed)} not moved"
          + (f"; stopped: {report.stopped}" if report.stopped else ""))
    for name, why in report.failed:
        print(f"  not moved: {name}: {why}")
    return 1 if report.failed else 0


def main() -> None:  # the console script
    raise SystemExit(cli())


if __name__ == "__main__":
    main()
