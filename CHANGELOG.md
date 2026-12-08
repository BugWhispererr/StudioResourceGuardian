# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow [Semantic Versioning](https://semver.org/).

## [0.1.0] - 2026-12-08

First public release, under the MIT License.

### Added
- Built-in machine-wide GPU lock (`sg/gpulock.py`, `sguard gpu run|status`) on `flock(2)`. It is released by the
  kernel on exit, crash, SIGKILL or timeout, and the job inherits it for its whole lifetime. Optional
  `extra_lock_files` cooperate with other flock-based locks.
- `sguard run --timeout S`: stops the job's whole process group (SIGTERM, then SIGKILL) and releases the GPU lock.
- Browser discovery: Chrome (machine-wide, x86 or per-user install), falling back to Microsoft Edge; `[browser] chrome`
  overrides it.
- Automatic Windows folder (`<LocalAppData>\StudioGuardian`; `StudioGuardian-<SG_SERVICE>` for named instances),
  detected with UTF-8 output so non-ASCII user names work.
- Separate instances through `SG_CONFIG`, `SG_STATE`, `SG_SERVICE`, `SG_BIN_DIR`; `SG_NO_WINDOWS=1`.
- `sguard doctor`, `sguard uninstall --purge`, `install.sh` / `uninstall.sh`.
- Per-app transient systemd scopes for dashboard Start/Restart, with optional `memory_max`.
- Job Object launcher reports peak memory; screenshot/CDP errors name the memory cap when the browser hit it.
- Configurable `protect_patterns`, `heavy_types`, per-app `pidfiles`, `[storage] delete_roots`, `{win_root}` in
  retention paths, `redact_commands` for shareable dashboards.
- Defaults for every configuration key; minimal config files work.
- Portable test suite (CI), WSL2 + Windows integration suite, end-to-end install/service script, GitHub Actions.

### Changed
- PowerShell runs inline through `-EncodedCommand`. The guardian no longer passes `-ExecutionPolicy Bypass` or
  writes `.ps1` files. Only `sgjob.cs` is placed on Windows.
- Path conversion uses `wslpath` (custom automount roots work).
- The remote monitor is a generic optional Glances endpoint (`[remote]`; an old `[oracle]` section is still read).
- The installer writes wrapper scripts and never overwrites files it did not create.
- The state directory is created with mode 0700.

### Fixed
- Apps started from the dashboard ran inside the guardian's systemd unit and inherited its `MemoryMax=200M`.
- Managed CDP browsers were started with `--remote-allow-origins=*`, so any web page could drive them through the
  local websocket. The flag is removed; CDP clients without an `Origin` header (Puppeteer, Playwright, .NET) still work.
- A second instance shared the first instance's Windows profile folder and could flag its browsers as orphans.
- `sguard start` without systemd failed on a fresh state dir (missing `logs/`).
- Hard-coded Chrome path, `/mnt/c` paths, distro name, user paths and private hostnames were removed.

### Removed
- Dependency on an external, privately written `gpu-lock` command.
- Site-specific configuration, retention rules and audit history.
