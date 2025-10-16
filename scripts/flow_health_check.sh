#!/usr/bin/env bash
set -euo pipefail

# Working dir: project root expected
ROOT="$(cd "$(dirname "$0")"/.. && pwd)"
cd "$ROOT"

FLOW_FILE="logs/flow.cheddar.realtime.jsonl"
STATE_FILE="logs/.flow_health_state"
PIPELINE_PLIST="launch/com.easton.uw.pipeline.plist"

# Threshold seconds without growth before restart
THRESHOLD_SEC="${FLOW_HEALTH_THRESHOLD_SEC:-300}"

now_ts() { date +%s; }

current_count() {
  [ -f "$FLOW_FILE" ] && wc -l < "$FLOW_FILE" || echo 0
}

restart_pipeline() {
  # Clear profile to avoid sticky UI state
  rm -rf logs/chrome-profile-watch || true
  launchctl unload -w "$PIPELINE_PLIST" 2>/dev/null || true
  launchctl load -w "$PIPELINE_PLIST"
}

NOW=$(now_ts)
CUR=$(current_count)

LAST_TS=0
LAST_CNT=0
if [ -f "$STATE_FILE" ]; then
  read -r LAST_TS LAST_CNT < "$STATE_FILE" || true
fi

# If count increased, update state and exit
if [ "$CUR" -gt "${LAST_CNT:-0}" ]; then
  echo "$NOW $CUR" > "$STATE_FILE"
  echo "HEALTH OK: count $LAST_CNT->$CUR"
  exit 0
fi

# No increase; if first run, initialize state
if [ "${LAST_TS:-0}" -eq 0 ]; then
  echo "$NOW $CUR" > "$STATE_FILE"
  echo "HEALTH INIT: count=$CUR"
  exit 0
fi

ELAPSED=$(( NOW - LAST_TS ))
if [ "$ELAPSED" -ge "$THRESHOLD_SEC" ]; then
  echo "HEALTH RESTART: no growth for ${ELAPSED}s (count=$CUR); restarting pipeline" >&2
  restart_pipeline
  echo "$NOW $CUR" > "$STATE_FILE"
else
  echo "HEALTH WAIT: no growth ${ELAPSED}s (<$THRESHOLD_SEC), count=$CUR"
fi

exit 0


