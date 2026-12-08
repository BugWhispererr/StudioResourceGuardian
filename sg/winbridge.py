"""Windows side (WSL2 only): one PowerShell sample, nvidia-smi, browser discovery and guarded process termination.

PowerShell is always started with -NoProfile -NonInteractive -EncodedCommand. Inline commands are not subject to the
script execution policy, so the guardian never passes -ExecutionPolicy Bypass and never changes any Windows setting.
The only file the guardian places on Windows is win/sgjob.cs (compiled in memory by Add-Type for each launch).
"""
from __future__ import annotations

import base64
import functools
import json
import os
import re
import shutil
import subprocess
from pathlib import Path, PureWindowsPath

from .core import ROOT, SERVICE, STATE, cfg

MARKER = "SgJobLauncher"   # appears (base64-encoded) in every sgjob host's command line


def is_wsl() -> bool:
    try:
        return "microsoft" in Path("/proc/sys/kernel/osrelease").read_text().lower()
    except OSError:
        return False


@functools.lru_cache(maxsize=None)
def _wslpath(flag: str, path: str) -> str | None:
    if not shutil.which("wslpath"):
        return None
    try:
        r = subprocess.run(["wslpath", flag, path], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def to_wsl(winpath: str) -> Path:
    """C:\\x\\y -> /mnt/c/x/y (honours a custom automount root through wslpath when available)."""
    got = _wslpath("-u", winpath)
    if got:
        return Path(got)
    p = PureWindowsPath(winpath)
    return Path("/mnt", p.drive[:1].lower(), *p.parts[1:])


def to_win(path: str | Path) -> str:
    got = _wslpath("-w", str(path))
    if got:
        return got
    parts = Path(path).parts
    if len(parts) >= 3 and parts[1] == "mnt" and len(parts[2]) == 1:
        return f"{parts[2].upper()}:\\" + "\\".join(parts[3:])
    raise ValueError(f"no Windows path for {path}")


@functools.lru_cache(maxsize=None)
def _system32() -> Path:
    for c in (_wslpath("-u", "C:\\Windows\\System32"), "/mnt/c/Windows/System32"):
        if c and Path(c).is_dir():
            return Path(c)
    return Path("/mnt/c/Windows/System32")


def _exe(name: str, rel: str) -> str:
    found = shutil.which(name)
    return found or str(_system32() / rel)


PS = _exe("powershell.exe", "WindowsPowerShell/v1.0/powershell.exe")
NVSMI = _exe("nvidia-smi.exe", "nvidia-smi.exe")
TASKKILL = _exe("taskkill.exe", "taskkill.exe")
NETSTAT = _exe("netstat.exe", "NETSTAT.EXE")
_tmp = _system32().parent / "Temp"
WIN_CWD = str(_tmp) if _tmp.is_dir() else str(_system32().parent.parent)   # a Windows cwd avoids "UNC path" warnings


def available() -> bool:
    """Windows interop usable: WSL2 with powershell.exe reachable (SG_NO_WINDOWS=1 turns Windows features off)."""
    return not os.environ.get("SG_NO_WINDOWS") and is_wsl() and Path(PS).exists()


def encode(script: str) -> str:
    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


def ps_args(script: str) -> list[str]:
    return [PS, "-NoProfile", "-NonInteractive", "-EncodedCommand", encode(script)]


def ps_quote(s: str) -> str:
    return "'" + str(s).replace("'", "''") + "'"


_UTF8 = "[Console]::OutputEncoding = [Text.Encoding]::UTF8; "


def ps(script: str, timeout: float = 60) -> subprocess.CompletedProcess:
    return subprocess.run(ps_args(_UTF8 + script), capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, cwd=WIN_CWD)


def default_folder_name() -> str:
    return "StudioGuardian" if SERVICE == "studio-guardian" else f"StudioGuardian-{SERVICE}"


def win_root() -> str:
    """Windows folder for helpers and temporary browser profiles.

    [browser] win_root, else <LocalAppData>\\StudioGuardian (or StudioGuardian-<SG_SERVICE> for a separately named
    instance, so a test instance never shares profiles with the main one). Detected once and cached in the state dir.
    """
    configured = cfg()["browser"].get("win_root") or ""
    if configured:
        return configured
    cache = STATE / "win_root.txt"
    try:
        v = cache.read_text(encoding="utf-8").strip()
        if v:
            return v
    except OSError:
        pass
    r = ps("[Environment]::GetFolderPath('LocalApplicationData')", timeout=30)
    base = r.stdout.strip()
    if not re.match(r"^[A-Za-z]:\\", base):
        raise RuntimeError(f"cannot determine LocalAppData (rc={r.returncode}): {r.stderr.strip()[:200]}")
    v = f"{base}\\{default_folder_name()}"
    STATE.mkdir(parents=True, exist_ok=True)
    cache.write_text(v, encoding="utf-8")
    return v


def win_root_wsl() -> Path:
    return to_wsl(win_root())


CHROME_CANDIDATES = (
    "{ProgramFiles}\\Google\\Chrome\\Application\\chrome.exe",
    "{ProgramFiles(x86)}\\Google\\Chrome\\Application\\chrome.exe",
    "{LocalAppData}\\Google\\Chrome\\Application\\chrome.exe",
    "{ProgramFiles(x86)}\\Microsoft\\Edge\\Application\\msedge.exe",
    "{ProgramFiles}\\Microsoft\\Edge\\Application\\msedge.exe",
)


def find_browser() -> str:
    """Configured [browser] chrome, else the first installed Chrome, else Microsoft Edge. Cached in the state dir."""
    configured = cfg()["browser"].get("chrome") or ""
    if configured:
        if not to_wsl(configured).exists():
            raise RuntimeError(f"configured browser not found: {configured}")
        return configured
    cache = STATE / "browser.txt"
    try:
        v = cache.read_text(encoding="utf-8").strip()
        if v and to_wsl(v).exists():
            return v
    except OSError:
        pass
    r = ps("$e=[Environment]; @($e::GetEnvironmentVariable('ProgramFiles'), $e::GetEnvironmentVariable('ProgramFiles(x86)'),"
           " $e::GetFolderPath('LocalApplicationData')) -join '|'", timeout=30)
    pf, pf86, lad = (r.stdout.strip().split("|") + ["", "", ""])[:3]
    env = {"ProgramFiles": pf, "ProgramFiles(x86)": pf86 or pf, "LocalAppData": lad}
    for tmpl in CHROME_CANDIDATES:
        cand = tmpl
        for k, v in env.items():
            cand = cand.replace("{" + k + "}", v)
        if re.match(r"^[A-Za-z]:\\", cand) and to_wsl(cand).exists():
            STATE.mkdir(parents=True, exist_ok=True)
            cache.write_text(cand, encoding="utf-8")
            return cand
    raise RuntimeError("no Chrome or Edge found; set [browser] chrome in the config")


def install_windows_files() -> list[str]:
    """Copy sgjob.cs to the local Windows folder (Add-Type reads it from there) and create browsers\\."""
    dst = win_root_wsl()
    (dst / "browsers").mkdir(parents=True, exist_ok=True)
    out = []
    src = ROOT / "win" / "sgjob.cs"
    if not (dst / "sgjob.cs").exists() or (dst / "sgjob.cs").read_bytes() != src.read_bytes():
        shutil.copyfile(src, dst / "sgjob.cs")
        out.append("sgjob.cs")
    return out


def sgjob_args(lease: str, sgjob_opts: list[str], program: str, program_args: list[str]) -> list[str]:
    """Command line that runs `program` inside a kill-on-close Job Object (see win/sgjob.cs)."""
    items = ", ".join(ps_quote(a) for a in [*sgjob_opts, "--", program, *program_args])
    script = (f"# {MARKER} {lease} {win_root()}\n"
              f"$ErrorActionPreference = 'Stop'\n"
              f"Add-Type -Path {ps_quote(win_root() + chr(92) + 'sgjob.cs')}\n"
              f"exit [SgJob]::Run([string[]]@({items}))\n")
    return ps_args(script)


def _sample_script() -> str:
    return (ROOT / "win" / "sample.ps1").read_text(encoding="utf-8")


def sample() -> dict:
    r = ps(_sample_script(), timeout=45)
    txt = r.stdout.strip()
    if not txt:
        raise RuntimeError(f"windows sample failed: {r.stderr.strip()[:300]}")
    d = json.loads(txt)
    d["listen"], d["established"] = connections()
    for k in ("automation", "sgjob", "workers"):   # PowerShell turns 1-item arrays into objects
        v = d.get(k)
        if v is None:
            d[k] = []
        elif isinstance(v, dict):
            d[k] = [v]
    return d


def gpu() -> dict:
    """NVIDIA telemetry through the Windows driver's nvidia-smi (WSL), else a native nvidia-smi. Optional."""
    exe = NVSMI if Path(NVSMI).exists() else shutil.which("nvidia-smi")
    if not exe:
        return {"gpu_error": "nvidia-smi not found"}
    try:
        r = subprocess.run([exe, "--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu",
                            "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=15,
                           cwd=WIN_CWD if exe == NVSMI else None)
        u, used, total, temp = [x.strip() for x in r.stdout.strip().splitlines()[0].split(",")]
        return {"gpu_util_pct": int(u), "vram_used_mb": int(used), "vram_total_mb": int(total), "gpu_temp_c": int(temp)}
    except Exception as e:  # noqa: BLE001 - GPU info is optional
        return {"gpu_error": str(e)[:120]}


def process_cmdline(pid: int) -> tuple[str, str] | None:
    """(name, command line) of a Windows process right now, or None if gone."""
    r = ps(f"$p=Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}'; if($p){{$p.Name; $p.CommandLine}}", timeout=30)
    lines = r.stdout.splitlines()
    if not lines:
        return None
    return lines[0].strip(), "\n".join(lines[1:]).strip()


NEVER_KILL = ("brave.exe", "explorer.exe", "svchost.exe", "csrss.exe", "winlogon.exe", "dwm.exe", "nvcontainer.exe",
              "nvdisplay.container.exe", "msmpeng.exe", "lsass.exe", "services.exe", "wininit.exe", "system")


def kill_tree_guarded(pid: int, must_contain: list[str], allowed_names: tuple[str, ...]) -> str:
    """Kill a Windows process tree only if, re-read right now, it is still the process we identified.

    Guards against PID reuse and against touching user applications: the name must be in `allowed_names`,
    never in NEVER_KILL, and the live command line must contain every string in `must_contain`.
    """
    info = process_cmdline(pid)
    if info is None:
        return "gone"
    name, cl = info[0].lower(), info[1].lower()
    if name in NEVER_KILL or name not in allowed_names:
        return f"refused: name {name}"
    for s in must_contain:
        if s.lower() not in cl:
            return f"refused: command line lacks {s[:40]!r}"
    r = subprocess.run([TASKKILL, "/PID", str(int(pid)), "/T", "/F"], capture_output=True, text=True, timeout=30, cwd=WIN_CWD)
    return "killed" if r.returncode == 0 else f"taskkill rc={r.returncode} {r.stdout.strip()[:120]}{r.stderr.strip()[:120]}"


def connections() -> tuple[list, list]:
    """One netstat.exe call (~0.1 s): listeners [(port, pid, addr)] and loopback connections [(remote_port, pid)]."""
    r = subprocess.run([NETSTAT, "-ano"], capture_output=True, text=True, timeout=20, cwd=WIN_CWD)
    listen, est = [], []
    for line in r.stdout.splitlines():
        parts = line.split()
        if len(parts) != 5 or parts[0] != "TCP":
            continue
        local, remote, state, pid = parts[1], parts[2], parts[3], int(parts[4])
        if state == "LISTENING":
            addr, port = local.rsplit(":", 1)
            listen.append([int(port), pid, addr])
        elif state == "ESTABLISHED" and (remote.startswith("127.") or remote.startswith("[::1]")):
            est.append([int(remote.rsplit(":", 1)[1]), pid])
    return listen, est


def listening_ports() -> dict[int, list[int]]:
    """Windows TCP listeners: port -> [pids]."""
    out: dict[int, list[int]] = {}
    for port, pid, _addr in connections()[0]:
        out.setdefault(port, []).append(pid)
    return out


def managed_processes() -> list[dict]:
    """Windows processes owned by this instance: sgjob hosts (decoded marker + win_root) and browsers in its profiles."""
    root = win_root()
    script = (f"$root = {ps_quote(root)}; $like = '*' + $root + '\\*'; "
              "Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID } | ForEach-Object { "
              "$cl = [string]$_.CommandLine; $hit = $cl -like $like; "
              "if (-not $hit -and $_.Name -eq 'powershell.exe' -and $cl -match '-EncodedCommand\\s+(\\S+)') { "
              "try { $t = [Text.Encoding]::Unicode.GetString([Convert]::FromBase64String($matches[1])); "
              f"$hit = $t.StartsWith('# {MARKER} ') -and $t.Contains(' ' + $root + [char]10) }} catch {{}} }}; "
              "if ($hit) { '{0}|{1}|{2}' -f $_.ProcessId, $_.ParentProcessId, $_.Name } }")
    r = ps(script, timeout=30)
    out = []
    for line in r.stdout.splitlines():
        parts = line.strip().split("|")
        if len(parts) == 3 and parts[0].isdigit():
            out.append({"pid": int(parts[0]), "ppid": int(parts[1]), "name": parts[2]})
    return out
