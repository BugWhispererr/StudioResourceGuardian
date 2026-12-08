#!/usr/bin/env bash
# End-to-end check of a fresh installation as a separate systemd user service (WSL2 with systemd).
#   tests/e2e_install.sh <release.zip | source dir> [port]
# Uses its own install dir, config, state, service name (sg-e2e-<pid>), wrapper dir, Windows folder and port
# (default 8830). Checks install, service start, dashboard, metrics, app start in its own scope (cgroup memory limit),
# kill -9 recovery, a screenshot through the installed wrapper, and uninstall --purge. Leaves nothing behind.
set -u
SRC="${1:?usage: e2e_install.sh <release.zip|dir> [port]}"
PORT="${2:-8830}"
T=$(mktemp -d "${TMPDIR:-/tmp}/sg-e2e.XXXXXX")
export SG_SERVICE="sg-e2e-$$" SG_STATE="$T/state" SG_CONFIG="$T/guardian.toml" SG_BIN_DIR="$T/bin"
PASS=0; FAIL=0
ok()   { echo "PASS  $*"; PASS=$((PASS+1)); }
bad()  { echo "FAIL  $*"; FAIL=$((FAIL+1)); }
check() { local what="$1"; shift; if "$@"; then ok "$what"; else bad "$what"; fi; }
api()  { curl -fsS --max-time 10 "http://127.0.0.1:$PORT$1"; }
post() { curl -fsS --max-time 120 -H 'X-SG: 1' -H 'Content-Type: application/json' -d "$2" "http://127.0.0.1:$PORT$1"; }
wait_for() { local n=$1; shift; for _ in $(seq "$n"); do "$@" >/dev/null 2>&1 && return 0; sleep 1; done; return 1; }

command -v systemctl >/dev/null && systemctl --user is-system-running >/dev/null 2>&1 || \
  systemctl --user show-environment >/dev/null 2>&1 || { echo "needs a systemd user manager"; exit 2; }
if curl -s --max-time 2 "http://127.0.0.1:$PORT/" >/dev/null; then echo "port $PORT is in use; pick another"; exit 2; fi

