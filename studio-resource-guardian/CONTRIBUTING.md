# Contributing

Thanks for helping. Small, focused pull requests are easiest to review.

## Ground rules

- **Standard library only.** No new runtime dependencies. Python 3.11 is the minimum.
- **Safety first.** New automatic actions must be ownership-checked, respect `dry_run`, and be written to the audit log
  with a reason. Unknown processes are reported, never terminated.
- **No security downgrades.** Do not add `--no-sandbox`, `--remote-allow-origins=*`, execution-policy bypasses, or
  network-facing bindings.
- **Portable.** No hard-coded user names, drive letters, distro names or paths. Discover them or make them configurable.

## Development

```bash
tests/run_portable.sh                 # must pass on any Linux (this is CI)
tests/run_integration.sh              # on WSL2 + Windows when you touch winbridge/browser/sgjob/daemon
python3 -m compileall -q sg tests
```

The integration suite runs as an isolated instance (`SG_SERVICE=sg-integration-test`, port 8831), so it is safe next
to a running guardian. It starts real browsers and short test processes.

## Pull requests

1. Describe the problem and the behaviour change.
2. Add or update tests: portable tests for logic, integration tests for Windows behaviour.
3. Update `README.md`, `docs/CONFIGURATION.md` and `CHANGELOG.md` when user-visible behaviour changes.
4. Contributions are accepted under the repository's MIT License (see `LICENSE`).

## Reporting bugs

Open an issue with your OS/WSL version, Python version, `sguard doctor` output, and the relevant lines from
`sguard audit` or the state dir's `logs/`. Remove private paths first.
