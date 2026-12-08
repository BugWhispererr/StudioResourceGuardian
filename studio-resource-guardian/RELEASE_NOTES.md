# Release notes: v0.1.0 (2026-12-08)

First public release of Studio Resource Guardian, a local resource guardian for Windows + WSL2 workstations.
It is distilled from a private tool that ran on one workstation and has been made portable, self-contained and safe
by default. See [CHANGELOG.md](CHANGELOG.md) for the full list of changes.

## Highlights

- **No private dependencies.** The external GPU-lock command is replaced by a built-in `flock(2)` lock. The kernel
  releases it on crash, kill or timeout, and the job inherits it for its whole lifetime.
- **Browser management that works on other machines.**
  - Chrome or Edge is discovered automatically, along with the Windows folder.
  - Paths go through `wslpath`, and PowerShell output is read as UTF-8.
  - No PowerShell execution-policy bypass (inline `-EncodedCommand`).
  - Managed CDP browsers keep Chrome's websocket origin check.
- **Isolated instances.** `SG_CONFIG` / `SG_STATE` / `SG_SERVICE` / `SG_BIN_DIR`. A test instance has its own
  service, wrappers, state, Windows folder and port, and never interferes with the main instance.
- **Apps started from the dashboard get their own systemd scope.** They no longer inherit the guardian's 200 MB limit.
- **Safe by default.** Dry-run on, legacy-browser cleanup off, deletion only under owned/allowed roots.

## Upgrade notes (from private builds)

- Rename `[oracle]` to `[remote]` (the old name is still read).
- `[browser] chrome` and `win_root` can be left empty; they are discovered.
- Replace calls to an external GPU-lock wrapper with `sguard gpu run …` or `sguard run --gpu …`. To keep
  coordinating with an existing flock-based lock file, list it in `[gpu] extra_lock_files`.
- Retention deletion now needs the path under `[storage] delete_roots` (the instance's browser-profile folder is
  always allowed).

## Verification performed for this release

Measured on 2026-12-08 on a Windows 11 + WSL2 (Ubuntu 24.04, Python 3.12.3) laptop with a 4 GB NVIDIA GPU, while
other heavy workloads were running on the machine. All runs used isolated instances (their own state, config, service
name, Windows folder and ports 8831/8840) next to a running main instance, which was not touched.

| Suite | Result |
| --- | --- |
| `tests/run_portable.sh` (Linux only; same as CI) | **27/27 passed** on Python 3.12.3 and on Python 3.11.18 |
| `tests/run_integration.sh` (real Windows Chrome, Job Objects, PowerShell, ffmpeg, daemon) | **16/16 passed** |
| `tests/e2e_install.sh` (fresh install from the release ZIP as a separate systemd service) | **24/24 checks passed** |

What the integration and end-to-end runs exercised:

- **Fresh installation** from the ZIP into a new directory: `install.sh --systemd`, wrappers, unit file.
- **Dashboard startup** under systemd, HTML and JSON API, `X-SG` header required for changes (403 without it).
- **CPU, RAM and GPU monitoring**: WSL MemAvailable/CPU, Windows available RAM/CPU, NVIDIA utilisation and VRAM, all
  present in the API.
- **Browser screenshots**: 20 consecutive Chrome screenshots, mean 2.44 s, max 4.2 s. No browser process or profile
  was left behind.
- **Browser timeout cleanup**: a page that never answers timed out and the whole tree was gone after 8.0 s.
- **Caller termination cleanup**: SIGKILL of the WSL caller while 13 browser processes ran; the Job Object removed
  all of them within 1.7 s.
- **CDP**: lease ports allocated without collision. A real `Browser.getVersion` call over the websocket worked; the
  same connection with a web-page `Origin` was refused. Stop and TTL expiry both ended the browser.
- **Resource-aware scheduling**: a job is held while memory is short and runs once it recovers; the queue can be
  paused; light jobs are never held.
- **GPU job serialisation**: two `--vram-mb` jobs ran strictly one after the other. The waiting job showed who held
  the GPU. The lock was released after a job crashed (SIGSEGV) and after a `--timeout` (whole process group stopped).
- **Active render protection**: when a wrapper was SIGKILLed, an orphaned plain job group was cleaned up while an
  orphaned ffmpeg encode was left running.
- **Dry-run enforcement**: orphaned job groups, orphaned managed browsers and expired profiles were only recorded
  in dry-run, and acted on only with enforcement on.
- **Opt-in cleanup of disposable processes**: a managed browser whose lease ended was killed only with enforcement on.
  An unregistered headless Chrome that looked abandoned was never touched, even with legacy cleanup enabled.
- **Service restart and recovery**:
  - `kill -9` of the daemon: systemd restarted it and the dashboard came back.
  - `sguard restart` worked.
  - A duplicate daemon exits at once.
  - A job lost while the daemon was down is detected after restart.
- **Per-app scope**: an app started from the dashboard ran in its own `sg-<app>-*.scope` with effective
  `memory.max = max`, while the guardian's own cgroup stayed at 200 MB. The app survived both the crash and the
  restart of the guardian.
- **Uninstallation**: `uninstall.sh --purge` removed the service, wrappers, state dir and Windows folder, and released
  the port.
- Guardian footprint: about 28 MB RSS, about 1.5 % of one core on average shortly after start.

## Not verified / known limitations

- Tested on one machine: Windows 11, WSL2 Ubuntu 24.04, Chrome; GitHub CI covers the portable suite only.
  **Not tested**: Microsoft Edge as the browser (only discovery code covers it), non-ASCII Windows user names, a
  custom WSL automount root, WSL mirrored networking, plain Linux without WSL beyond the portable suite, other
  distributions, and machines where WDAC/Constrained Language Mode blocks `Add-Type`.
- The desktop shortcut (`install.sh --shortcut`) was not exercised in the automated runs, so as not to touch the
  real desktop.
- The cause of the browser crash reported for the earlier beta package could not be reproduced: from WSL, the beta's
  screenshot and CDP paths worked. The defects fixed here are the plausible causes on other machines:
  - hard-coded browser path
  - `/mnt/c` assumption
  - locale-dependent `LOCALAPPDATA` lookup
  - shared Windows folder with another instance
  - execution-policy-dependent `-File` launch
  - no diagnosis when the browser hits the Job Object memory cap
- The dashboard has no authentication (loopback only). Memory admission is advisory, and the GPU lock is cooperative.
- Licensed under the MIT License (see `LICENSE`).
