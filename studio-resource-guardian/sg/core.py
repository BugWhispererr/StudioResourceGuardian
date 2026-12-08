"""Shared paths, configuration, SQLite state, logging and the audit trail.

Environment overrides (all optional), so several independent instances can run on one machine:
  SG_CONFIG   configuration file           (default: <repo>/config/guardian.toml, else the bundled example)
  SG_STATE    state directory              (default: $XDG_STATE_HOME/studio-guardian or ~/.local/state/studio-guardian)
  SG_SERVICE  systemd user unit name       (default: studio-guardian)
"""
from __future__ import annotations

import copy
import json
import logging
import logging.handlers
import os
import re
import sqlite3
import time
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_CONFIG = ROOT / "config" / "guardian.example.toml"
_default_cfg = ROOT / "config" / "guardian.toml"
CONFIG = Path(os.environ.get("SG_CONFIG") or (_default_cfg if _default_cfg.exists() else EXAMPLE_CONFIG))
_xdg = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
STATE = Path(os.environ.get("SG_STATE") or Path(_xdg) / "studio-guardian")
SERVICE = os.environ.get("SG_SERVICE") or "studio-guardian"
if not re.fullmatch(r"[A-Za-z0-9_.@-]{1,64}", SERVICE):
    raise SystemExit(f"invalid SG_SERVICE {SERVICE!r}")
DB_PATH = STATE / "guardian.db"
LOG_DIR = STATE / "logs"

# Every key the code reads has a default here, so a minimal or older config file keeps working.
DEFAULTS: dict = {
    "guardian": {"dry_run": True, "kill_legacy_browsers": False, "dashboard_port": 8820, "wsl_interval_s": 15,
                 "windows_interval_s": 60, "scan_interval_s": 60, "health_interval_s": 120, "history_days": 14,
                 "auto_mode": True, "redact_commands": False,
                 "protect_patterns": [r"\bffmpeg\b", "remotion", r"\brender\b", "whisper", "faster_whisper",
                                      "ctranslate2", "wav2vec", r"\bblender\b"]},
    "pressure": {"win_avail_constrained": 1200, "win_avail_critical": 600, "win_avail_recover": 1800,
                 "wsl_avail_constrained": 1800, "wsl_avail_critical": 900, "wsl_avail_recover": 2800,
                 "pages_in_sustained": 2000, "swapin_sustained_kbs": 4000, "enter_samples": 2, "leave_samples": 3},
    "scheduler": {"wsl_reserve_mb": 1500, "win_reserve_mb": 700, "vram_total_mb": 0, "vram_reserve_mb": 300,
                  "stale_heartbeat_s": 300, "optional_types": ["discovery", "maintenance", "archive", "indexing"],
                  "light_types": ["upload", "metadata", "notify"], "heavy_types": ["render", "transcribe", "gpu", "analysis"]},
    "gpu": {"lock_file": "", "extra_lock_files": [], "poll_s": 2.0},
    "modes": {"performance": {"max_heavy": 1, "run_optional": False},
              "balanced": {"max_heavy": 2, "run_optional": True},
              "idle": {"max_heavy": 2, "run_optional": True}},
    "browser": {"chrome": "", "win_root": "", "max_screenshots": 2, "screenshot_timeout_s": 45, "cdp_port_min": 9400,
                "cdp_port_max": 9449, "cdp_default_ttl_s": 7200, "cdp_max_ttl_s": 28800, "mem_cap_mb": 3000,
                "legacy_abandon_age_h": 6, "legacy_profiles": []},
    "remote": {"glances_url": "", "timeout_s": 4},
    "storage": {"delete_roots": []},
    "studios": {},
    "retention": [],
}

_cfg: dict | None = None
_cfg_mtime = 0.0


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) and k != "studios" else v
    return out


def cfg(reload: bool = False) -> dict:
    """Configuration merged over DEFAULTS, reloaded automatically when the file changes."""
    global _cfg, _cfg_mtime
    m = CONFIG.stat().st_mtime
    if _cfg is None or reload or m != _cfg_mtime:
        with open(CONFIG, "rb") as f:
            raw = tomllib.load(f)
        if "oracle" in raw and "remote" not in raw:   # name used by early private builds
            raw["remote"] = raw.pop("oracle")
        _cfg = _merge(DEFAULTS, raw)
        _cfg_mtime = m
    return _cfg


def ensure_dirs() -> None:
    for d in (STATE, LOG_DIR, STATE / "slots", STATE / "config-backups"):
        d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(STATE, 0o700)   # job command lines and audit entries can be sensitive
    except OSError:
        pass


SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs(
  id TEXT PRIMARY KEY, studio TEXT, type TEXT, priority INTEGER, ram_mb INTEGER, vram_mb INTEGER, cpu REAL,
  cmd TEXT, cwd TEXT, status TEXT, created REAL, started REAL, ended REAL, heartbeat REAL,
  progress REAL, message TEXT, wrapper_pid INTEGER, wrapper_start INTEGER, pgid INTEGER,
  exit_code INTEGER, peak_rss_mb INTEGER, wait_reason TEXT);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status);
CREATE TABLE IF NOT EXISTS metrics(ts REAL PRIMARY KEY, data TEXT);
CREATE TABLE IF NOT EXISTS studio_usage(ts REAL, studio TEXT, rss_mb INTEGER, cpu REAL, procs INTEGER);
CREATE INDEX IF NOT EXISTS su_ts ON studio_usage(ts);
CREATE TABLE IF NOT EXISTS audit(ts REAL, kind TEXT, action TEXT, target TEXT, reason TEXT, dry_run INTEGER, result TEXT);
CREATE INDEX IF NOT EXISTS audit_ts ON audit(ts);
CREATE TABLE IF NOT EXISTS leases(
  id TEXT PRIMARY KEY, kind TEXT, owner TEXT, port INTEGER, profile TEXT, host_pid INTEGER, win_pid INTEGER,
  created REAL, expires REAL, status TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
"""


def db() -> sqlite3.Connection:
    ensure_dirs()
    con = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA busy_timeout=30000")
    con.executescript(SCHEMA)
    return con


def get_setting(con: sqlite3.Connection, key: str, default=None):
    r = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return json.loads(r[0]) if r else default


def set_setting(con: sqlite3.Connection, key: str, value) -> None:
    con.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value)))


def logger(name: str = "guardian") -> logging.Logger:
    log = logging.getLogger(f"sg.{name}")
    if not log.handlers:
        ensure_dirs()
        h = logging.handlers.RotatingFileHandler(LOG_DIR / f"{name}.log", maxBytes=1_000_000, backupCount=5)
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(h)
        log.setLevel(logging.INFO)
        log.propagate = False
    return log


def audit(con: sqlite3.Connection, kind: str, action: str, target: str, reason: str, dry_run: bool,
          result: str = "") -> None:
    """Every automated or manual action (and every 'would do') is recorded with its reason."""
    con.execute("INSERT INTO audit VALUES(?,?,?,?,?,?,?)", (time.time(), kind, action, target, reason, int(dry_run), result))
    logger("audit").info("%s %s %s%s | %s | %s", kind, action, "[dry-run] " if dry_run else "", target, reason, result)
