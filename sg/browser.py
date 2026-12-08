"""Managed Windows Chrome/Edge: screenshots and CDP sessions that cannot leak.

Every browser runs under the sgjob launcher (kill-on-close Job Object, win/sgjob.cs), with a unique profile under
<win_root>/browsers/<lease>, a hard timeout and a lease row in the guardian DB. If the WSL caller dies, the stdin
pipe closes and sgjob kills the tree (screenshots); CDP sessions end at their TTL or on `sg browser stop`.
"""
from __future__ import annotations

import fcntl
import os
import re
import secrets
import shutil
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

from . import winbridge as wb
from .core import STATE, audit, cfg, db

SAFE_OWNER = re.compile(r"[^a-z0-9_-]+")


def _owner(o: str) -> str:
    return SAFE_OWNER.sub("-", (o or "adhoc").lower())[:32] or "adhoc"


@contextmanager
def slot(kind: str, n: int, wait_s: float = 300):
    """Counting semaphore over n flock files: released automatically if the holder dies."""
    (STATE / "slots").mkdir(parents=True, exist_ok=True)
    deadline = time.time() + wait_s
    while True:
        for i in range(n):
            f = open(STATE / "slots" / f"{kind}-{i}.lock", "w")
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                f.close()
                continue
            try:
                yield i
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
                f.close()
            return
        if time.time() > deadline:
            raise TimeoutError(f"no free {kind} slot after {wait_s:.0f}s")
        time.sleep(0.5)


def _sgjob_cmd(lease: str, timeout: int, watch: bool, chrome_args: list[str]) -> list[str]:
    b = cfg()["browser"]
    opts = ["--timeout", str(int(timeout)), "--mem-mb", str(int(b["mem_cap_mb"]))]
    if watch:
        opts.append("--watch-stdin")
    cmd = wb.sgjob_args(lease, opts, wb.find_browser(), chrome_args)
    (STATE / "slots").mkdir(parents=True, exist_ok=True)
    (STATE / "slots" / f"{lease}.enc").write_text(cmd[-1])   # exact identity of the host, for guarded termination
    return cmd


def _host_identity(lease: str) -> list[str]:
    f = STATE / "slots" / f"{lease}.enc"
    return [f.read_text()] if f.exists() else [lease]


def _diagnose(text: str) -> str:
    m = re.search(r"SGJOB peak_mb=(\d+) limit_mb=(\d+)", text)
    if m and int(m.group(2)) and int(m.group(1)) >= int(m.group(2)) * 0.95:
        return f" (the browser reached the job memory cap: peak {m.group(1)} MB of {m.group(2)} MB; raise [browser] mem_cap_mb)"
    return ""


BASE_ARGS = ["--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check", "--disable-extensions",
             "--disable-background-networking", "--disable-sync", "--metrics-recording-only", "--mute-audio",
             "--hide-scrollbars"]


def _remove_profile(lease: str, tries: int = 20) -> bool:
    p = wb.win_root_wsl() / "browsers" / lease
    for _ in range(tries):
        if not p.exists():
            return True
        shutil.rmtree(p, ignore_errors=True)
        if not p.exists():
            return True
        time.sleep(0.5)   # Chrome may hold files for a moment after exit
    return not p.exists()


def _parse_self(text: str) -> int | None:
    m = re.search(r"SGJOB self=(\d+) child=(\d+)", text)
    return int(m.group(1)) if m else None


def screenshot(url: str, out: str | Path, owner: str = "adhoc", size: str = "1440,1000", timeout: int | None = None,
               budget_ms: int = 5000, extra: list[str] | None = None) -> dict:
    """Take one screenshot with Windows Chrome. Returns a result dict; raises on failure. Never leaves a browser."""
    b = cfg()["browser"]
    timeout = int(timeout or b["screenshot_timeout_s"])
    owner = _owner(owner)
    out = Path(out).resolve()
    wb.install_windows_files()
    root = wb.win_root()
    with slot("shot", int(b["max_screenshots"])):
        lease = f"shot-{owner}-{int(time.time())}-{secrets.token_hex(3)}"
        prof_w = f"{root}\\browsers\\{lease}"
        con = db()
        con.execute("INSERT INTO leases VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (lease, "screenshot", owner, None, prof_w, os.getpid(), None, time.time(), time.time() + timeout + 30,
                     "active", url[:300]))
        args = BASE_ARGS + [f"--user-data-dir={prof_w}", f"--window-size={size}", f"--screenshot={prof_w}\\shot.png",
                            f"--virtual-time-budget={int(budget_ms)}"] + (extra or []) + [url]
        logf = STATE / "slots" / f"{lease}.out"
        t0 = time.time()
        status, rc = "failed", None
        with open(logf, "w") as lf:
            p = subprocess.Popen(_sgjob_cmd(lease, timeout, True, args), stdin=subprocess.PIPE, stdout=lf, stderr=subprocess.STDOUT,
                                 cwd=wb.WIN_CWD)
            try:
                rc = p.wait(timeout=timeout + 25)
            except subprocess.TimeoutExpired:
                p.kill()          # closes the pipe: sgjob sees EOF and kills the Job (whole Chrome tree)
                rc = p.wait()
            finally:
                if p.stdin:
                    p.stdin.close()
        text = logf.read_text(errors="replace")
        con.execute("UPDATE leases SET win_pid=? WHERE id=?", (_parse_self(text), lease))
        shot = wb.win_root_wsl() / "browsers" / lease / "shot.png"
        try:
            if rc == 0 and shot.exists() and shot.stat().st_size > 0:
                out.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(shot), out)
                status = "done"
            elif rc == 124 or "SGJOB timeout" in text:
                status = "timeout"
        finally:
            removed = _remove_profile(lease)
            con.execute("UPDATE leases SET status=?, note=? WHERE id=?",
                        (status, f"rc={rc} {time.time() - t0:.1f}s profile_removed={removed}", lease))
            logf.unlink(missing_ok=True)
            (STATE / "slots" / f"{lease}.enc").unlink(missing_ok=True)
        if status != "done":
            raise RuntimeError(f"screenshot {status} (rc={rc}){_diagnose(text)}: {text.strip()[-300:]}")
        return {"lease": lease, "out": str(out), "seconds": round(time.time() - t0, 1), "profile_removed": removed}


