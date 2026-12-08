"""Resource-aware admission for heavy studio jobs: `sg run --studio X --type render --ram-mb 1500 -- cmd ...`.

The wrapper registers the job, waits until the guardian's measurements allow it, runs it in its own process group,
heartbeats, and records the result. GPU jobs (--gpu or --vram-mb) also take the machine-wide GPU lock (sg/gpulock.py)
before they start; the job inherits it, so it is held until the job ends and is released by the kernel on any exit.
If the guardian daemon is down, admission falls back to live WSL measurements: jobs keep working.
"""
from __future__ import annotations

import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time

from . import gpulock, procs
from .core import audit, cfg, db, get_setting, logger

PRIORITY = {"low": 2, "normal": 5, "high": 8, "critical": 10}


def latest(con) -> dict:
    """Last daemon snapshot, or a live WSL-only snapshot if the daemon is not running / stale."""
    snap = get_setting(con, "latest") or {}
    if time.time() - snap.get("ts", 0) > 120:
        mi = procs.meminfo()
        avail = mi["MemAvailable"] // 1024
        p = cfg()["pressure"]
        level = "critical" if avail < p["wsl_avail_critical"] else "constrained" if avail < p["wsl_avail_constrained"] else "normal"
        snap = {"ts": time.time(), "wsl_avail_mb": avail, "pressure": level, "mode": "balanced", "stale_daemon": True}
    return snap


def effective_mode(con, snap: dict) -> str:
    return get_setting(con, "mode_override") or snap.get("mode") or "balanced"


def is_light(job) -> bool:
    s = cfg()["scheduler"]
    return job["type"] in s["light_types"] and (job["ram_mb"] or 0) <= 300 and not (job["vram_mb"] or 0)


def admit(con, job, snap: dict | None = None) -> tuple[bool, str]:
    """Decide whether `job` (a jobs row) may start now. Pure function of DB state + measurements."""
    s = cfg()["scheduler"]
    snap = snap or latest(con)
    if is_light(job):
        return True, "light job"
    if get_setting(con, "paused", False):
        return False, "queue paused (new heavy jobs held)"
    mode = effective_mode(con, snap)
    mcfg = cfg()["modes"][mode]
    pressure = snap.get("pressure", "normal")
    optional = job["type"] in s["optional_types"]
    if optional and not mcfg["run_optional"]:
        return False, f"optional job deferred in {mode} mode"
    if optional and pressure != "normal":
        return False, f"optional job deferred: pressure {pressure}"
    if pressure == "critical":
        return False, "memory pressure critical"
    running = con.execute("SELECT * FROM jobs WHERE status='running' AND id<>?", (job["id"],)).fetchall()
    heavy_running = [r for r in running if not is_light(r)]
    limit = 1 if pressure == "constrained" else int(mcfg["max_heavy"])
    if len(heavy_running) >= limit:
        return False, f"{len(heavy_running)} heavy job(s) running (limit {limit}, mode {mode}, pressure {pressure})"
    # Jobs started in the last 90 s have not reached their memory yet: count their estimate as already used.
    pending = sum((r["ram_mb"] or 0) for r in heavy_running if time.time() - (r["started"] or 0) < 90)
    room = snap.get("wsl_avail_mb", 0) - s["wsl_reserve_mb"] - pending
    if (job["ram_mb"] or 0) > room:
        return False, f"needs {job['ram_mb']} MB, WSL room {room} MB (avail {snap.get('wsl_avail_mb')} - reserve - pending)"
    win = snap.get("win_avail_mb")
    if win is not None and win < s["win_reserve_mb"]:
        return False, f"Windows available RAM {win} MB < {s['win_reserve_mb']} MB"
    if job["vram_mb"]:
        used = snap.get("vram_used_mb")
        total = s["vram_total_mb"] or snap.get("vram_total_mb")
        if used is not None and total and used + job["vram_mb"] > total - s["vram_reserve_mb"]:
            return False, f"VRAM {used} MB used + {job['vram_mb']} MB needed exceeds budget"
    ahead = con.execute(
        "SELECT id FROM jobs WHERE status='queued' AND id<>? AND (priority>? OR (priority=? AND created<?)) "
        "ORDER BY priority DESC, created LIMIT 20", (job["id"], job["priority"], job["priority"], job["created"])).fetchall()
    for a in ahead:
        aj = con.execute("SELECT * FROM jobs WHERE id=?", (a["id"],)).fetchone()
        if not is_light(aj):
            return False, f"waiting behind {aj['id']} ({aj['studio']}/{aj['type']})"
    return True, f"admitted: mode {mode}, pressure {pressure}, room {room} MB"


