#!/usr/bin/env bash
# Single entry point for the downloader loop.
#   libby-start.sh --foreground   run in the foreground (systemd; logs on stdout)
#   libby-start.sh --ensure       start the loop only if it is not already running
set -u

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck disable=SC1091 source=libby-env.sh
source "$SCRIPT_DIR/libby-env.sh"

EXIT_STALLED=5

usage() {
  cat <<EOF
Usage: $(basename "$0") --foreground | --ensure

  --foreground   Pass loop in the foreground. Logs go to stdout (systemd journal).
                 A stall watchdog watches $LIBBY_HEARTBEAT, not the size of stdout,
                 so a pipe or the journal still counts.
  --ensure       Idempotent starter for cron or an external hourly scheduler.
                 Does nothing if this loop is already running.

Settings come from the environment or $LIBBY_ENV_FILE.
See scripts/libby-sync.env.example.
EOF
}

push_configured() {
  [[ -n "${LIBBY_RSYNC_TARGET:-}" ]] && return 0
  [[ -n "${LIBBY_PUSH_HOST:-}" && -n "${LIBBY_PUSH_DEST:-}" ]] && return 0
  return 1
}

ensure_xvfb() {
  if [[ "${LIBBY_XVFB}" == "0" ]]; then
    if [[ -z "${DISPLAY:-}" ]]; then
      echo "LIBBY_XVFB=0 but DISPLAY is empty. Set DISPLAY or leave LIBBY_XVFB at 1." >&2
      return 1
    fi
    return 0
  fi
  local pidfile="$LIBBY_HOME/xvfb.pid"
  if [[ -f "$pidfile" ]] && kill -0 "$(cat "$pidfile")" 2>/dev/null; then
    return 0
  fi
  if ! command -v Xvfb >/dev/null 2>&1; then
    echo "Xvfb is not installed. Install the xvfb package, or set LIBBY_XVFB=0 and DISPLAY." >&2
    return 1
  fi
  mkdir -p "$LIBBY_LOG_DIR"
  setsid nohup Xvfb "$LIBBY_DISPLAY" -screen 0 1920x1200x24 -nolisten tcp \
    >>"$LIBBY_LOG_DIR/xvfb.log" 2>&1 &
  echo "$!" >"$pidfile"
  sleep 2
}

kill_tree() {
  local child
  while IFS= read -r child; do
    [[ -n "$child" ]] || continue
    kill_tree "$child"
  done < <(pgrep -P "$1" || true)
  kill -TERM "$1" 2>/dev/null || true
}

run_pass_watched() {
  local now pid hb elapsed=0
  local pass_py=${LIBBY_PASS_PY:-$REPO/scripts/run_pass.py}
  mkdir -p "$LIBBY_LOG_DIR"
  touch "$LIBBY_HEARTBEAT"
  setsid "$PYTHON" -u "$pass_py" &
  pid=$!
  # Poll once a second so a finished pass is collected quickly. The stall
  # decision still runs only every LIBBY_WATCH_INTERVAL, and it reads the
  # heartbeat file rather than the size of stdout.
  while kill -0 "$pid" 2>/dev/null; do
    sleep 1
    if ! kill -0 "$pid" 2>/dev/null; then
      break
    fi
    elapsed=$((elapsed + 1))
    if [[ "$elapsed" -lt "$LIBBY_WATCH_INTERVAL" ]]; then
      continue
    fi
    elapsed=0
    now=$(date +%s)
    hb=$(stat -c %Y "$LIBBY_HEARTBEAT" 2>/dev/null || echo 0)
    if [[ $((now - hb)) -ge "$LIBBY_STALL_SECONDS" ]]; then
      echo "=== $(date '+%F %T') WATCHDOG: no pass output for $((now - hb))s; killing pid $pid"
      kill_tree "$pid"
      sleep "$LIBBY_KILL_GRACE"
      kill -KILL -- "-$pid" 2>/dev/null || true
      wait "$pid" 2>/dev/null || true
      WATCH_RC=$EXIT_STALLED
      return
    fi
  done
  wait "$pid"
  WATCH_RC=$?
}

