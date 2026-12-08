# Studio Resource Guardian

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**A small local resource guardian for Windows + WSL2 workstations that run AI tools, media pipelines, local web apps
and browser automation.** It watches CPU, RAM and GPU on both sides, admits heavy jobs only when there is room,
serialises GPU jobs, runs headless browsers that cannot leak, and finds abandoned or duplicated processes, while
leaving your own applications alone.

- Python 3.11+ standard library only. No pip packages, no root, no network services beyond `127.0.0.1`.
- Runs as a systemd user service or a plain background process. It also works on plain Linux, where the Windows
  features are off.
- Starts in **dry-run**: it records what it *would* do until you turn enforcement on.

![Dashboard](docs/screenshots/dashboard.png)

## Features

| Area | What it does |
| --- | --- |
| Monitoring | Linux/WSL memory, swap, CPU (from `/proc`); Windows available RAM, commit, page-ins and CPU (one PowerShell sample per minute); NVIDIA utilisation and VRAM (`nvidia-smi`, optional). History charts and an audit log. |
| Scheduler | `sguard run` queues heavy jobs until memory, pressure level, mode (performance / balanced / idle) and priority allow them. Light jobs are never held. You can pause or resume the queue. Jobs heartbeat, report progress and can have a hard `--timeout`. |
| GPU lock | One machine-wide exclusive GPU lock built on `flock(2)`. The kernel releases it on exit, crash, SIGKILL or timeout. A job keeps it for as long as the job itself runs. It can also honour other flock-based lock files you already use. |
| Managed browsers | `sg-shot URL out.png` and `sguard browser cdp` run Windows Chrome (or Edge) inside a kill-on-close **Windows Job Object** with a temporary profile and a hard timeout. The whole browser tree dies when the caller exits, crashes or is killed, and when the lease ends. |
| Detectors | Abandoned managed browsers, unmanaged automation browsers, jobs whose wrapper died, duplicate singleton workers, workers whose server is gone, crash loops, memory growth, stale pid files, CDP port conflicts. |
| Protection | Heavy media/ML processes (ffmpeg, Whisper, render…) are shown as *protected active work* and are never interrupted automatically. Unknown processes and normal user browsers are only reported. |
| Registered apps | Health, memory and CPU per local app ("studio"). Optional Start/Stop/Restart from the dashboard; under systemd, each app starts in its own transient scope and does not inherit the guardian's memory cap. |
| Dashboard | `http://127.0.0.1:8820`: plain HTML/JS that polls only while the tab is visible. |

## Requirements

- Linux with Python **3.11+** (3.12 recommended). Ubuntu 22.04/24.04 on WSL2 is the main target.
- For Windows features: **WSL2** with Windows interop enabled (default), Windows PowerShell 5.1 (built in), and
  Google Chrome or Microsoft Edge installed on Windows. The guardian never changes the PowerShell execution policy.
  It runs inline commands and compiles its small Job Object helper in memory with `Add-Type`.
- Optional: systemd in WSL (`[boot] systemd=true` in `/etc/wsl.conf`) for the user service; an NVIDIA driver with
  `nvidia-smi` for GPU telemetry; `ffmpeg` only for one integration test.

## Install

```bash
git clone <your fork or this repository> studio-resource-guardian
cd studio-resource-guardian
./install.sh                 # wrappers in ~/.local/bin, config/guardian.toml from the example
./install.sh --systemd       # optional: user service, enabled at login
./install.sh --shortcut      # optional (WSL): "Studio Guardian" desktop shortcut
sguard start
sguard doctor                # checks Python, WSL, browser, GPU, systemd, paths
```

Open **http://127.0.0.1:8820** in a Windows or Linux browser. If `sguard` is not found, add `~/.local/bin` to `PATH`.

Uninstall with `./uninstall.sh`, which keeps the database and logs for review, or `./uninstall.sh --purge`, which also
deletes them and the Windows helper folder. Both remove only files the installer created.

## Usage

```bash
sguard status [--json]                         # daemon, pressure, memory, GPU, queued/running jobs, findings
sguard mode performance|balanced|idle|auto     # manual override, or back to automatic
sguard pause | resume                          # hold / admit new heavy jobs (running jobs are untouched)

# Heavy work through the scheduler (waits for memory; --gpu/--vram-mb also take the GPU lock)
sguard run --studio myapp --type render --ram-mb 1500 -- ffmpeg -i in.mov out.mp4
sguard run --studio myapp --type transcribe --vram-mb 2500 --timeout 3600 -- python transcribe.py a.wav
sguard progress 40 "encoding"                  # from inside a job ($SG_JOB_ID is set)
sguard jobs | cancel <id> [--force]

# GPU lock alone (no scheduler)
sguard gpu run --owner myapp --task "train" [--wait 600] -- python train.py
sguard gpu status

# Leak-proof browsers (WSL + Windows)
sg-shot https://example.com shot.png [--size 1440,1000] [--timeout 45]
sguard browser cdp --owner mytool --ttl 600    # -> {"port": 94xx, "url": ..., "lease": ...}
sguard browser stop <lease> | list

sguard cleanup                                 # one detector + retention pass (same rules, same dry-run setting)
sguard audit [-n 40]                           # every action and "would do", with its reason
sguard config backup | list | rollback [file]
```