def _group_rss_mb(pgid: int) -> float:
    return sum(p.rss_mb for p in procs.scan(with_cwd=False).values() if p.pgid == pgid)


def run(studio: str, jtype: str, cmd: list[str], priority: str | int = "normal", ram_mb: int = 0, vram_mb: int = 0,
        cpu: float = 1.0, gpu: bool = False, max_wait_s: float | None = None, job_id: str | None = None,
        quiet: bool = False, timeout_s: float | None = None) -> int:
    log = logger("scheduler")
    con = db()
    prio = PRIORITY.get(str(priority), None) or int(priority)
    jid = job_id or f"{studio[:16]}-{time.strftime('%m%d%H%M%S')}-{secrets.token_hex(2)}"
    me = os.getpid()
    con.execute("INSERT INTO jobs(id,studio,type,priority,ram_mb,vram_mb,cpu,cmd,cwd,status,created,heartbeat,progress,"
                "wrapper_pid,wrapper_start) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (jid, studio, jtype, prio, int(ram_mb), int(vram_mb), float(cpu), json.dumps(cmd), os.getcwd(), "queued",
                 time.time(), time.time(), 0.0, me, procs.proc_start(me)))
    say = (lambda m: None) if quiet else (lambda m: print(f"[sg] {m}", file=sys.stderr, flush=True))
    cancelled = {"v": False}
    need_gpu = bool(gpu or vram_mb)
    glock = None

    def _cancel(signum, _frame):
        cancelled["v"] = True
    old = {s: signal.signal(s, _cancel) for s in (signal.SIGTERM, signal.SIGINT)}
    t0, last_reason = time.time(), None
    try:
        while True:
            if cancelled["v"]:
                if glock:
                    glock.release()
                con.execute("UPDATE jobs SET status='cancelled', ended=? WHERE id=?", (time.time(), jid))
                say(f"{jid} cancelled while queued")
                return 130
            con.execute("BEGIN IMMEDIATE")
            job = con.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
            ok, reason = admit(con, job)
            if ok and need_gpu and glock is None:
                waits: list[str] = []
                try:
                    glock = gpulock.acquire(studio, f"{jid} {jtype}", timeout_s=0, on_wait=waits.append)
                except TimeoutError:
                    ok, reason = False, (waits[0] if waits else "GPU busy")
            if ok:
                con.execute("UPDATE jobs SET status='running', started=?, heartbeat=?, wait_reason=? WHERE id=?",
                            (time.time(), time.time(), reason, jid))
                con.execute("COMMIT")
                break
            con.execute("UPDATE jobs SET wait_reason=?, heartbeat=? WHERE id=?", (reason, time.time(), jid))
            con.execute("COMMIT")
            if reason != last_reason:
                say(f"{jid} queued: {reason}")
                last_reason = reason
            if max_wait_s is not None and time.time() - t0 > max_wait_s:
                con.execute("UPDATE jobs SET status='timeout', ended=? WHERE id=?", (time.time(), jid))
                say(f"{jid} gave up after {max_wait_s:.0f}s in queue")
                return 75
            time.sleep(5)
    finally:
        for s, h in old.items():
            signal.signal(s, h)

    say(f"{jid} started ({reason}{'; GPU lock held' if glock else ''})")
    log.info("start %s %s/%s %s", jid, studio, jtype, cmd)
    env = dict(os.environ, SG_JOB_ID=jid)
    try:
        # The job inherits the GPU lock descriptors: the lock lives as long as the wrapper or the job.
        p = subprocess.Popen(cmd, env=env, start_new_session=True, pass_fds=glock.inheritable() if glock else ())
    except OSError as e:
        if glock:
            glock.release()
        con.execute("UPDATE jobs SET status='failed', ended=?, exit_code=127, message=? WHERE id=?",
                    (time.time(), f"cannot start: {e}"[:200], jid))
        say(f"{jid} failed to start: {e}")
        return 127
    if glock:
        glock.update(job_pid=p.pid, job=jid)
        for fd in glock.fds:
            os.set_inheritable(fd, False)
    con.execute("UPDATE jobs SET pgid=? WHERE id=?", (p.pid, jid))

    def _forward(signum, _frame):
        try:
            os.killpg(p.pid, signum)
        except ProcessLookupError:
            pass
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, _forward)
    stop = threading.Event()
    peak = {"v": 0.0}

    def _beat():
        c2 = db()
        while not stop.wait(15):
            try:
                rss = _group_rss_mb(p.pid)
                peak["v"] = max(peak["v"], rss)
                c2.execute("UPDATE jobs SET heartbeat=?, peak_rss_mb=? WHERE id=?", (time.time(), int(peak["v"]), jid))
            except Exception as e:  # noqa: BLE001 - a heartbeat failure must not kill the job
                log.warning("heartbeat %s: %s", jid, e)
    th = threading.Thread(target=_beat, daemon=True)
    th.start()
    timed_out = False
    try:
        rc = p.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        say(f"{jid} exceeded --timeout {timeout_s:.0f}s: stopping its process group")
        _killgroup(p, grace_s=10)
        rc = 124
    stop.set()
    if glock:
        glock.release()
    status = "timeout" if timed_out else "succeeded" if rc == 0 else "failed"
    con.execute("UPDATE jobs SET status=?, ended=?, exit_code=?, heartbeat=?, peak_rss_mb=MAX(COALESCE(peak_rss_mb,0),?) WHERE id=?",
                (status, time.time(), rc, time.time(), int(peak["v"]), jid))
    say(f"{jid} {status} rc={rc} in {time.time() - t0:.0f}s")
    log.info("end %s rc=%s", jid, rc)
    return rc


