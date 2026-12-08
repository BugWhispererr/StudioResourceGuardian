"""Retention policies. Default action is "report". Deletion is refused for anything that looks protected."""
from __future__ import annotations

import os
import re
import shutil
import time
from pathlib import Path

from .core import audit, cfg

# Never deleted automatically, whatever the config says.
PROTECTED = re.compile(
    r"(/\.git(/|$)|\.(db|sqlite3?|db-wal|db-shm)$|/exports?(/|$)|/out(/|$)|/approved|/final|/sources?(/|$)|"
    r"/datasets?(/|$)|credential|secret|\.env$|/\.ssh|/\.gnupg|/Documents|/Desktop|/Downloads|/Pictures|/Videos|/Music|"
    r"/\.cache/huggingface|/models?(/|$)|/data(/|$)|/footage|/originals?|/backups?(/|$))", re.I)


def _expand(path: str) -> str:
    """Expand ~ and the {win_root} placeholder (this instance's Windows folder, seen from WSL)."""
    if "{win_root}" in path:
        from . import winbridge as wb
        path = path.replace("{win_root}", str(wb.win_root_wsl()))
    return os.path.expanduser(path)


def allowed_delete_roots() -> tuple[str, ...]:
    """This instance's own browser-profile folder (always owned) plus [storage] delete_roots chosen by the user."""
    roots = []
    try:
        from . import winbridge as wb
        if wb.available():
            roots.append(str(wb.win_root_wsl() / "browsers") + "/")
    except Exception:  # noqa: BLE001 - no Windows side: nothing owned there
        pass
    for r in cfg()["storage"].get("delete_roots", []):
        r = _expand(r).rstrip("/")
        if r and r != "" and len(Path(r).parts) >= 3:   # refuse "/", "/home", "/mnt" and similar
            roots.append(r + "/")
    return tuple(roots)


def _size(p: Path, limit: int = 20000) -> int:
    if p.is_symlink():
        return 0
    if p.is_file():
        return p.stat().st_size
    total, n = 0, 0
    for root, _dirs, files in os.walk(p):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
            n += 1
            if n > limit:
                return total
    return total


def deletable(path: Path) -> tuple[bool, str]:
    s = str(path)
    if PROTECTED.search(s):
        return False, "protected path pattern"
    if not any(s.startswith(r) for r in allowed_delete_roots()):
        return False, "outside allowed delete roots"
    return True, ""


def run_retention(con, dry_run: bool, apply: bool = True) -> list[dict]:
    out = []
    now = time.time()
    for rule in cfg().get("retention", []):
        try:
            root = Path(_expand(rule["path"]))
        except Exception:  # noqa: BLE001 - e.g. {win_root} without Windows interop
            continue
        if not root.is_dir():
            continue
        cands, total = [], 0
        try:
            entries = list(root.glob(rule.get("glob", "*")))
        except OSError:
            continue
        for e in entries:
            try:
                age_d = (now - e.lstat().st_mtime) / 86400
            except OSError:
                continue
            if age_d < rule["max_age_days"]:
                continue
            sz = _size(e)
            total += sz
            cands.append((e, age_d, sz))
        deleted, refused = 0, 0
        if rule.get("action") == "delete" and apply:
            for e, age_d, sz in cands:
                ok, why = deletable(e)
                if not ok:
                    refused += 1
                    audit(con, "storage", "refuse-delete", str(e), why, dry_run, "refused")
                    continue
                result = "dry-run"
                if not dry_run:
                    if e.is_dir() and not e.is_symlink():
                        shutil.rmtree(e, ignore_errors=True)
                    else:
                        e.unlink(missing_ok=True)
                    result = "deleted" if not e.exists() else "failed"
                    deleted += result == "deleted"
                audit(con, "storage", "delete-expired", str(e), f"{rule['name']}: age {age_d:.1f} d > {rule['max_age_days']} d",
                      dry_run, result)
        out.append({"rule": rule["name"], "path": str(root), "action": rule.get("action", "report"),
                    "candidates": len(cands), "mb": round(total / 1e6, 1), "deleted": deleted, "refused": refused})
    return out


def disks() -> list[dict]:
    """Root filesystem plus mounted Windows drives (/mnt/<letter>)."""
    out, seen = [], set()
    cands = [("/", "/")]
    try:
        with open("/proc/mounts") as f:
            for line in f:
                parts = line.split()
                if len(parts) > 2 and parts[2] in ("9p", "drvfs", "virtiofs") and re.fullmatch(r"/mnt/[a-z]", parts[1]):
                    cands.append((parts[1][-1].upper() + ":", parts[1]))
    except OSError:
        pass
    for name, p in cands:
        try:
            u = shutil.disk_usage(p)
        except OSError:
            continue
        if (u.total, u.free) in seen and p != "/":
            continue
        seen.add((u.total, u.free))
        out.append({"name": name, "free_gb": round(u.free / 1e9, 1), "total_gb": round(u.total / 1e9, 1),
                    "used_pct": round(100 * u.used / u.total, 1) if u.total else 0})
    return out
