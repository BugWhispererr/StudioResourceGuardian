"""Machine-wide exclusive GPU lock built on flock(2).

Design:
- The lock is an advisory ``fcntl.flock(LOCK_EX)`` on a file. The kernel drops it when the last file descriptor for
  that open file is closed, so it is released on normal exit, crash, SIGKILL or OOM kill. Nothing has to clean up.
- The job's process inherits the locked descriptor. The lock is held while the wrapper OR the job is alive, so a job
  whose wrapper dies keeps the GPU reserved until the job itself ends (it is still using the GPU).
- ``extra_lock_files`` lets this lock cooperate with other flock-based GPU locks on the machine: they are taken too,
  always in sorted path order (no lock-order deadlock). Missing parent directories of extra locks are never created.
- Waiting polls with LOCK_NB, so a wait can time out, be cancelled, and report who holds the lock.
- A holder file (JSON) next to the lock is advisory only (for status display); the flock is the truth.
"""
from __future__ import annotations

import fcntl
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

from .core import STATE, cfg


def lock_path() -> Path:
    p = cfg()["gpu"].get("lock_file") or ""
    return Path(os.path.expanduser(p)) if p else STATE / "gpu.lock"


def holder_path(lock: Path | None = None) -> Path:
    lock = lock or lock_path()
    return lock.with_name(lock.name + ".holder.json")


def all_lock_paths() -> list[Path]:
    extra = [Path(os.path.expanduser(x)) for x in cfg()["gpu"].get("extra_lock_files", []) if x]
    return sorted({lock_path(), *extra}, key=str)


def _try(path: Path, own: bool):
    """Open and try-lock one file. Returns the fd, None if busy. Raises FileNotFoundError for a missing foreign dir."""
    if own:
        path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def read_holder(lock: Path | None = None) -> dict | None:
    try:
        return json.loads(holder_path(lock).read_text())
    except (OSError, ValueError):
        return None


def is_locked(path: Path) -> bool:
    """True if someone holds `path` right now (probe with a non-blocking shared lock)."""
    if not path.exists():
        return False
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


def status() -> dict:
    own = lock_path()
    locked = is_locked(own)
    return {"lock_file": str(own), "locked": locked, "holder": read_holder(own) if locked else None,
            "extra_locks": [{"lock": str(p), "locked": is_locked(p)} for p in all_lock_paths() if p != own]}


class GpuLock:
    """Holds every configured lock. `fds` stay open (and inheritable on request) until release()."""

    def __init__(self, fds: list[int], info: dict):
        self.fds, self.info = fds, info

    def inheritable(self) -> list[int]:
        for fd in self.fds:
            os.set_inheritable(fd, True)
        return list(self.fds)

    def update(self, **kw) -> None:
        self.info.update(kw)
        _write_holder(self.info)

    def release(self) -> None:
        if not self.fds:
            return
        try:
            holder_path().unlink(missing_ok=True)
        except OSError:
            pass
        for fd in self.fds:
            try:
                os.close(fd)
            except OSError:
                pass
        self.fds = []


def _write_holder(info: dict) -> None:
    hp = holder_path()
    tmp = hp.with_name(hp.name + f".{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(info))
        os.replace(tmp, hp)
    except OSError:
        pass


def acquire(owner: str, task: str, timeout_s: float | None = None, on_wait=None, cancelled=lambda: False) -> GpuLock:
    """Block until every configured lock is held. Raises TimeoutError, or InterruptedError when `cancelled()`."""
    paths = all_lock_paths()
    own = lock_path()
    poll = float(cfg()["gpu"].get("poll_s", 2.0))
    t0 = time.time()
    last = None
    while True:
        fds, busy = [], None
        for p in paths:
            try:
                fd = _try(p, own=(p == own))
            except FileNotFoundError:
                continue   # a configured foreign lock whose directory does not exist: that tool is not installed
            if fd is None:
                busy = p
                break
            fds.append(fd)
        if busy is None:
            info = {"pid": os.getpid(), "owner": owner, "task": task, "since": time.time()}
            _write_holder(info)
            return GpuLock(fds, info)
        for fd in fds:
            os.close(fd)
        if on_wait:
            h = read_holder(busy) if busy == own else None
            why = (f"GPU busy: {h.get('owner')} / {h.get('task')} (pid {h.get('pid')})" if h
                   else f"GPU lock held: {busy}")
            if why != last:
                on_wait(why)
                last = why
        if cancelled():
            raise InterruptedError("cancelled while waiting for the GPU")
        if timeout_s is not None and time.time() - t0 >= timeout_s:
            raise TimeoutError(f"GPU lock not acquired within {timeout_s:.0f}s")
        time.sleep(poll)


@contextmanager
def held(owner: str, task: str, timeout_s: float | None = None, on_wait=None):
    lk = acquire(owner, task, timeout_s, on_wait)
    try:
        yield lk
    finally:
        lk.release()
