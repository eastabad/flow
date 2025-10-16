#!/usr/bin/env bash
set -euo pipefail

ROOT="/Users/easton/flowalgo-realtime-test"
LA_DIR="$HOME/Library/LaunchAgents"
UW_PLIST="com.easton.uw.pipeline.plist"
UW_LABEL="com.easton.uw.pipeline"
UID_NUM=$(id -u)

usage() {
  cat <<'EOF'
Usage: manage.sh <command>

Commands:
  status        Show UW service status
  start         Start UW pipeline LaunchAgent
  stop          Stop UW pipeline (and cleanup old agents)
  restart       Stop then start both
  logs          Tail UW pipeline logs
  pool-ingest   OCR ingest screenshots -> logs/pool.db (usage: pool-ingest <img1> <img2> ...)
  pool-summary  Show top tickers in last 10 days (or pass days via --days)
  pool-lookup   Lookup one ticker stats (usage: pool-lookup <TICKER>)

Notes:
- Plists are stored in: $HOME/Library/LaunchAgents
- Logs are in: $ROOT/logs
EOF
}

status() {
  echo "LaunchAgents loaded (UW):" || true
  launchctl list | grep -E "com\.easton\.(uw\.pipeline)" || true
}

start() {
  mkdir -p "$LA_DIR" "$ROOT/logs"
  # Ensure UW plist exists in LaunchAgents
  cp -f "$ROOT/launch/$UW_PLIST" "$LA_DIR/" 2>/dev/null || true
  # Bootstrap + enable + kickstart UW pipeline
  launchctl bootstrap gui/$UID_NUM "$LA_DIR/$UW_PLIST" 2>/dev/null || true
  launchctl enable gui/$UID_NUM/$UW_LABEL 2>/dev/null || true
  launchctl kickstart -k gui/$UID_NUM/$UW_LABEL 2>/dev/null || true
  status
}

stop() {
  # Stop new UW pipeline
  launchctl bootout gui/$UID_NUM "$LA_DIR/$UW_PLIST" 2>/dev/null || true
  # Cleanup legacy agents if present
  launchctl bootout gui/$UID_NUM "$LA_DIR/com.easton.cheddar.pipeline.plist" 2>/dev/null || true
  launchctl bootout gui/$UID_NUM "$LA_DIR/com.easton.cloudflared.quicktunnel.plist" 2>/dev/null || true
  status
}

restart() {
  stop
  sleep 1
  start
}

logs() {
  tail -f "$ROOT/logs/uw.pipeline.launchd.out" "$ROOT/logs/uw.pipeline.launchd.err"
}

cf_logs() {
  tail -f "$ROOT/logs/cloudflared.launchd.out" "$ROOT/logs/cloudflared.launchd.err"
}

pool_ingest() {
  python3 "$ROOT/src/ocr_ingest.py" ingest --db "$ROOT/logs/pool.db" "$@"
}

pool_summary() {
  python3 "$ROOT/src/ocr_ingest.py" summary --db "$ROOT/logs/pool.db" "$@"
}

pool_lookup() {
  if [ -z "${1:-}" ]; then echo "usage: $0 pool-lookup <TICKER>"; return 1; fi
  python3 "$ROOT/src/ocr_ingest.py" lookup --db "$ROOT/logs/pool.db" --ticker "$1"
}

test_local() {
  curl -i -X POST -H 'Content-Type: application/json' --data '{"ticker":"NVDA"}' http://127.0.0.1:9001 || true
}

test_cloud() {
  local URL="https://flow.tdindicator.top"
  echo "POST -> $URL"
  curl -i -X POST -H 'Content-Type: application/json' --data '{"ticker":"NVDA"}' "$URL" || true
}

case "${1:-}" in
  status) status ;;
  start) start ;;
  stop) stop ;;
  restart) restart ;;
  logs) logs ;;
  pool-ingest) shift; pool_ingest "$@" ;;
  pool-summary) shift; pool_summary "$@" ;;
  pool-lookup) shift; pool_lookup "$@" ;;
  *) usage; exit 1 ;;
esac
