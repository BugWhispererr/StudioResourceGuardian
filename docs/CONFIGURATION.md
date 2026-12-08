# Configuration reference

The live file is `config/guardian.toml` (created by `install.sh` from `config/guardian.example.toml`; ignored by Git).
Every key is optional. Missing keys use the defaults in `sg/core.py` (`DEFAULTS`). The daemon reloads the file when it
changes. Restart it (`sguard restart`) after changing the dashboard port. Use `sguard config backup` before edits;
`sguard config rollback` restores the latest backup.

## Environment variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `SG_CONFIG` | `<repo>/config/guardian.toml` (else the example) | Configuration file |
| `SG_STATE` | `$XDG_STATE_HOME/studio-guardian` or `~/.local/state/studio-guardian` | Database, logs, locks, backups |
| `SG_SERVICE` | `studio-guardian` | systemd user unit name; also names the wrappers and the Windows folder of a separate instance |
| `SG_BIN_DIR` | `~/.local/bin` | Where `install` writes the `sguard` / `sg-shot` wrappers |
| `SG_NO_WINDOWS` | unset | `1` turns all Windows features off, even on WSL |

## `[guardian]`

| Key | Default | Meaning |
| --- | --- | --- |
| `dry_run` | `true` | Detect and record only. `false` acts on confirmed, owned items. |
| `kill_legacy_browsers` | `false` | Also act on abandoned browsers that match `[browser] legacy_profiles` (needs `dry_run = false`). |
| `dashboard_port` | `8820` | Loopback port of the dashboard/API. |
| `wsl_interval_s` / `windows_interval_s` / `scan_interval_s` / `health_interval_s` | 15 / 60 / 60 / 120 | Sampling periods. |
| `history_days` | 14 | Metric retention. Audit entries are kept 90 days, finished jobs 30 days. |
| `auto_mode` | `true` | Choose performance/balanced/idle automatically. |
| `redact_commands` | `false` | Dashboard hides paths and arguments of processes. |
| `protect_patterns` | ffmpeg, remotion, render, whisper, … | Regexes for heavy work that is never interrupted automatically. |

## `[pressure]`

Pressure levels are `normal`, `constrained` and `critical`. A level is entered after `enter_samples` bad samples and
left after `leave_samples` good ones. The thresholds are Windows available MB (`win_avail_*`), Linux MemAvailable MB
(`wsl_avail_*`), sustained Windows hard page-ins (counted only while Windows RAM is low) and Linux swap-in KB/s.

## `[scheduler]`

| Key | Default | Meaning |
| --- | --- | --- |
| `wsl_reserve_mb` | 1500 | A job is admitted only if `MemAvailable - reserve - recently started estimates >= --ram-mb`. |
| `win_reserve_mb` | 700 | Heavy jobs wait while Windows available RAM is below this. |
| `vram_total_mb` | 0 | 0 = use the total `nvidia-smi` reports. |
| `vram_reserve_mb` | 300 | VRAM kept free when admitting `--vram-mb` jobs. |
| `optional_types` | discovery, maintenance, archive, indexing | Deferred in performance mode and under pressure. |
| `light_types` | upload, metadata, notify | Never held (when ≤ 300 MB and no VRAM). |
| `heavy_types` | render, transcribe, gpu, analysis | Running ones switch auto mode to performance. |

`[modes.performance|balanced|idle]`: `max_heavy` concurrent heavy jobs, and `run_optional`. Under `constrained`
pressure the limit is 1. Under `critical` no heavy job starts.

## `[gpu]`

| Key | Default | Meaning |
| --- | --- | --- |
| `lock_file` | `""` → `<state>/gpu.lock` | The exclusive lock. Point several instances (or users of `sguard gpu run`) at one file to share one GPU. |
| `extra_lock_files` | `[]` | Other flock-based GPU locks to hold as well. They are taken in sorted order; locks whose directory does not exist are skipped and never created. |
| `poll_s` | 2.0 | Wait polling interval. |

## `[browser]` (WSL2 only)

| Key | Default | Meaning |
| --- | --- | --- |
| `chrome` | `""` | Windows path of the browser. Empty = Chrome (Program Files, x86, or per-user), else Edge. |
| `win_root` | `""` | Windows folder for `sgjob.cs` and temporary profiles. Empty = `<LocalAppData>\StudioGuardian` (named instances: `StudioGuardian-<SG_SERVICE>`). |
| `max_screenshots` | 2 | Concurrent screenshot slots (flock semaphore; a killed holder frees its slot at once). |
| `screenshot_timeout_s` | 45 | Hard timeout; the Job Object kills the browser tree. |
| `cdp_port_min` / `cdp_port_max` | 9400 / 9449 | Port range of CDP leases. |
| `cdp_default_ttl_s` / `cdp_max_ttl_s` | 7200 / 28800 | Lease lifetime. |
| `mem_cap_mb` | 3000 | Job-wide committed-memory cap of one browser (0 = none). A browser that reaches it fails with a clear error. |
| `legacy_abandon_age_h` | 6 | An unmanaged automation browser counts as abandoned only if it is older than this, its parent is gone, and no CDP client is connected. |
| `legacy_profiles` | `[]` | `[substring, owner]` pairs matched against `--user-data-dir` of automation browsers your own tools start. |

## `[remote]`

`glances_url` (optional): a read-only [Glances](https://nicolargo.github.io/glances/) REST endpoint shown as a tile. It
is never used to run anything. `timeout_s`: request timeout.

## `[storage]` and `[[retention]]`

`delete_roots`: directories where `action = "delete"` rules may delete. The instance's own browser-profile folder is
always allowed. Roots shallower than three path levels (such as `/` or `/home`) are ignored. Paths that match the
protected patterns are always refused: `.git`, databases, `exports`, `out`, `final`, `sources`, `datasets`, models,
`data`, footage, originals, backups, credentials, `.env`, `.ssh`, and user Documents, Desktop, Downloads, Pictures,
Videos and Music.

```toml
[[retention]]
name = "old temp renders"
path = "/home/me/myapp/tmp"   # also "{win_root}/…" and "~/…"
glob = "render-*"              # optional, default "*"
max_age_days = 3
action = "report"              # or "delete" (needs the path under delete_roots, and dry_run = false)
```

## `[studios.<key>]`

| Key | Meaning |
| --- | --- |
| `name` | Display name. |
| `path` | Processes whose working directory is inside it (or whose program lives in it) belong to this app. |
| `port`, `health` | Health probe `http://127.0.0.1:<port><health>`. |
| `ctl` | Control script run as `bash <ctl> start|stop|restart|status` in `path`. Stop/restart are refused while a registered job or protected work of that app runs, unless forced. |
| `memory_max` | Optional `MemoryMax` for the transient systemd scope that Start/Restart uses (for example `"6G"`). Without it, the app gets no inherited limit. |
| `data_env`, `port_env` | Environment variables that tell two instances of the app apart. |
| `singletons` | Regexes of roles that must run once per data dir. Duplicates are reported. |
| `pidfiles` | Globs (relative to `path`) of pid files checked for dead pids. |
| `windows = true` | A Windows-side app: listed on the dashboard only (WSL2 cannot reach Windows loopback ports in the default NAT mode, so no health probe or process attribution). |

When the guardian runs as a systemd service, the dashboard starts apps with
`systemd-run --user --scope`, so they run in their own cgroup and never inherit the guardian's `MemoryMax=200M`.