def _killgroup(p: subprocess.Popen, grace_s: float = 10) -> None:
    """SIGTERM the job's process group, then SIGKILL whatever is left after `grace_s`."""
    for sig, wait in ((signal.SIGTERM, grace_s), (signal.SIGKILL, 5)):
        try:
            os.killpg(p.pid, sig)
        except ProcessLookupError:
            return
        try:
            p.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            continue
        deadline = time.time() + wait   # leader exited: give the rest of the group the same grace
        while time.time() < deadline:
            try:
                os.killpg(p.pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.2)


def progress(pct: float, message: str = "", job_id: str | None = None) -> bool:
    jid = job_id or os.environ.get("SG_JOB_ID")
    if not jid:
        return False
    db().execute("UPDATE jobs SET progress=?, message=?, heartbeat=? WHERE id=?", (float(pct), message[:200], time.time(), jid))
    return True


def reconcile(con, dry_run: bool) -> list[dict]:
    """Find jobs whose wrapper died. Mark them, and clean their leftover process group (they are registered: owned)."""
    events = []
    all_procs = None
    for j in con.execute("SELECT * FROM jobs WHERE status IN ('queued','running')").fetchall():
        if procs.alive(j["wrapper_pid"], j["wrapper_start"]):
            if j["status"] == "running" and time.time() - (j["heartbeat"] or 0) > cfg()["scheduler"]["stale_heartbeat_s"]:
                events.append({"kind": "job", "level": "warn", "target": j["id"], "msg": "heartbeat stale (wrapper alive)"})
            continue
        new = "abandoned" if j["status"] == "queued" else "lost"
        con.execute("UPDATE jobs SET status=?, ended=?, message=? WHERE id=?", (new, time.time(), "wrapper died", j["id"]))
        events.append({"kind": "job", "level": "warn", "target": j["id"], "msg": f"wrapper died -> {new}"})
        if j["status"] == "running" and j["pgid"]:
            all_procs = all_procs if all_procs is not None else procs.scan(with_cwd=False)
            # same group id AND started after the wrapper: guards against PID/PGID reuse
            leftovers = [p for p in all_procs.values() if p.pgid == j["pgid"] and p.start >= (j["wrapper_start"] or 0)]
            if leftovers:
                target = f"job {j['id']} pgid {j['pgid']} ({len(leftovers)} procs: {leftovers[0].cmd[:80]})"
                from .detectors import protected_pattern
                if any(protected_pattern().search(p.cmd) for p in leftovers):
                    # An active render keeps producing output: never interrupt it automatically.
                    audit(con, "job", "protect-render", target, "wrapper died but group contains an active render",
                          dry_run, "left running")
                    events.append({"kind": "job", "level": "warn", "target": j["id"],
                                   "msg": "wrapper died; active render protected (left running)"})
                    continue
                result = "dry-run"
                if not dry_run:
                    try:
                        os.killpg(j["pgid"], signal.SIGTERM)
                        result = "SIGTERM sent"
                    except ProcessLookupError:
                        result = "gone"
                audit(con, "job", "kill-orphan-group", target, "registered job's wrapper died; group still running",
                      dry_run, result)
                events.append({"kind": "job", "level": "action", "target": j["id"], "msg": f"orphan group: {result}"})
    return events
