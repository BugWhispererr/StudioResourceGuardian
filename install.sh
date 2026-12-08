#!/usr/bin/env bash
# Install Studio Resource Guardian for the current user (no root, no packages).
#   ./install.sh                  command wrappers in ~/.local/bin (sguard, sg-shot)
#   ./install.sh --systemd        also a systemd user service, enabled at login
#   ./install.sh --shortcut       also a Windows desktop shortcut (WSL only)
# Environment: SG_CONFIG, SG_STATE, SG_SERVICE, SG_BIN_DIR select a separate instance (see README).
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else "Python 3.11 or newer is required")'
cfg="${SG_CONFIG:-config/guardian.toml}"
if [[ ! -e "$cfg" ]]; then
  mkdir -p "$(dirname "$cfg")"
  cp config/guardian.example.toml "$cfg"
  echo "created $cfg from the example (dry-run is on)"
fi
export SG_CONFIG="$(readlink -f "$cfg")"
if grep -qi microsoft /proc/sys/kernel/osrelease 2>/dev/null; then
  echo "WSL2 detected: Windows telemetry and managed browsers available"
else
  echo "not WSL: Linux monitoring, scheduler and GPU lock only (Windows features off)"
fi
chmod +x bin/sguard bin/sg-shot
./bin/sguard install "$@"
./bin/sguard doctor || true
port=$(python3 -c 'import sys; sys.path.insert(0, "."); from sg.core import cfg; print(cfg()["guardian"]["dashboard_port"])')
echo
echo "Start: sguard start      Dashboard: http://127.0.0.1:${port}      (add ~/.local/bin to PATH if needed)"
