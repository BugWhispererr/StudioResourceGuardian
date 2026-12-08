"""Minimal dashboard + JSON API on 127.0.0.1. Mutating calls need the X-SG header (blocks cross-site requests)."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import storage
from .core import SERVICE, audit, cfg, db, get_setting, set_setting

HTML = Path(__file__).with_name("dashboard.html")


def state(g, con) -> dict:
    snap = get_setting(con, "latest") or {}
    jobs = [dict(r) for r in con.execute(
        "SELECT id,studio,type,priority,ram_mb,vram_mb,status,created,started,ended,progress,message,exit_code,"
        "peak_rss_mb,wait_reason FROM jobs WHERE status IN ('queued','running') OR ended>? ORDER BY created DESC LIMIT 60",
        (time.time() - 86400,))]
    studios = []
    for key, s in cfg()["studios"].items():
        h = g.health.get(key, {})
        u = g.usage.get(key, {})
        studios.append({"key": key, "name": s.get("name", key), "port": s.get("port"), "windows": bool(s.get("windows")),
                        "up": h.get("up"), "code": h.get("code"), "ms": h.get("ms"), "rss_mb": u.get("rss_mb", 0),
                        "cpu_pct": u.get("cpu_pct", 0), "procs": u.get("procs", 0), "ctl": bool(s.get("ctl")),
                        "restarts_1h": len(h.get("restarts", []))})
    leases = [dict(r) for r in con.execute("SELECT id,kind,owner,port,created,expires FROM leases WHERE status='active'")]
    return {"now": time.time(), "metrics": snap, "mode": g.mode(), "mode_auto": g.mode_auto,
            "mode_override": get_setting(con, "mode_override"), "paused": get_setting(con, "paused", False),
            "dry_run": cfg()["guardian"]["dry_run"], "studios": studios, "jobs": jobs, "findings": _redact(g.findings),
            "service": SERVICE,
            "renders": _redact(g.renders), "remote": g.remote, "disks": storage.disks(), "guardian": g.self_usage(),
            "leases": leases, "retention": get_setting(con, "retention", [])}


_PATHISH = re.compile(r"(/[^\s'\"|]+|[A-Za-z]:\\[^\s'\"|]+)")


def _redact(items: list[dict]) -> list[dict]:
    """[guardian] redact_commands: hide paths and arguments in what the dashboard shows (for screenshots/sharing)."""
    if not cfg()["guardian"].get("redact_commands"):
        return items
    out = []
    for it in items:
        d = dict(it)
        for k in ("cmd", "msg", "target"):
            if isinstance(d.get(k), str):
                v = _PATHISH.sub(lambda m: "…/" + os.path.basename(m.group(0).replace("\\", "/").rstrip("/")), d[k])
                d[k] = v.split(" ")[0] + " …" if k == "cmd" else v
        out.append(d)
    return out


def history(con, hours: float) -> list[dict]:
    rows = con.execute("SELECT ts,data FROM metrics WHERE ts>? ORDER BY ts", (time.time() - hours * 3600,)).fetchall()
    step = max(1, len(rows) // 360)
    keep = ("wsl_avail_mb", "win_avail_mb", "win_commit_mb", "wsl_cpu_pct", "win_cpu_pct", "gpu_util_pct", "vram_used_mb",
            "chrome_procs", "automation_browsers", "win_pages_in_s", "pressure", "guardian_rss_mb", "wsl_swap_used_mb")
    out = []
    for r in rows[::step]:
        d = json.loads(r["data"])
        out.append({"ts": r["ts"], **{k: d.get(k) for k in keep}})
    return out


def studio_command(key: str, s: dict, action: str) -> list[str]:
    """Command for a studio control action.

    Under systemd the guardian's own unit has a small MemoryMax. Anything it starts directly would live in that cgroup
    and inherit the cap, so start/restart run in a transient user scope instead: the studio gets its own cgroup under
    the user slice (no inherited limit; optional per-studio `memory_max`, e.g. "6G"), and survives guardian restarts.
    """
    base = ["bash", s["ctl"], action]
    if action not in ("start", "restart") or not os.environ.get("INVOCATION_ID") or not shutil.which("systemd-run"):
        return base
    unit = f"sg-{re.sub(r'[^A-Za-z0-9_-]', '-', key)[:40]}-{int(time.time())}"
    cmd = ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit={unit}",
           f"--description=studio {key} (started by {SERVICE})"]
    if s.get("memory_max"):
        cmd.append(f"--property=MemoryMax={s['memory_max']}")
    return cmd + base


def studio_action(con, g, key: str, action: str, force: bool) -> tuple[int, str]:
    s = cfg()["studios"].get(key)
    if not s or not s.get("ctl") or action not in ("start", "stop", "restart", "status"):
        return 400, "unknown studio or action"
    if action in ("stop", "restart") and not force:
        running = con.execute("SELECT id FROM jobs WHERE studio=? AND status='running'", (key,)).fetchall()
        renders = [r for r in g.renders if r["studio"] == key]
        if running or renders:
            return 409, f"refused: {len(running)} registered job(s) and {len(renders)} render process(es) active in {key}"
    r = subprocess.run(studio_command(key, s, action), cwd=s["path"], capture_output=True, text=True, timeout=90,
                       start_new_session=True)
    out = (r.stdout + r.stderr).strip()[-500:]
    if action != "status":
        audit(con, "studio", action, key, "manual (dashboard/CLI)", False, f"rc={r.returncode} {out[:200]}")
    return (200 if r.returncode == 0 else 500), out


def safe_cleanup(g, con) -> dict:
    """Manual 'safe cleanup': one detector pass + retention. Same ownership rules and dry-run setting as automatic."""
    g.scan()
    g.maintenance()
    acts = [f for f in g.findings if f.get("level") == "action"]
    audit(con, "cleanup", "manual", "machine", "safe cleanup requested", cfg()["guardian"]["dry_run"],
          f"{len(acts)} action findings")
    return {"actions": acts, "retention": g.retention, "dry_run": cfg()["guardian"]["dry_run"]}


class Handler(BaseHTTPRequestHandler):
    g = None
    local = threading.local()

    def log_message(self, *a):
        pass

    def _con(self):
        if not hasattr(self.local, "con"):
            self.local.con = db()
        return self.local.con

    def _send(self, code: int, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        con = self._con()
        if u.path == "/":
            return self._send(200, HTML.read_bytes(), "text/html; charset=utf-8")
        if u.path == "/api/state":
            return self._send(200, state(self.g, con))
        if u.path == "/api/history":
            return self._send(200, history(con, float(q.get("hours", ["6"])[0])))
        if u.path == "/api/audit":
            rows = con.execute("SELECT * FROM audit ORDER BY ts DESC LIMIT ?", (int(q.get("limit", ["200"])[0]),)).fetchall()
            return self._send(200, [dict(r) for r in rows])
        if u.path == "/api/health":
            return self._send(200, {"ok": True})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.headers.get("X-SG") != "1":
            return self._send(403, {"error": "missing X-SG header"})
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        con = self._con()
        p = urlparse(self.path).path
        if p == "/api/mode":
            m = body.get("mode")
            if m not in ("performance", "balanced", "idle", "auto"):
                return self._send(400, {"error": "bad mode"})
            set_setting(con, "mode_override", None if m == "auto" else m)
            audit(con, "mode", f"override {m}", "machine", "manual", False, "")
            return self._send(200, {"mode": m})
        if p in ("/api/pause", "/api/resume"):
            set_setting(con, "paused", p == "/api/pause")
            audit(con, "queue", p.rsplit("/", 1)[1], "scheduler", "manual", False, "")
            return self._send(200, {"paused": p == "/api/pause"})
        if p == "/api/cleanup":
            return self._send(200, safe_cleanup(self.g, con))
        if p == "/api/studio":
            code, out = studio_action(con, self.g, body.get("key", ""), body.get("action", ""), bool(body.get("force")))
            return self._send(code, {"result": out})
        self._send(404, {"error": "not found"})


def serve(g, port: int):
    Handler.g = g
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    srv.daemon_threads = True
    srv.serve_forever()
