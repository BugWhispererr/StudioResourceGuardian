"""The guardian daemon: one process, a few threads, cheap /proc sampling, one Windows sample per minute."""
from __future__ import annotations

import fcntl
import json
import os
import signal
import threading
import time
from collections import deque

from . import detectors, procs, scheduler, storage, winbridge as wb
from .core import STATE, audit, cfg, db, get_setting, logger, set_setting

log = logger("guardian")


class Pressure:
    """normal / constrained / critical with enter/leave hysteresis on sustained measurements."""

    def __init__(self):
        self.level = "normal"
        self.bad = self.crit = self.good = self.noncrit = 0
        self.pages = deque(maxlen=4)
        self.swapin = deque(maxlen=8)

    def update(self, m: dict) -> tuple[str, str]:
        p = cfg()["pressure"]
        if m.get("wsl_swapin_kbs") is not None:
            self.swapin.append(m["wsl_swapin_kbs"])
        win = m.get("win_avail_mb")
        wsl = m.get("wsl_avail_mb", 10**6)
        # median, not mean: one burst (e.g. Chrome loading its binaries) must not look like sustained paging
        pages_avg = sorted(self.pages)[len(self.pages) // 2] if self.pages else 0
        # hard page-ins also count file-backed loads; they mean memory pressure only while RAM is actually low
        if win is not None and win >= p["win_avail_recover"]:
            pages_avg = 0
        swap_avg = sum(self.swapin) / len(self.swapin) if self.swapin else 0
        is_crit = wsl < p["wsl_avail_critical"] or (win is not None and win < p["win_avail_critical"])
        is_bad = (is_crit or wsl < p["wsl_avail_constrained"] or (win is not None and win < p["win_avail_constrained"])
                  or pages_avg > p["pages_in_sustained"] or swap_avg > p["swapin_sustained_kbs"])
        is_good = (wsl > p["wsl_avail_recover"] and (win is None or win > p["win_avail_recover"])
                   and pages_avg <= p["pages_in_sustained"] and swap_avg <= p["swapin_sustained_kbs"])
        self.crit = self.crit + 1 if is_crit else 0
        self.bad = self.bad + 1 if is_bad else 0
        self.good = self.good + 1 if is_good else 0
        self.noncrit = 0 if is_crit else self.noncrit + 1
        old = self.level
        if self.crit >= p["enter_samples"]:
            self.level = "critical"
        elif self.level == "critical" and self.noncrit >= p["leave_samples"]:
            self.level = "normal" if self.good >= p["leave_samples"] else "constrained"
        elif self.level == "normal" and self.bad >= p["enter_samples"]:
            self.level = "constrained"
        elif self.level == "constrained" and self.good >= p["leave_samples"]:
            self.level = "normal"
        why = (f"wsl_avail={wsl} win_avail={win} pages_in_avg={pages_avg:.0f} swapin_avg={swap_avg:.0f}KB/s")
        return old, why


class Guardian:
    def __init__(self):
        self._tl = threading.local()
        self.scan_lock = threading.Lock()
        self.sampler = procs.WslSampler()
        self.pressure = Pressure()
        self.win: dict = {}
        self.win_ts = 0.0
        self.gpu: dict = {}
        self.health: dict = {}
        self.remote: dict = {"state": "unknown"}
        self.findings: list[dict] = []
        self.renders: list[dict] = []
        self.usage: dict = {}
        self.retention: list[dict] = []
        self.mode_auto = "balanced"
        self.mode_candidate = ("balanced", 0)
        self.cpu_hist = deque(maxlen=40)   # ~10 min at 15 s
        self.started = time.time()
        self.self0 = procs.self_usage()
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.prev_ticks: dict[int, int] = {}
        self.prev_scan = time.monotonic()

    @property
    def con(self):
        """One SQLite connection per thread (the web and sampler threads also use the guardian)."""
        c = getattr(self._tl, "c", None)
        if c is None:
            c = self._tl.c = db()
        return c

    # ---------- sampling ----------
    def windows_loop(self):
        win = wb.available()
        if not win:
            log.info("Windows interop not available: Windows telemetry and browser features disabled")
        while not self.stop.is_set():
            try:
                w = wb.sample() if win else {}
                g = wb.gpu()
                with self.lock:
                    self.win, self.gpu, self.win_ts = w, g, time.time()
                    if "win_pages_in_s" in w:
                        self.pressure.pages.append(w["win_pages_in_s"])
            except Exception as e:  # noqa: BLE001
                log.warning("windows sample failed: %s", e)
            interval = cfg()["guardian"]["windows_interval_s"] * (2 if self.mode() == "idle" else 1)
            self.stop.wait(interval)

    def health_loop(self):
        while not self.stop.is_set():
            try:
                detectors.services(self.health)
                self.remote = detectors.remote()
            except Exception as e:  # noqa: BLE001
                log.warning("health loop: %s", e)
            self.stop.wait(cfg()["guardian"]["health_interval_s"])

    def mode(self) -> str:
        return get_setting(self.con, "mode_override") or self.mode_auto

    def snapshot(self) -> dict:
        m = self.sampler.sample()
        with self.lock:
            w, g, wts = dict(self.win), dict(self.gpu), self.win_ts
        for k in ("win_avail_mb", "win_commit_mb", "win_commit_limit_mb", "win_pages_in_s", "win_cpu_pct"):
            if k in w and time.time() - wts < 300:
                m[k] = w[k]
        m.update({k: v for k, v in g.items() if k != "gpu_error"})
        if w:
            m["chrome_procs"] = w.get("counts", {}).get("chrome.exe")
            m["brave_procs"] = w.get("counts", {}).get("brave.exe")
            m["brave_priv_mb"] = w.get("priv_mb", {}).get("brave.exe")
            m["vmmem_priv_mb"] = w.get("priv_mb", {}).get("vmmemwsl")
            m["automation_browsers"] = len(w.get("automation", []))
        old, why = self.pressure.update(m)
        if old != self.pressure.level:
            audit(self.con, "pressure", f"{old}->{self.pressure.level}", "machine", why, False, "")
        m["pressure"] = self.pressure.level
        m["mode"] = self.mode()
        m["ts"] = time.time()
        if "wsl_cpu_pct" in m:
            self.cpu_hist.append((m["wsl_cpu_pct"], m.get("win_cpu_pct", 0)))
        return m

    # ---------- detectors ----------
    def scan(self):
        with self.scan_lock:
            self._scan()

    def _scan(self):
        dry = cfg()["guardian"]["dry_run"]
        all_procs = procs.scan()
        by_studio = detectors.attribute(all_procs)
        now = time.monotonic()
        dt = max(now - self.prev_scan, 1)
        usage = {}
        for k, plist in by_studio.items():
            cpu_ticks = 0
            for p in plist:
                prev = self.prev_ticks.get(p.pid)
                if prev is not None:
                    cpu_ticks += max(p.cpu_ticks - prev, 0)
            usage[k] = {"rss_mb": int(sum(p.rss_mb for p in plist)), "procs": len(plist),
                        "cpu_pct": round(100 * cpu_ticks / procs.CLK / dt, 1)}
        self.prev_ticks = {p.pid: p.cpu_ticks for p in all_procs.values()}
        self.prev_scan = now
        self.usage = usage
        ts = time.time()
        for k, u in usage.items():
            self.con.execute("INSERT INTO studio_usage VALUES(?,?,?,?,?)", (ts, k, u["rss_mb"], u["cpu_pct"], u["procs"]))
        listen = self._wsl_listen()
        findings = []
        findings += scheduler.reconcile(self.con, dry)
        findings += detectors.duplicate_workers(by_studio, set(listen))
        findings += detectors.track_restarts(self.health, listen)
        findings += detectors.memory_growth(self.con)
        findings += detectors.stale_pidfiles()
        with self.lock:
            w = dict(self.win)
        if w:
            findings += detectors.browsers(w, self.con, dry)
            for f in detectors.leases_sweep(self.con, w, dry):
                findings.append(f)
                from .browser import _remove_profile
                _remove_profile(f["target"], tries=2)
        self.renders = detectors.active_renders(all_procs)
        self.findings = findings
        self._auto_mode()

    def _wsl_listen(self) -> dict[int, int]:
        """port -> pid of WSL listeners, from /proc/net/tcp{,6} + fd inode map (no ss subprocess)."""
        inodes = {}
        for fn in ("/proc/net/tcp", "/proc/net/tcp6"):
            try:
                with open(fn) as f:
                    next(f)
                    for line in f:
                        parts = line.split()
                        if parts[3] == "0A":
                            inodes[parts[9]] = int(parts[1].rsplit(":", 1)[1], 16)
            except OSError:
                pass
        out = {}
        wanted = {s.get("port") for s in cfg()["studios"].values()}
        for d in os.listdir("/proc"):
            if not d.isdigit():
                continue
            try:
                for fd in os.listdir(f"/proc/{d}/fd"):
                    t = os.readlink(f"/proc/{d}/fd/{fd}")
                    if t.startswith("socket:["):
                        port = inodes.get(t[8:-1])
                        if port is not None:
                            out[port] = int(d) if port in wanted or port not in out else out[port]
            except OSError:
                continue
        return out

    def _auto_mode(self):
        if not cfg()["guardian"].get("auto_mode", True):
            return
        running = self.con.execute("SELECT type FROM jobs WHERE status='running'").fetchall()
        heavy = [r for r in running if r["type"] in cfg()["scheduler"]["heavy_types"]]
        gpu_busy = (self.gpu.get("gpu_util_pct") or 0) > 50
        quiet = (len(self.cpu_hist) >= 30 and max(c[0] for c in self.cpu_hist) < 25 and
                 max(c[1] or 0 for c in self.cpu_hist) < 30)
        if heavy or self.renders or gpu_busy:
            cand = "performance"
        elif quiet and not running and self.pressure.level == "normal":
            cand = "idle"
        else:
            cand = "balanced"
        name, n = self.mode_candidate
        self.mode_candidate = (cand, n + 1 if cand == name else 1)
        if self.mode_candidate[1] >= 2 and cand != self.mode_auto:
            audit(self.con, "mode", f"auto {self.mode_auto}->{cand}", "machine",
                  f"jobs={len(running)} renders={len(self.renders)} gpu_busy={gpu_busy} quiet={quiet}", False, "")
            self.mode_auto = cand

    def maintenance(self):
        with self.scan_lock:
            self._maintenance()

    def _maintenance(self):
        dry = cfg()["guardian"]["dry_run"]
        self.retention = storage.run_retention(self.con, dry)
        cutoff = time.time() - cfg()["guardian"]["history_days"] * 86400
        self.con.execute("DELETE FROM metrics WHERE ts<?", (cutoff,))
        self.con.execute("DELETE FROM studio_usage WHERE ts<?", (cutoff,))
        self.con.execute("DELETE FROM audit WHERE ts<?", (time.time() - 90 * 86400,))
        self.con.execute("DELETE FROM jobs WHERE ended IS NOT NULL AND ended<?", (time.time() - 30 * 86400,))
        self.con.execute("DELETE FROM leases WHERE status<>'active' AND created<?", (time.time() - 7 * 86400,))
        set_setting(self.con, "retention", self.retention)

    def self_usage(self) -> dict:
        u = procs.self_usage()
        el = max(time.time() - self.started, 1)
        u["cpu_avg_pct_one_core"] = round(100 * (u["cpu_s"] - self.self0["cpu_s"]) / el, 2)
        u["uptime_s"] = int(el)
        return u

    # ---------- main loop ----------
    def run(self):
        g = cfg()["guardian"]
        if wb.available():
            try:
                wb.install_windows_files()
            except Exception as e:  # noqa: BLE001 - browser features fail later with a clear error; monitoring goes on
                log.warning("windows helper install failed: %s", e)
        threading.Thread(target=self.windows_loop, daemon=True, name="windows").start()
        threading.Thread(target=self.health_loop, daemon=True, name="health").start()
        from . import web
        threading.Thread(target=web.serve, args=(self, g["dashboard_port"]), daemon=True, name="web").start()
        last_metric = last_scan = 0.0
        for _ in range(40):   # let the first Windows sample arrive so the first scan sees browsers
            if self.win_ts or not wb.available() or self.stop.wait(0.5):
                break
        last_maint = time.time() - 6 * 3600 + 600   # first maintenance 10 min after start
        log.info("guardian started pid=%s dry_run=%s", os.getpid(), g["dry_run"])
        audit(self.con, "guardian", "start", f"pid {os.getpid()}", "daemon start", g["dry_run"], "")
        while not self.stop.is_set():
            try:
                g = cfg()["guardian"]
                snap = self.snapshot()
                set_setting(self.con, "latest", snap)
                now = time.time()
                if now - last_metric >= 60:
                    snap2 = dict(snap, guardian_rss_mb=procs.self_usage()["rss_mb"])
                    self.con.execute("INSERT OR REPLACE INTO metrics VALUES(?,?)", (now, json.dumps(snap2)))
                    last_metric = now
                if now - last_scan >= g["scan_interval_s"]:
                    self.scan()
                    set_setting(self.con, "findings", self.findings)
                    last_scan = now
                if now - last_maint >= 6 * 3600 and self.pressure.level == "normal" and self.mode() != "performance":
                    self.maintenance()
                    last_maint = now
            except Exception as e:  # noqa: BLE001 - the loop must survive any single failure
                log.exception("loop error: %s", e)
            self.stop.wait(cfg()["guardian"]["wsl_interval_s"])
        audit(self.con, "guardian", "stop", f"pid {os.getpid()}", "daemon stop", cfg()["guardian"]["dry_run"], "")


def main() -> int:
    STATE.mkdir(parents=True, exist_ok=True)
    lockf = open(STATE / "daemon.lock", "a+")
    try:
        fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("guardian already running", flush=True)
        return 0   # duplicate instance: exit quietly, success
    lockf.seek(0)
    lockf.truncate()
    lockf.write(str(os.getpid()))
    lockf.flush()
    g = Guardian()

    def _stop(*_):
        g.stop.set()
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    os.nice(5)
    g.run()
    return 0
