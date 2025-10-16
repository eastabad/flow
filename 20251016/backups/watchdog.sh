#!/bin/bash
set -euo pipefail

WATCHER_LABEL="com.easton.cheddar.pipeline"
PROJECT_DIR="/Users/easton/flowalgo-realtime-test"
LOG_FILE="${PROJECT_DIR}/logs/cheddar.pipeline.launchd.out"
OUT_LOG="${PROJECT_DIR}/logs/watchdog.out"
STALE_SECS="${WATCHDOG_STALE_SECS:-900}"   # default 15 minutes

now_ts() { date -u +"%Y-%m-%dT%H:%M:%SZ"; }

mkdir -p "${PROJECT_DIR}/logs"

# Compute age of LOG_FILE (seconds since last modification)
mtime=0
if [ -f "${LOG_FILE}" ]; then
  if command -v stat >/dev/null 2>&1; then
    # macOS stat: %m = epoch seconds
    mtime=$(stat -f %m "${LOG_FILE}" 2>/dev/null || echo 0)
  fi
fi
now=$(date +%s)
age=$(( now - mtime ))

# Check if scraper process running
pgrep -f "/Users/easton/flowalgo-realtime-test/src/pipeline_watch_details.py" >/dev/null 2>&1 || running=0
if pgrep -f "/Users/easton/flowalgo-realtime-test/src/pipeline_watch_details.py" >/dev/null 2>&1; then
  running=1
else
  running=0
fi

restart=0
reason=""
if [ "$running" -ne 1 ]; then
  restart=1
  reason="process_not_running"
elif [ "$age" -ge "$STALE_SECS" ]; then
  restart=1
  reason="log_stale_${age}s"
fi

if [ "$restart" -eq 1 ]; then
  echo "[$(now_ts)] Watchdog: restarting ${WATCHER_LABEL} (reason=${reason})" >> "${OUT_LOG}" 2>&1 || true
  launchctl kickstart -k "gui/$(id -u)/${WATCHER_LABEL}" >> "${OUT_LOG}" 2>&1 || true
else
  echo "[$(now_ts)] Watchdog: ok (age=${age}s running=${running})" >> "${OUT_LOG}" 2>&1 || true
fi
