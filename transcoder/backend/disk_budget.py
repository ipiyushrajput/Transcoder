"""Scratch-disk reservations shared by every VOD job on the server (AI-Transcoder parity).

A single free-space check at submit time let parallel jobs start together and fill the
work disk between them, so one job running out of space mid-encode could take the others
down with it. Now each job estimates the scratch it needs (source size x DISK_SPACE_FACTOR)
and reserves it before it encodes anything:

* it starts at once if the space is there, after subtracting what other live jobs have
  reserved but not yet written;
* it waits (logging why) if the space would be there once other jobs finish;
* it fails at once, saying how much it needs and how much exists, if it could never fit.

Reservations are flock'd files in ``<work_dir>/.disk-ledger``, so they vanish with a
process that dies. Adapted from AI-Transcoder ``hls_toolkit/disk_budget.py``.
"""
import fcntl
import json
import logging
import os
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Optional

_POLL_SECONDS = 5.0
_mutex = threading.Lock()


class DiskSpaceError(RuntimeError):
    pass


class DiskWaitCancelled(Exception):
    pass


def human(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(num) < 1024:
            return f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} PB"


def _used_bytes(path: Optional[str]) -> int:
    total = 0
    if not path:
        return 0
    for root, _, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


class DiskReservation:
    def __init__(self, fd: Optional[int], path: Optional[Path], nbytes: int):
        self._fd, self._path, self.nbytes = fd, path, nbytes

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            if self._path is not None:
                self._path.unlink()
        except FileNotFoundError:
            pass
        os.close(self._fd)
        self._fd = None


def _live_reservations(ledger: Path):
    live = []
    for entry in ledger.glob("*.json"):
        try:
            fd = os.open(str(entry), os.O_RDWR | os.O_NOFOLLOW)
        except FileNotFoundError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            try:
                data = json.loads(entry.read_text() or "{}")
                live.append((int(data.get("bytes", 0)), data.get("work_dir")))
            except (OSError, ValueError):
                pass
        else:
            try:
                entry.unlink()               # its owner is gone
            except FileNotFoundError:
                pass
        finally:
            os.close(fd)
    return live


def reserve(work_root, work_dir, needed_bytes: int, label: str = "",
            log: Callable[[str], None] = logging.info,
            should_abort: Optional[Callable[[], bool]] = None,
            max_wait_seconds: float = 1800.0,
            min_free_bytes: int = 1024 ** 3) -> DiskReservation:
    """Reserve `needed_bytes` of scratch on `work_root`'s filesystem (blocking)."""
    work_root = Path(work_root)
    needed = int(max(0, needed_bytes))
    min_free = int(max(0, min_free_bytes))
    ledger = work_root / ".disk-ledger"
    try:
        ledger.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        free = shutil.disk_usage(str(work_root)).free
        if needed + min_free > free:
            raise DiskSpaceError(f"Not enough scratch space on {work_root}: this job needs about "
                                 f"{human(needed)} and {human(free)} is free.")
        log(f"Disk reservations unavailable ({e}); checked free space only.")
        return DiskReservation(None, None, needed)

    started = time.monotonic()
    last_report = -1e9
    while True:
        if should_abort is not None and should_abort():
            raise DiskWaitCancelled("Cancelled while waiting for disk space")
        mutex = os.open(str(ledger / "ledger.lock"), os.O_RDWR | os.O_CREAT, 0o644)
        try:
            with _mutex:
                fcntl.flock(mutex, fcntl.LOCK_EX)
                free = shutil.disk_usage(str(work_root)).free
                others = _live_reservations(ledger)
                used = [_used_bytes(path) for _, path in others]
                outstanding = sum(max(0, r - u) for (r, _), u in zip(others, used))
                available = free - outstanding - min_free
                if needed <= available:
                    entry = ledger / f"{uuid.uuid4().hex}.json"
                    fd = os.open(str(entry), os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o644)
                    fcntl.flock(fd, fcntl.LOCK_EX)
                    os.write(fd, json.dumps({"bytes": needed, "work_dir": str(work_dir),
                                             "label": label, "pid": os.getpid()}).encode())
                    log(f"Reserved {human(needed)} of scratch on {work_root} ({human(free)} free, "
                        f"{human(outstanding)} held by {len(others)} other job(s)).")
                    return DiskReservation(fd, entry, needed)
                potential = free + sum(used) - min_free
                if needed > potential:
                    raise DiskSpaceError(
                        f"Not enough scratch space on {work_root}: this job needs about "
                        f"{human(needed)}, and even with every other job finished only "
                        f"{human(max(0, potential))} would be free (keeping {human(min_free)} "
                        f"spare). Free up space, point TRANSCODER_WORK_DIR at a larger disk, "
                        f"or lower DISK_SPACE_FACTOR.")
        finally:
            os.close(mutex)

        waited = time.monotonic() - started
        if waited >= max_wait_seconds:
            raise DiskSpaceError(f"Waited {waited / 60:.0f} min for {human(needed)} of scratch "
                                 f"space that other jobs are holding; gave up "
                                 f"(DISK_WAIT_SECONDS={max_wait_seconds:.0f}).")
        if waited - last_report >= 60:
            last_report = waited
            log(f"Waiting for disk space: need {human(needed)}, {human(max(0, available))} "
                f"available now; {len(others)} other job(s) are using the rest.")
        time.sleep(min(_POLL_SECONDS, max(0.1, max_wait_seconds - waited)))


__all__ = ["reserve", "DiskReservation", "DiskSpaceError", "DiskWaitCancelled", "human"]