def _alloc_port(con) -> int:
    b = cfg()["browser"]
    used = {r[0] for r in con.execute("SELECT port FROM leases WHERE kind='cdp' AND status='active'")}
    listening = wb.listening_ports()
    for port in range(int(b["cdp_port_min"]), int(b["cdp_port_max"]) + 1):
        if port not in used and port not in listening:
            return port
    raise RuntimeError("no free CDP port in the managed range")


def cdp_start(owner: str, ttl_s: int | None = None, size: str = "1440,1000", wait_s: float = 20) -> dict:
    """Start a managed CDP browser on a free port. It ends at its TTL even if nobody stops it."""
    b = cfg()["browser"]
    ttl = min(int(ttl_s or b["cdp_default_ttl_s"]), int(b["cdp_max_ttl_s"]))
    owner = _owner(owner)
    wb.install_windows_files()
    root = wb.win_root()
    con = db()
    (STATE / "slots").mkdir(parents=True, exist_ok=True)
    with open(STATE / "slots" / "cdp-alloc.lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        port = _alloc_port(con)
        lease = f"cdp-{owner}-{port}-{secrets.token_hex(3)}"
        prof_w = f"{root}\\browsers\\{lease}"
        args = BASE_ARGS + [f"--user-data-dir={prof_w}", f"--window-size={size}", f"--remote-debugging-port={port}",
                            "about:blank"]   # no --remote-allow-origins: web pages must not be able to drive this browser
        logf = STATE / "slots" / f"{lease}.out"
        lf = open(logf, "w")
        p = subprocess.Popen(_sgjob_cmd(lease, ttl, False, args), stdin=subprocess.DEVNULL, stdout=lf, stderr=subprocess.STDOUT,
                             cwd=wb.WIN_CWD, start_new_session=True)
        con.execute("INSERT INTO leases VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (lease, "cdp", owner, port, prof_w, p.pid, None, time.time(), time.time() + ttl, "active", ""))
    deadline = time.time() + wait_s
    while time.time() < deadline:
        if p.poll() is not None:
            break
        if port in wb.listening_ports():
            win_pid = _parse_self(logf.read_text(errors="replace"))
            con.execute("UPDATE leases SET win_pid=? WHERE id=?", (win_pid, lease))
            return {"lease": lease, "port": port, "url": f"http://127.0.0.1:{port}", "expires_in_s": ttl,
                    "stop": f"sg browser stop {lease}"}
        time.sleep(0.5)
    cdp_stop(lease, reason="failed to start")
    text = logf.read_text(errors="replace") if logf.exists() else ""
    raise RuntimeError(f"CDP browser did not start{_diagnose(text)}: {text[-300:]}")


def cdp_stop(lease: str, reason: str = "stopped by owner") -> str:
    con = db()
    r = con.execute("SELECT * FROM leases WHERE id=?", (lease,)).fetchone()
    if not r:
        return "unknown lease"
    result = "not running"
    win_pid = r["win_pid"] or _parse_self((STATE / "slots" / f"{lease}.out").read_text(errors="replace")
                                          if (STATE / "slots" / f"{lease}.out").exists() else "")
    if win_pid:
        # Killing the sgjob host closes the Job handle; Windows then kills the whole Chrome tree.
        result = wb.kill_tree_guarded(win_pid, _host_identity(lease), ("powershell.exe",))
    if r["host_pid"]:
        try:
            os.kill(r["host_pid"], 15)
        except (ProcessLookupError, PermissionError):
            pass
    time.sleep(1)
    removed = _remove_profile(lease)
    con.execute("UPDATE leases SET status='stopped', note=? WHERE id=?", (f"{reason}; {result}; profile_removed={removed}", lease))
    (STATE / "slots" / f"{lease}.out").unlink(missing_ok=True)
    (STATE / "slots" / f"{lease}.enc").unlink(missing_ok=True)
    audit(con, "browser", "stop", lease, reason, False, result)
    return result