A CDP lease port is reachable from **Windows** processes (Windows `node.exe`, PowerShell…), because WSL2 does not
forward Windows-side loopback ports into Linux. Attach to the lease; never start Chrome with
`--remote-debugging-port` yourself. The managed browser refuses websocket connections that carry a web-page `Origin`,
so a website you visit cannot take control of it.

## Configuration

Edit `config/guardian.toml`, then run `sguard restart`. Every key is optional. See
[`docs/CONFIGURATION.md`](docs/CONFIGURATION.md) and the commented
[`config/guardian.example.toml`](config/guardian.example.toml). To register an app:

```toml
[studios.myapp]
name = "My App"
path = "/home/me/myapp"      # processes whose cwd is inside it belong to this app
port = 8000
health = "/health"
ctl = "scripts/manage.sh"     # optional: `bash scripts/manage.sh start|stop|restart|status`
```

### Running a second, isolated instance

`SG_CONFIG`, `SG_STATE`, `SG_SERVICE` and `SG_BIN_DIR` select a separate config, state dir, systemd unit name and
wrapper location. A named instance also gets its own Windows folder (`StudioGuardian-<SG_SERVICE>`), so its profiles
and processes never mix with the main instance. Give it another `dashboard_port`.

```bash
export SG_CONFIG=~/sg-test/guardian.toml SG_STATE=~/sg-test/state SG_SERVICE=sg-test
cp config/guardian.example.toml "$SG_CONFIG"   # and set dashboard_port = 8830
./install.sh --systemd                          # wrappers: sguard-sg-test, sg-shot-sg-test
```

## Safety model

- **Dry-run by default.** With `dry_run = true` nothing is terminated or deleted. Findings and "would do" entries are
  recorded in the audit log.
- **Ownership before action.** With enforcement on, the guardian acts only on things it can prove it owns:
  - browsers in its own profile folder whose lease has ended;
  - process groups of registered jobs whose wrapper died, unless they contain protected active work;
  - expired files under allowed roots that do not match the protected patterns.
- **Never touched**: user browsers, Brave, unregistered automation browsers (unless you opt in through
  `legacy_profiles` and `kill_legacy_browsers`), system processes, and anything matching the protected patterns.
  Windows kills re-read the live process name and command line first, which guards against PID reuse.
- **No security settings changed.** No execution-policy bypass, no firewall or Defender changes, no browser
  `--no-sandbox`. Managed CDP browsers keep Chrome's websocket origin check.
- The dashboard binds to `127.0.0.1` and has **no authentication**. Any local user or process on the machine can use
  it. Do not expose it. See [SECURITY.md](SECURITY.md).

## Architecture

```mermaid
flowchart LR
  subgraph WSL2 / Linux
    CLI[sguard CLI / sg-shot] --> SCH[scheduler + GPU lock]
    D[guardian daemon] --> DB[(SQLite state + audit)]
    SCH --> DB
    D --> WEB[dashboard 127.0.0.1]
  end
  subgraph Windows
    PS[PowerShell sample] --> D
    JOB[Job Object launcher] --> CH[Chrome / Edge]
  end
  CLI --> JOB
```

Modules (`sg/`): `core` (config, state, audit), `procs` (`/proc`), `gpulock`, `scheduler`, `winbridge` (PowerShell,
paths, guarded termination), `browser`, `detectors`, `storage`, `daemon`, `web` + `dashboard.html`, `cli`.
Windows side (`win/`): `sgjob.cs` (Job Object launcher), `sample.ps1` (one read-only sample), `make-shortcut.ps1`.

## Tests

```bash
tests/run_portable.sh       # Linux only, no Windows/GPU/browser; this is what CI runs
tests/run_integration.sh    # real WSL2 + Windows: browsers, Job Objects, daemon, ffmpeg; isolated instance
```

The integration suite runs as an isolated instance (own state, service name, Windows folder, port 8831, GPU lock).
It starts and kills only its own processes. Measured results for this release are in
[RELEASE_NOTES.md](RELEASE_NOTES.md).

## Limitations

- The Windows features need WSL2 interop. Browser management needs Chrome or Edge on Windows. On a machine
  where Windows Defender Application Control or Constrained Language Mode blocks `Add-Type`, managed browsers do not
  start. Monitoring still works.
- Memory admission is advisory: a job that uses more than its `--ram-mb` estimate is not stopped. Pressure detection and
  the reserve are what protect the machine.
- The GPU lock is cooperative: it serialises programs that use it (or that use a flock-based lock you list in
  `extra_lock_files`). It cannot stop a program that ignores it.
- No authentication on the local dashboard; no remote execution; no automatic deletion outside configured roots.

## License

Released under the [MIT License](LICENSE). Copyright (c) 2026 BugWhispererr.
Third-party components are listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

See also: [SECURITY.md](SECURITY.md) · [CONTRIBUTING.md](CONTRIBUTING.md) · [CHANGELOG.md](CHANGELOG.md)
