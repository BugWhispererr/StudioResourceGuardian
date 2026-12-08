#!/usr/bin/env bash
# Remove the service, command wrappers and desktop shortcut created by install.sh.
#   ./uninstall.sh            keep state (database, logs) for review
#   ./uninstall.sh --purge    also delete this instance's state dir and its Windows helper folder
# Never touches files it did not create. The repository itself is left in place: delete it yourself.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
[[ -z "${SG_CONFIG:-}" && -e config/guardian.toml ]] && export SG_CONFIG="$(readlink -f config/guardian.toml)"
./bin/sguard stop >/dev/null 2>&1 || true
./bin/sguard uninstall "$@"
