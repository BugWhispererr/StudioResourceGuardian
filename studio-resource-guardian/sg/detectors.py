"""Ownership-aware detectors. Each returns findings; only confirmed, owned items are ever acted on."""
from __future__ import annotations

import json
import os
import re
import time
import urllib.request
from collections import defaultdict
from pathlib import Path

from . import procs, winbridge as wb
from .core import ROOT, audit, cfg

_pat_cache: tuple = ((), None)


def protected_pattern() -> re.Pattern:
    """Command-line patterns of heavy media/ML work that is never interrupted automatically ([guardian] protect_patterns)."""
    global _pat_cache
    pats = tuple(cfg()["guardian"]["protect_patterns"])
    if _pat_cache[0] != pats:
        _pat_cache = (pats, re.compile("|".join(f"(?:{x})" for x in pats) or r"(?!x)x", re.I))
    return _pat_cache[1]


def _is_self(cmd: str) -> bool:
    """The guardian's own processes (and any guardian wrapper) are never reported as heavy work."""
    head = [os.path.basename(t) for t in cmd.split(" ")[:2]]
    return str(ROOT) in cmd or any(t.startswith(("sguard", "sg-shot")) for t in head) or head[0] == "grep"


def studio_of(p: procs.Proc) -> str | None:
    for key, s in cfg()["studios"].items():
        path = s.get("path")
        if path and (p.cwd == path or p.cwd.startswith(path + "/") or path + "/" in p.cmd.split(" ")[0]):
            return key
    return None


def attribute(all_procs: dict[int, procs.Proc]) -> dict[str, list[procs.Proc]]:
    out: dict[str, list[procs.Proc]] = defaultdict(list)
    for p in all_procs.values():
        k = studio_of(p)
        if k:
            out[k].append(p)
    return out


def active_renders(all_procs: dict[int, procs.Proc]) -> list[dict]:
    """Running heavy media processes: shown as protected, never terminated."""
    pat = protected_pattern()
    hits = {p.pid for p in all_procs.values() if pat.search(p.cmd) and not _is_self(p.cmd)}
    out = []
    for pid in hits:
        anc, top = all_procs[pid].ppid, True
        while anc in all_procs and anc > 1:   # report only the top of each render tree
            if anc in hits:
                top = False
                break
            anc = all_procs[anc].ppid
        if top:
            p = all_procs[pid]
            tree = [p] + procs.children_of(all_procs, pid)
            out.append({"pid": pid, "studio": studio_of(p) or "?", "procs": len(tree),
                        "rss_mb": round(sum(x.rss_mb for x in tree)), "cmd": p.cmd[:120]})
    return out


def duplicate_workers(by_studio: dict[str, list[procs.Proc]], listen_ports: set[int]) -> list[dict]:
    """Singleton roles running more than once for one data dir, and workers whose server is gone. Report only."""
    findings = []
    for key, plist in by_studio.items():
        s = cfg()["studios"][key]
        singles = [re.compile(x) for x in s.get("singletons", [])]
        if not singles and not s.get("port_env"):
            continue
        groups: dict[tuple, list[procs.Proc]] = defaultdict(list)
        for p in plist:
            env = procs.read_env(p.pid) if (s.get("data_env") or s.get("port_env")) else {}
            data = env.get(s.get("data_env", ""), "default")
            for rx in singles:
                if rx.search(p.cmd):
                    groups[(rx.pattern, data)].append(p)
            port = env.get(s.get("port_env", ""))
            if (port and port.isdigit() and int(port) not in listen_ports and any(rx.search(p.cmd) for rx in singles)
                    and proc_age_s(p) > 3600):   # ignore short server restarts
                findings.append({"kind": "worker-without-server", "level": "warn", "studio": key, "target": f"pid {p.pid}",
                                 "msg": f"{p.cmd[:70]} (data={data}) runs but its server port {port} is not listening",
                                 "pids": [p.pid]})
        for (role, data), ps in groups.items():
            if len(ps) > 1:
                findings.append({"kind": "duplicate-worker", "level": "warn", "studio": key,
                                 "target": ", ".join(str(p.pid) for p in ps),
                                 "msg": f"{len(ps)} processes for role '{role}' on data dir {data}", "pids": [p.pid for p in ps]})
    return findings


_BOOT = None


def _boot_time() -> float:
    global _BOOT
    if _BOOT is None:
        with open("/proc/stat") as f:
            for line in f:
                if line.startswith("btime"):
                    _BOOT = float(line.split()[1])
    return _BOOT


def proc_age_s(p: procs.Proc) -> float:
    return time.time() - (_boot_time() + p.start / procs.CLK)


_reported: dict[str, float] = {}


