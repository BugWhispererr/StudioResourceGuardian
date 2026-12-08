"""WSL process table and metrics read straight from /proc (no psutil, no subprocess)."""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field

PAGE_KB = os.sysconf("SC_PAGE_SIZE") // 1024
CLK = os.sysconf("SC_CLK_TCK")


@dataclass
class Proc:
    pid: int
    ppid: int
    pgid: int
    start: int          # clock ticks since boot: (pid, start) identifies a process even after PID reuse
    rss_mb: float
    cpu_ticks: int
    cmd: str
    cwd: str = ""
    env: dict = field(default_factory=dict)


def _stat(pid: int):
    with open(f"/proc/{pid}/stat", "rb") as f:
        s = f.read().decode(errors="replace")
    rest = s[s.rindex(")") + 2:].split()
    # fields after comm: state ppid pgrp session tty tpgid flags minflt cminflt majflt cmajflt utime stime ... starttime(20) vsize rss(22)
    return int(rest[1]), int(rest[2]), int(rest[11]) + int(rest[12]), int(rest[19]), int(rest[21])


def proc_start(pid: int) -> int | None:
    try:
        return _stat(pid)[3]
    except (OSError, ValueError, IndexError):
        return None


def alive(pid: int | None, start: int | None = None) -> bool:
    if not pid:
        return False
    st = proc_start(pid)
    return st is not None and (start is None or st == start)


def read_env(pid: int) -> dict:
    try:
        with open(f"/proc/{pid}/environ", "rb") as f:
            items = f.read().split(b"\0")
    except OSError:
        return {}
    out = {}
    for it in items:
        k, _, v = it.partition(b"=")
        if k:
            out[k.decode(errors="replace")] = v.decode(errors="replace")
    return out


def scan(with_cwd: bool = True) -> dict[int, Proc]:
    procs: dict[int, Proc] = {}
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        pid = int(d)
        try:
            ppid, pgid, ticks, start, rss = _stat(pid)
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmd = f.read().replace(b"\0", b" ").decode(errors="replace").strip()
            if not cmd:
                continue   # kernel threads
            cwd = ""
            if with_cwd:
                try:
                    cwd = os.readlink(f"/proc/{pid}/cwd")
                except OSError:
                    pass
            procs[pid] = Proc(pid, ppid, pgid, start, rss * PAGE_KB / 1024, ticks, cmd, cwd)
        except (OSError, ValueError, IndexError):
            continue
    return procs


def children_of(procs: dict[int, Proc], root: int) -> list[Proc]:
    kids: dict[int, list[int]] = {}
    for p in procs.values():
        kids.setdefault(p.ppid, []).append(p.pid)
    out, stack = [], [root]
    while stack:
        for c in kids.get(stack.pop(), []):
            out.append(procs[c])
            stack.append(c)
    return out


def meminfo() -> dict:
    m = {}
    with open("/proc/meminfo") as f:
        for line in f:
            k, v = line.split(":", 1)
            m[k] = int(v.split()[0])
    return m


def _vm() -> dict:
    out = {}
    with open("/proc/vmstat") as f:
        for line in f:
            k, v = line.split()
            if k in ("pswpin", "pswpout", "pgmajfault"):
                out[k] = int(v)
    return out


def _cpu() -> tuple[int, int]:
    with open("/proc/stat") as f:
        parts = [int(x) for x in f.readline().split()[1:]]
    idle = parts[3] + parts[4]
    return sum(parts), idle


class WslSampler:
    """Rates need two samples; keeps the previous one."""

    def __init__(self):
        self.prev = None

    def sample(self) -> dict:
        now = time.monotonic()
        mi, vm, (tot, idle) = meminfo(), _vm(), _cpu()
        out = {
            "wsl_total_mb": mi["MemTotal"] // 1024,
            "wsl_avail_mb": mi["MemAvailable"] // 1024,
            "wsl_swap_used_mb": (mi["SwapTotal"] - mi["SwapFree"]) // 1024,
            "wsl_load1": os.getloadavg()[0],
        }
        if self.prev:
            pt, ptot, pidle, pvm = self.prev
            dt = max(now - pt, 0.001)
            dtot = max(tot - ptot, 1)
            out["wsl_cpu_pct"] = round(100.0 * (1 - (idle - pidle) / dtot), 1)
            out["wsl_swapin_kbs"] = round((vm["pswpin"] - pvm["pswpin"]) * PAGE_KB / dt, 1)
            out["wsl_majflt_s"] = round((vm["pgmajfault"] - pvm["pgmajfault"]) / dt, 1)
        self.prev = (now, tot, idle, vm)
        return out


def self_usage() -> dict:
    """This process's RSS and cumulative CPU seconds (for overhead measurement)."""
    _, _, ticks, _, rss = _stat(os.getpid())
    return {"rss_mb": round(rss * PAGE_KB / 1024, 1), "cpu_s": round(ticks / CLK, 2)}
