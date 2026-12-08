# Third-party notices

Studio Resource Guardian contains **no bundled third-party source code, libraries, fonts, images or data**. Every file
in this repository was written for this project. The dashboard is hand-written HTML/CSS/JavaScript without external
libraries, CDNs or web fonts.

## Software used at runtime but not distributed

These components must already be on the user's machine. They are invoked as separate programs or used through
their standard interfaces. None of them is copied into, linked into, or redistributed with this project.

| Component | How it is used | Licence / terms (held by its owner) |
| --- | --- | --- |
| Python 3.11+ and its standard library | Interpreter and stdlib modules (`sqlite3`, `tomllib`, `http.server`, `fcntl`, …) | Python Software Foundation License |
| SQLite (through Python's `sqlite3`) | Local state database | Public domain |
| Linux kernel interfaces (`/proc`, `flock(2)`) | Process/memory metrics, GPU lock | n/a (system interfaces) |
| systemd (`systemctl --user`, `systemd-run`) | Optional user service and per-app scopes | LGPL-2.1-or-later (system component) |
| WSL2 interop, `wslpath` | Calling Windows programs, path conversion | Microsoft (system component) |
| Windows PowerShell 5.1 and .NET Framework (`Add-Type`) | Windows sample, Job Object helper compiled in memory | Microsoft Windows licence terms |
| Windows `taskkill.exe`, `netstat.exe` | Guarded termination, listening ports | Microsoft Windows licence terms |
| Google Chrome or Microsoft Edge | Headless screenshots and CDP sessions, started from the user's installation | Their vendors' terms |
| NVIDIA `nvidia-smi` (optional) | GPU utilisation and VRAM readings | NVIDIA driver licence |
| FFmpeg (optional, tests only) | One integration test starts a synthetic encode to verify render protection | LGPL/GPL (user-installed) |

## Continuous integration (not distributed)

`.github/workflows/ci.yml` references the GitHub Actions `actions/checkout` and `actions/setup-python` (MIT License,
GitHub, Inc.). They run on GitHub's infrastructure and are not part of the distributed package.

## Provenance note

Earlier private versions of this tool called an external GPU-lock utility. That utility was not written for
redistribution, so it is **not included**. This release has its own GPU lock (`sg/gpulock.py`), written from scratch
on the standard `fcntl.flock` interface. No code of unknown origin is included.