def audit_once(con, kind, action, target, reason, dry_run, result, every_s: float = 6 * 3600) -> None:
    """Audit report-only / dry-run findings once per target per period (real actions are always audited)."""
    key = f"{kind}|{action}|{target}"
    if time.time() - _reported.get(key, 0) >= every_s:
        _reported[key] = time.time()
        audit(con, kind, action, target, reason, dry_run, result)


def legacy_owner(udd: str) -> str | None:
    u = udd.lower()
    for pat, studio in cfg()["browser"]["legacy_profiles"]:
        if pat.lower() in u:
            return studio
    return None


def browsers(win: dict, con, dry_run: bool) -> list[dict]:
    """Classify Windows automation browsers. Never touches normal user browsers (no --headless/--remote-debugging)."""
    b = cfg()["browser"]
    findings = []
    managed_root = wb.win_root().lower() + "\\browsers\\"
    active = {r["profile"].lower(): r for r in con.execute("SELECT * FROM leases WHERE status='active'")}
    clients = defaultdict(int)
    for port, _pid in win.get("established", []):
        clients[port] += 1
    for a in win.get("automation", []):
        udd = (a.get("udd") or "").lower()
        if a["name"].lower() == "brave.exe":
            findings.append({"kind": "browser-unknown", "level": "info", "target": f"brave {a['pid']}",
                             "msg": "Brave with automation flags: never touched", "pid": a["pid"]})
            continue
        if udd.startswith(managed_root):
            lease = active.get(udd)
            if lease and lease["expires"] > time.time():
                findings.append({"kind": "browser-managed", "level": "info", "studio": lease["owner"], "target": lease["id"],
                                 "msg": f"active lease, {a['tree_mb']} MB, expires in {int(lease['expires'] - time.time())}s",
                                 "pid": a["pid"]})
                continue
            why = "lease expired" if lease else "no active lease"
            result = "dry-run"
            if not dry_run:
                result = wb.kill_tree_guarded(a["pid"], ["--headless", managed_root.rstrip("\\")], ("chrome.exe", "msedge.exe"))
            (audit_once if dry_run else audit)(con, "browser", "kill-managed-orphan", f"pid {a['pid']} {udd}", why,
                                               dry_run, result)
            findings.append({"kind": "browser-orphan-managed", "level": "action", "target": f"pid {a['pid']}",
                             "msg": f"managed browser with {why}: {result}", "pid": a["pid"]})
            continue
        owner = legacy_owner(udd)
        abandoned = (a["age_h"] >= b["legacy_abandon_age_h"] and not a["parent_alive"]
                     and (a["port"] == 0 or clients.get(a["port"], 0) == 0))
        if owner and abandoned:
            reason = (f"pre-guardian {owner} browser, age {a['age_h']:.1f} h, parent {a['ppid']} gone, "
                      f"no CDP client on port {a['port']}, {a['tree_mb']} MB")
            act = cfg()["guardian"].get("kill_legacy_browsers", False) and not dry_run
            result = wb.kill_tree_guarded(a["pid"], ["--headless", udd], ("chrome.exe", "msedge.exe")) if act else \
                ("dry-run" if dry_run else "report-only (kill_legacy_browsers=false)")
            (audit if act else audit_once)(con, "browser", "kill-legacy-abandoned" if act else "report-legacy-abandoned",
                                           f"pid {a['pid']}", reason, not act, result)
            findings.append({"kind": "browser-abandoned", "level": "action" if act else "warn", "studio": owner,
                             "target": f"pid {a['pid']}", "msg": f"{reason}: {result}", "pid": a["pid"],
                             "tree_mb": a["tree_mb"]})
        elif owner:
            findings.append({"kind": "browser-legacy", "level": "info", "studio": owner, "target": f"pid {a['pid']}",
                             "msg": f"pre-guardian automation browser in use or young (age {a['age_h']:.1f} h)", "pid": a["pid"]})
        else:
            findings.append({"kind": "browser-unknown", "level": "info", "target": f"pid {a['pid']}",
                             "msg": f"unregistered automation browser ({udd or 'default profile'}): reported, never terminated",
                             "pid": a["pid"]})
    # CDP port conflicts: several Windows processes listening on one port (e.g. 127.0.0.1 and [::1])
    by_port = defaultdict(set)
    for port, pid, _addr in win.get("listen", []):
        by_port[port].add(pid)
    autop = {a["pid"]: a for a in win.get("automation", [])}
    for port, pids in by_port.items():
        if len(pids) > 1 and any(p in autop for p in pids):
            findings.append({"kind": "port-conflict", "level": "warn", "target": f"port {port}",
                             "msg": f"{len(pids)} processes listen on {port} (pids {sorted(pids)}): clients may reach the wrong browser"})
    return findings