# 1. fresh install from the archive into a new directory
mkdir -p "$T/install"
if [[ -f "$SRC" ]]; then (cd "$T/install" && unzip -q "$SRC") && APP=$(ls -d "$T"/install/*/ | head -1); else
  cp -r "$SRC" "$T/install/app" && APP="$T/install/app/"; fi
APP="${APP%/}"
sed -e "s/^dashboard_port = 8820/dashboard_port = $PORT/" -e "s/^wsl_interval_s = 15/wsl_interval_s = 5/" \
    -e "s/^scan_interval_s = 60/scan_interval_s = 10/" -e "s/^health_interval_s = 120/health_interval_s = 10/" \
    "$APP/config/guardian.example.toml" > "$SG_CONFIG"
mkdir -p "$T/fakeapp"
cat > "$T/fakeapp/ctl.sh" <<EOF
#!/bin/bash
# fake app control script (tests): a python http.server on port 18997
case "\$1" in
  start) nohup python3 -m http.server 18997 --bind 127.0.0.1 >/dev/null 2>&1 & echo \$! > app.pid; echo started ;;
  stop) kill "\$(cat app.pid)" 2>/dev/null; rm -f app.pid; echo stopped ;;
  restart) "\$0" stop; sleep 1; "\$0" start ;;
  status) kill -0 "\$(cat app.pid 2>/dev/null)" 2>/dev/null && echo running || echo stopped ;;
esac
EOF
cat >> "$SG_CONFIG" <<EOF

[studios.fakeapp]
name = "Example App"
path = "$T/fakeapp"
port = 18997
health = "/"
ctl = "ctl.sh"
pidfiles = ["*.pid"]
EOF
check "install.sh --systemd" bash -c "cd '$APP' && ./install.sh --systemd > '$T/install.log' 2>&1"
W="$SG_BIN_DIR/sguard-$SG_SERVICE"
check "wrapper created" test -x "$W"
check "unit file created" test -f "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/$SG_SERVICE.service"

# 2. service start + dashboard + metrics
"$W" start > "$T/start.log" 2>&1
check "service active" systemctl --user is-active --quiet "$SG_SERVICE"
check "dashboard responds" wait_for 30 api /api/health
check "dashboard HTML" bash -c "curl -fsS --max-time 10 http://127.0.0.1:$PORT/ | grep -q 'Studio Resource Guardian'"
wait_for 90 bash -c "api /api/state | python3 -c 'import json,sys; m=json.load(sys.stdin)[\"metrics\"]; sys.exit(0 if m.get(\"wsl_cpu_pct\") is not None and m.get(\"win_avail_mb\") else 1)'"
api /api/state > "$T/state.json"
python3 - "$T/state.json" <<'PY' && ok "CPU/RAM/GPU metrics present" || bad "CPU/RAM/GPU metrics present"
import json, sys
m = json.load(open(sys.argv[1]))["metrics"]
need = ["wsl_avail_mb", "wsl_cpu_pct", "win_avail_mb", "win_cpu_pct"]
print("      metrics:", {k: m.get(k) for k in need + ["gpu_util_pct", "vram_used_mb", "vram_total_mb"]})
sys.exit(0 if all(m.get(k) is not None for k in need) else 1)
PY
SVC_MAX=$(systemctl --user show -p MemoryMax --value "$SG_SERVICE")
check "guardian service capped (MemoryMax=$SVC_MAX)" test "$SVC_MAX" = "209715200"

# 3. dashboard Start: the app gets its own scope and does NOT inherit the 200 MB cap
post /api/studio '{"key":"fakeapp","action":"start"}' > "$T/studio-start.json"
check "app started from dashboard" wait_for 20 curl -fsS --max-time 2 http://127.0.0.1:18997/
APP_PID=$(cat "$T/fakeapp/app.pid" 2>/dev/null)
CG=$(cut -d: -f3 "/proc/$APP_PID/cgroup" 2>/dev/null)
echo "      app pid $APP_PID cgroup $CG"
check "app is not in the guardian's cgroup" bash -c "[[ '$CG' != *'$SG_SERVICE.service'* && '$CG' == *'.scope' ]]"
APP_MAX=$(cat "/sys/fs/cgroup$CG/memory.max" 2>/dev/null)
SVC_CG=$(systemctl --user show -p ControlGroup --value "$SG_SERVICE")
echo "      app memory.max=$APP_MAX  guardian memory.max=$(cat "/sys/fs/cgroup$SVC_CG/memory.max" 2>/dev/null)"
check "app effective memory.max is unlimited" test "$APP_MAX" = "max"

# 4. restart and crash recovery (kill -9 the daemon: systemd restarts it; the app keeps running)
OLD=$(systemctl --user show -p MainPID --value "$SG_SERVICE")
systemctl --user kill -s SIGKILL "$SG_SERVICE"
sleep 13
NEW=$(systemctl --user show -p MainPID --value "$SG_SERVICE")
check "daemon restarted after kill -9 ($OLD -> $NEW)" bash -c "[[ '$NEW' != 0 && '$NEW' != '$OLD' ]]"
check "dashboard back after crash" wait_for 30 api /api/health
check "app survived the guardian crash" kill -0 "$APP_PID"
"$W" restart > /dev/null 2>&1
check "sguard restart" wait_for 30 api /api/health
check "app survived the guardian restart" kill -0 "$APP_PID"

# 5. managed screenshot through the installed wrapper (Windows Chrome/Edge in a Job Object)
if grep -qi microsoft /proc/sys/kernel/osrelease; then
  check "sg-shot of the dashboard" "$SG_BIN_DIR/sg-shot-$SG_SERVICE" "http://127.0.0.1:$PORT/" "$T/dash.png" --size 1400,1000
  check "screenshot is a PNG" bash -c "head -c 8 '$T/dash.png' | od -An -c | grep -q 'P   N   G'"
  [[ -n "${E2E_KEEP_SHOT:-}" ]] && cp "$T/dash.png" "$E2E_KEEP_SHOT"
fi

# 6. dashboard Stop, then uninstall --purge
post /api/studio '{"key":"fakeapp","action":"stop"}' > /dev/null
check "app stopped from dashboard" wait_for 10 bash -c "! kill -0 $APP_PID 2>/dev/null"
WINF=$(cat "$SG_STATE/win_root.txt" 2>/dev/null)
(cd "$APP" && ./uninstall.sh --purge > "$T/uninstall.log" 2>&1)
check "service removed" bash -c "! systemctl --user is-active --quiet '$SG_SERVICE' && [[ ! -f '${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/$SG_SERVICE.service' ]]"
check "wrappers removed" test ! -e "$W"
check "state purged" test ! -e "$SG_STATE"
if [[ -n "$WINF" ]]; then
  WINW=$(wslpath -u "$WINF")
  check "Windows folder purged" test ! -e "$WINW"
fi
check "dashboard port released" bash -c "! curl -s --max-time 2 http://127.0.0.1:$PORT/ >/dev/null"
echo "passed=$PASS failed=$FAIL  (logs in $T)"
[[ $FAIL -eq 0 ]] && rm -rf "$T/install"
exit $(( FAIL > 0 ))