sleep_between_passes() {
  local total=$1 slept=0 chunk
  if ! push_configured || [[ "${LIBBY_PUSH_INTERVAL}" -le 0 ]]; then
    sleep "$total"
    return
  fi
  while [[ "$slept" -lt "$total" ]]; do
    chunk=$((total - slept))
    if [[ "$chunk" -gt "$LIBBY_PUSH_INTERVAL" ]]; then
      chunk=$LIBBY_PUSH_INTERVAL
    fi
    sleep "$chunk"
    slept=$((slept + chunk))
    "$REPO/scripts/push_done.sh" || true
  done
}

run_foreground() {
  local rc=0
  mkdir -p "$LIBBY_HOME" "$LIBBY_LOG_DIR"
  echo $$ >"$LIBBY_PIDFILE"
  trap 'rm -f "$LIBBY_PIDFILE"' EXIT
  export DISPLAY="$LIBBY_DISPLAY"
  export PLAYWRIGHT_BROWSERS_PATH
  cd "$REPO" || exit 1
  while true; do
    ensure_xvfb || echo "=== $(date '+%F %T') Xvfb was not started"
    "$REPO/scripts/ensure_env.sh" || echo "=== $(date '+%F %T') ensure_env failed"
    echo "=== $(date '+%F %T') sync pass start${LIBBY_LIMIT:+ (limit $LIBBY_LIMIT)}"
    run_pass_watched
    rc=$WATCH_RC
    echo "=== $(date '+%F %T') sync pass exit $rc"
    if push_configured; then
      "$REPO/scripts/push_done.sh" || echo "=== $(date '+%F %T') push hook failed"
    fi
    if [[ "$rc" -eq 0 || "$rc" -eq 1 ]]; then
      sleep_between_passes "$LIBBY_SLEEP_OK"
    else
      echo "=== $(date '+%F %T') pass failed (exit $rc); retrying after ${LIBBY_SLEEP_FAIL}s"
      sleep_between_passes "$LIBBY_SLEEP_FAIL"
    fi
  done
}

already_running() {
  local pid="" cmd
  if [[ -f "$LIBBY_PIDFILE" ]]; then
    pid=$(cat "$LIBBY_PIDFILE" 2>/dev/null || true)
  fi
  if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
    return 0
  fi
  # pgrep -f matches its own command line, so ignore that pid.
  for pid in $(pgrep -f "$REPO/scripts/libby-start.sh --foreground" || true); do
    cmd=$(tr '\0' ' ' <"/proc/$pid/cmdline" 2>/dev/null || true)
    if [[ "$cmd" == *"libby-start.sh --foreground"* && "$cmd" != *pgrep* ]]; then
      return 0
    fi
  done
  return 1
}

run_ensure() {
  local attempt
  mkdir -p "$LIBBY_HOME" "$LIBBY_LOG_DIR"
  exec 9>"$LIBBY_HOME/ensure.lock"
  flock -n 9 || exit 0
  if already_running; then
    echo "$(date '+%F %T') libby-start already running (pid $(cat "$LIBBY_PIDFILE" 2>/dev/null || echo unknown))"
    exit 0
  fi
  "$REPO/scripts/ensure_env.sh" || echo "$(date '+%F %T') ensure_env failed"
  # Close the lock fd so the background loop does not hold it.
  setsid nohup "$REPO/scripts/libby-start.sh" --foreground \
    >>"$LIBBY_LOG_DIR/libby-start.log" 2>&1 </dev/null 9>&- &
  attempt=0
  while [[ "$attempt" -lt 10 ]]; do
    attempt=$((attempt + 1))
    if [[ -f "$LIBBY_PIDFILE" ]] && kill -0 "$(cat "$LIBBY_PIDFILE")" 2>/dev/null; then
      break
    fi
    sleep 0.2
  done
  echo "$(date '+%F %T') started libby-start pid $(cat "$LIBBY_PIDFILE" 2>/dev/null || echo "$!")"
}

if [[ "${BASH_SOURCE[0]}" != "$0" ]]; then
  return 0
fi

mode=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --foreground) mode=foreground ;;
    --ensure) mode=ensure ;;
    -h|--help) usage; exit 0 ;;
    *)
      echo "Unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
  shift
done

if [[ -z "$mode" ]]; then
  usage >&2
  exit 2
fi

if [[ "$mode" == "foreground" ]]; then
  run_foreground
else
  run_ensure
fi