def leases_sweep(con, win: dict, dry_run: bool) -> list[dict]:
    """End leases whose browser is gone; remove their profiles (owned files)."""
    findings = []
    live = {(a.get("udd") or "").lower() for a in win.get("automation", [])}
    for r in con.execute("SELECT * FROM leases WHERE status='active'").fetchall():
        if r["profile"].lower() in live:
            continue
        if r["kind"] == "screenshot" and procs.alive(r["host_pid"]) and r["expires"] > time.time():
            continue   # still starting
        if r["kind"] == "cdp" and time.time() - r["created"] < 60:
            continue
        con.execute("UPDATE leases SET status='ended', note=COALESCE(note,'')||' ended: browser gone' WHERE id=?", (r["id"],))
        findings.append({"kind": "lease", "level": "info", "target": r["id"], "msg": "browser gone; lease closed"})
    return findings


def services(state: dict) -> list[dict]:
    """HTTP health of registered WSL studios; tracks PID changes on their port to spot crash loops."""
    findings = []
    for key, s in cfg()["studios"].items():
        if s.get("windows"):
            continue
        url = f"http://127.0.0.1:{s['port']}{s.get('health', '/')}"
        t0 = time.time()
        try:
            with urllib.request.urlopen(url, timeout=3) as r:
                ok, code = 200 <= r.status < 400, r.status
        except Exception as e:  # noqa: BLE001
            ok, code = False, type(e).__name__
        st = state.setdefault(key, {"restarts": [], "pid": None, "up": None})
        st.update({"up": ok, "code": code, "ms": int((time.time() - t0) * 1000), "checked": time.time()})
    return findings


def track_restarts(state: dict, listen_pids: dict[int, int]) -> list[dict]:
    findings = []
    for key, s in cfg()["studios"].items():
        if s.get("windows"):
            continue
        st = state.setdefault(key, {"restarts": [], "pid": None, "up": None})
        pid = listen_pids.get(s["port"])
        if pid and st["pid"] and pid != st["pid"]:
            st["restarts"].append(time.time())
        if pid:
            st["pid"] = pid
        st["restarts"] = [t for t in st["restarts"] if time.time() - t < 3600]
        if len(st["restarts"]) >= 3:
            findings.append({"kind": "crash-loop", "level": "warn", "studio": key, "target": f"port {s['port']}",
                             "msg": f"server PID changed {len(st['restarts'])} times in the last hour"})
    return findings


def memory_growth(con) -> list[dict]:
    findings = []
    since = time.time() - 7200
    rows = con.execute("SELECT studio, MIN(rss_mb) mn, MAX(ts) t FROM studio_usage WHERE ts>? GROUP BY studio", (since,)).fetchall()
    for r in rows:
        cur = con.execute("SELECT rss_mb FROM studio_usage WHERE studio=? ORDER BY ts DESC LIMIT 1", (r["studio"],)).fetchone()
        if cur and r["mn"] and cur[0] > 1.5 * r["mn"] and cur[0] - r["mn"] > 500:
            findings.append({"kind": "memory-growth", "level": "warn", "studio": r["studio"], "target": r["studio"],
                             "msg": f"RSS grew from {r['mn']} MB to {cur[0]} MB within 2 h"})
    return findings


def stale_pidfiles() -> list[dict]:
    """Registered pid files (studio `pidfiles` globs) that point at dead processes (report only)."""
    findings = []
    for key, s in cfg()["studios"].items():
        if not s.get("path"):
            continue
        pfs = []
        for g in s.get("pidfiles", []):
            pfs += list(Path(s["path"]).glob(g))[:20]
        for pf in pfs[:20]:
            try:
                pid = int(pf.read_text().strip() or 0)
            except (OSError, ValueError):
                continue
            if pid and not procs.alive(pid):
                findings.append({"kind": "stale-pidfile", "level": "info", "studio": key, "target": str(pf),
                                 "msg": f"points to dead pid {pid}"})
    return findings


def remote() -> dict:
    """Optional read-only Glances endpoint ([remote] glances_url). Never used to run anything remotely."""
    o = cfg()["remote"]
    url = o.get("glances_url")
    if not url:
        return {"state": "not configured"}
    t0 = time.time()
    try:
        with urllib.request.urlopen(f"{url}/api/4/quicklook", timeout=o.get("timeout_s", 4)) as r:
            q = json.loads(r.read())
        with urllib.request.urlopen(f"{url}/api/4/load", timeout=o.get("timeout_s", 4)) as r:
            ld = json.loads(r.read())
        return {"state": "online", "cpu_pct": q.get("cpu"), "mem_pct": q.get("mem"), "swap_pct": q.get("swap"),
                "load1": ld.get("min1"), "ms": int((time.time() - t0) * 1000), "checked": time.time()}
    except Exception as e:  # noqa: BLE001 - a remote failure must never affect the guardian
        return {"state": "offline", "error": f"{type(e).__name__}: {str(e)[:100]}", "checked": time.time()}
