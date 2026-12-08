#!/usr/bin/env bash
# Real WSL2 + Windows integration tests in a fully isolated instance (own state, config, service name, Windows folder,
# dashboard port 8831 and GPU lock). Safe next to a running guardian. Usage: tests/run_integration.sh [unittest args]
set -u
T=$(mktemp -d "${TMPDIR:-/tmp}/sg-itest.XXXXXX")
export SG_STATE="$T/state" SG_CONFIG="$T/guardian.toml" SG_SERVICE="sg-integration-test" SG_BIN_DIR="$T/bin"
mkdir -p "$SG_STATE"
cd "$(dirname "$0")/.."
python3 -m unittest -v tests.test_integration "$@" 2>&1 | tee "$T/test.log"
rc=${PIPESTATUS[0]}
# remove this instance's (empty) Windows folder
python3 - <<'PY' || true
import sys; sys.path.insert(0, ".")
from sg import winbridge as wb
if wb.available():
    r = wb.win_root_wsl()
    (r / "sgjob.cs").unlink(missing_ok=True)
    for d in (r / "browsers", r):
        try: d.rmdir()
        except OSError as e: print("left in place:", d, e)
PY
echo "exit=$rc  log: $T/test.log  results: $T/results.json"
exit $rc
