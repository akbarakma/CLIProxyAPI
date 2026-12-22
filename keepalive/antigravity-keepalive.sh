#!/usr/bin/env bash
set -uo pipefail
tick_epoch="$(date +%s)"
LOG="$ANTIGRAVITY_KEEPALIVE_LOG"
STATE_DIR="$ANTIGRAVITY_KEEPALIVE_STATE_DIR"
MODEL="${ANTIGRAVITY_KEEPALIVE_MODEL:-gemini-4-hydrogen}"
EFFORT="${ANTIGRAVITY_KEEPALIVE_EFFORT:-low}"
ATTEMPTS=3
mkdir -p "$(dirname "$LOG")" "$STATE_DIR"
if [ $((tick_epoch % 3600)) -ge 30 ]; then
  echo "SKIP outside the hourly start window: $(date -u +%FT%TZ)" >>"$LOG"
  exit 0
fi
DEADLINE=$((tick_epoch - tick_epoch % 3600 + 55))
if [ -z "${ANTIGRAVITY_KEEPALIVE_LOCKED:-}" ]; then
  export ANTIGRAVITY_KEEPALIVE_LOCKED=1
  exec flock -n "$STATE_DIR/lock" /bin/bash "$0" "$@"
fi
exec >>"$LOG" 2>&1
log(){ echo "[$(date -u +%FT%TZ)] $*"; }
finish(){
  python3 -c 'import json, sys
status, checked_at, model, attempt, detail = sys.argv[1:]
print(json.dumps({"status": status, "checked_at": checked_at, "model": model, "attempt": int(attempt), "detail": detail}, indent=2))' \
    "$1" "$(date -u +%FT%TZ)" "$MODEL-$EFFORT" "$2" "$3" >"$STATE_DIR/state.json.tmp" && mv -f "$STATE_DIR/state.json.tmp" "$STATE_DIR/state.json"
  if [ "$(wc -l <"$LOG")" -gt 2000 ]; then tail -n 2000 "$LOG" >"$LOG.tmp" && mv -f "$LOG.tmp" "$LOG"; fi
  [ "$1" != error ]; exit; }
echo "===== antigravity-keepalive $(date -u +%FT%TZ) ($(date '+%F %T %Z')) ====="

# The CLI writes refreshed tokens back to its login file, so it only ever gets a throwaway copy of T3's.
PRIVATE_HOME="${STATE_DIR:?}/home"
trap 'rm -rf "$PRIVATE_HOME"' EXIT
rm -rf "$PRIVATE_HOME"
mkdir -p -m 700 "$PRIVATE_HOME" "$PRIVATE_HOME/cwd" "$PRIVATE_HOME/.gemini/antigravity-cli"
install -m 600 "$ANTIGRAVITY_KEEPALIVE_LOGIN" "$PRIVATE_HOME/.gemini/antigravity-cli/antigravity-oauth-token" || {
  log "FATAL: no Antigravity login; sign in again in T3 Code"; finish error 0 "login missing"; }
# T3 installs each CLI release in a new folder and deletes old ones, so the path is looked up on every run.
RELEASE="$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["releaseId"])' "$ANTIGRAVITY_KEEPALIVE_TOOL_DIR/active.json")"
AGY="$ANTIGRAVITY_KEEPALIVE_TOOL_DIR/versions/$RELEASE/antigravity"
[ -x "$AGY" ] || { log "FATAL: Antigravity CLI not executable at $AGY"; finish error 0 "CLI missing"; }

agy(){ local seconds="$1"; shift
  (cd "$PRIVATE_HOME/cwd" && HOME="$PRIVATE_HOME" AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 AGY_CLI_DISABLE_AUTO_UPDATE=1 \
    timeout -k 2 "$seconds" "$AGY" "$@" </dev/null 2>"$PRIVATE_HOME/stderr"); }
# Prints when the open five-hour window ends, or 0 when none is open.
window_end(){ agy 10 usage --json | python3 -c '
import json, sys
from datetime import datetime
try:
    groups = json.load(sys.stdin)["command"]["data"]["groups"]
    end = next(b for g in groups for b in g["buckets"] if b["id"] == "gemini-5h").get("reset_time")
    print(int(datetime.fromisoformat(end).timestamp()) if end else 0)
except Exception:
    print(0)'; }
replied(){ python3 -c '
import json, sys
try:
    answer = json.load(sys.stdin)
    sys.exit(answer["status"] != "SUCCESS" or answer["response"].strip(" .\n").lower() != "pong")
except (ValueError, KeyError):
    sys.exit(1)'; }

renewed_after=0
end="$(window_end)"
now="$(date +%s)"
if [ "$end" -ge "$now" ] && [ "$end" -le $((DEADLINE - 20)) ]; then
  log "Waiting $((end - now))s for the current window to end"
  sleep $((end - now))
  renewed_after="$end"
fi
accepted=0
for attempt in $(seq 1 "$ATTEMPTS"); do
  remaining=$((DEADLINE - $(date +%s)))
  [ "$remaining" -ge 10 ] || break
  out="$(agy "$remaining" --no-server --model "$MODEL" --effort "$EFFORT" --output-format json -p 'Reply with exactly one word: pong')"; rc=$?
  if [ "$rc" -eq 0 ] && printf '%s' "$out" | replied; then
    accepted="$attempt"
    end="$(window_end)"
    if [ "$end" -gt "$(date +%s)" ] && [ "$end" -gt $((renewed_after + 60)) ]; then
      log "OK (attempt $attempt/$ATTEMPTS) reset=$(date -d "@$end" '+%F %T %Z')"
      finish ok "$attempt" "reset=$end"
    fi
    log "Request accepted (attempt $attempt/$ATTEMPTS), but no new window is reported yet"
  else
    log "FAIL (attempt $attempt/$ATTEMPTS) rc=$rc: $(printf '%s' "$out" | tail -c 400) $(tail -c 400 "$PRIVATE_HOME/stderr")"
  fi
  sleep 3
done
if [ "$accepted" -gt 0 ]; then finish unverified "$accepted" "request accepted; no new window reported"; fi
log "No request succeeded in the first minute of the hour; next request at the next hour"
finish error "$attempt" "request failed"
