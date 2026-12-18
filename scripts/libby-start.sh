#!/usr/bin/env bash
# Single entry point for the downloader.
#   libby-start.sh --once         run one sync pass and exit with its exit code (for a systemd timer or cron)
#   libby-start.sh --foreground   run the pass loop in the foreground (logs on stdout)
#   libby-start.sh --ensure       start the loop only if it is not already running
#   libby-start.sh --stop         stop a running pass or loop, its browser and the Xvfb it started
set -u

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck disable=SC1091 source=libby-env.sh
source "$SCRIPT_DIR/libby-env.sh"

EXIT_STALLED=5

usage() {
  cat <<EOF
Usage: $(basename "$0") --once | --foreground | --ensure | --stop

  --once         One sync pass, then exit with that pass's exit code. Made for a systemd timer
                 or cron (see deploy/). Takes the run lock in $LIBBY_HOME; if another --once run
                 or the loop is already running, it logs that and exits 0 without doing anything.
                 Logs go to stdout. The stall watchdog watches $LIBBY_HEARTBEAT, not the size of
                 stdout, so a pipe or the journal still counts. The Xvfb it started is stopped
                 again before it exits.
  --foreground   Pass loop in the foreground. Logs go to stdout.
                 A stall watchdog watches $LIBBY_HEARTBEAT, not the size of stdout,
                 so a pipe or the journal still counts. Holds the run lock while it runs.
  --ensure       Idempotent starter for an external hourly scheduler on a host without a timer
                 or cron. Starts the loop in the background; does nothing if it is already running.
  --stop         Stop a running --once pass or the loop, the pass it is running, that pass's browser
                 and the Xvfb it started, and release the book claims the pass held. Safe to run when
                 nothing is running. A plain kill of the pid does the same cleanup.

Settings come from the environment or $LIBBY_ENV_FILE.
See scripts/libby-sync.env.example.
EOF
}

push_configured() {
  [[ -n "${LIBBY_RSYNC_TARGET:-}" ]] && return 0
  [[ -n "${LIBBY_PUSH_HOST:-}" && -n "${LIBBY_PUSH_DEST:-}" ]] && return 0
  return 1
}

# The run lock keeps two passes from running at the same time (overlapping timer or cron runs,
# or a --once run next to the loop). The --once or --foreground process holds it on fd 9.
# Background children close fd 9, so they can never keep the lock after that process is gone.
RUN_LOCK="$LIBBY_HOME/libby-run.lock"

# lock_holder_is MODE: the pid file names a live libby-start.sh running in MODE (once or foreground).
lock_holder_is() {
  local pid cmd
  pid=$(cat "$LIBBY_PIDFILE" 2>/dev/null || true)
  [[ -n "$pid" ]] && pid_running "$pid" || return 1
  cmd=$(tr '\0' ' ' <"/proc/$pid/cmdline" 2>/dev/null || true)
  [[ "$cmd" == *"libby-start.sh --$1"* ]]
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
    >>"$LIBBY_LOG_DIR/xvfb.log" 2>&1 9>&- &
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

# pid_running PID: alive and not a zombie.
pid_running() {
  [[ -d "/proc/$1" ]] || return 1
  ! grep -q '^State:[[:space:]]*Z' "/proc/$1/status" 2>/dev/null
}

# descendants PID: every child, grandchild and so on, one per line.
descendants() {
  local child
  while IFS= read -r child; do
    [[ -n "$child" ]] || continue
    echo "$child"
    descendants "$child"
  done < <(pgrep -P "$1" || true)
}

# terminate_pids PID...: TERM, wait up to LIBBY_KILL_GRACE seconds, then KILL what is left.
terminate_pids() {
  local p waited=0 alive
  [[ "$#" -gt 0 ]] || return 0
  for p in "$@"; do kill -TERM "$p" 2>/dev/null || true; done
  while [[ "$waited" -lt "$LIBBY_KILL_GRACE" ]]; do
    alive=0
    for p in "$@"; do pid_running "$p" && alive=1; done
    [[ "$alive" -eq 0 ]] && return 0
    sleep 1
    waited=$((waited + 1))
  done
  for p in "$@"; do if pid_running "$p"; then kill -KILL "$p" 2>/dev/null || true; fi; done
}

# release_claims PID...: remove the per-book claim files these processes left in locks/.
release_claims() {
  local p
  for p in "$@"; do
    rm -f "$REPO"/locks/*-"$p"-*.claim 2>/dev/null || true
  done
}

stop_xvfb() {
  local pidfile="$LIBBY_HOME/xvfb.pid" pid
  [[ "${LIBBY_XVFB}" == "0" ]] && return 0
  [[ -f "$pidfile" ]] || return 0
  pid=$(cat "$pidfile" 2>/dev/null || true)
  if [[ -n "$pid" ]] && pid_running "$pid"; then
    terminate_pids "$pid"
  fi
  rm -f "$pidfile"
}

# Interruptible sleep: a trapped signal ends it at once (a plain sleep would delay the trap).
nap() {
  sleep "$1" 9>&- &
  wait "$!" 2>/dev/null || true
}

run_pass_watched() {
  local now pid hb elapsed=0
  local pass_py=${LIBBY_PASS_PY:-$REPO/scripts/run_pass.py}
  mkdir -p "$LIBBY_LOG_DIR"
  touch "$LIBBY_HEARTBEAT"
  setsid "$PYTHON" -u "$pass_py" 9>&- &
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
    nap "$total"
    return
  fi
  while [[ "$slept" -lt "$total" ]]; do
    chunk=$((total - slept))
    if [[ "$chunk" -gt "$LIBBY_PUSH_INTERVAL" ]]; then
      chunk=$LIBBY_PUSH_INTERVAL
    fi
    nap "$chunk"
    slept=$((slept + chunk))
    "$REPO/scripts/push_done.sh" || true
  done
}

# Runs when the loop exits for any reason (kill, --stop, Ctrl-C, systemd stop): the pass, its browser, the
# Xvfb this loop started and the book claims go with it.
cleanup_foreground() {
  trap - EXIT TERM INT HUP
  local pids
  pids=$(descendants $$ | tr '\n' ' ')
  # shellcheck disable=SC2086
  terminate_pids $pids
  # shellcheck disable=SC2086
  release_claims $pids
  stop_xvfb
  rm -f "$LIBBY_PIDFILE"
}

run_foreground() {
  local rc=0
  mkdir -p "$LIBBY_HOME" "$LIBBY_LOG_DIR"
  exec 9>"$RUN_LOCK"
  if ! flock -n 9; then
    if lock_holder_is once; then
      echo "=== $(date '+%F %T') a libby-start.sh --once pass is running; the loop starts after it finishes"
      flock 9
    else
      echo "=== $(date '+%F %T') another libby-start loop holds the run lock; not starting a second one"
      exit 1
    fi
  fi
  echo $$ >"$LIBBY_PIDFILE"
  trap 'exit 143' TERM INT HUP
  trap cleanup_foreground EXIT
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

# Runs when --once exits for any reason (normal end, kill, --stop, Ctrl-C, systemd stop).
cleanup_once() {
  trap - EXIT TERM INT HUP
  local pids
  pids=$(descendants $$ | tr '\n' ' ')
  # shellcheck disable=SC2086
  terminate_pids $pids
  # shellcheck disable=SC2086
  release_claims $pids
  if [[ "$ONCE_STARTED_XVFB" -eq 1 ]]; then
    stop_xvfb
  fi
  if [[ "$(cat "$LIBBY_PIDFILE" 2>/dev/null || true)" == "$$" ]]; then
    rm -f "$LIBBY_PIDFILE"
  fi
}

ONCE_STARTED_XVFB=0

run_once() {
  local rc=0 xvfb_pid=""
  mkdir -p "$LIBBY_HOME" "$LIBBY_LOG_DIR"
  exec 9>"$RUN_LOCK"
  if ! flock -n 9; then
    echo "=== $(date '+%F %T') another Libby run holds the lock; skipping this pass"
    exit 0
  fi
  echo $$ >"$LIBBY_PIDFILE"
  trap 'exit 143' TERM INT HUP
  trap cleanup_once EXIT
  export DISPLAY="$LIBBY_DISPLAY"
  export PLAYWRIGHT_BROWSERS_PATH
  cd "$REPO" || exit 1

  if [[ -f "$LIBBY_HOME/xvfb.pid" ]]; then
    xvfb_pid=$(cat "$LIBBY_HOME/xvfb.pid" 2>/dev/null || true)
  fi
  if [[ "${LIBBY_XVFB}" != "0" ]] && ! { [[ -n "$xvfb_pid" ]] && pid_running "$xvfb_pid"; }; then
    ONCE_STARTED_XVFB=1
  fi
  ensure_xvfb || echo "=== $(date '+%F %T') Xvfb was not started"
  "$REPO/scripts/ensure_env.sh" || echo "=== $(date '+%F %T') ensure_env failed"
  echo "=== $(date '+%F %T') sync pass start${LIBBY_LIMIT:+ (limit $LIBBY_LIMIT)}"
  run_pass_watched
  rc=$WATCH_RC
  echo "=== $(date '+%F %T') sync pass exit $rc"
  if push_configured; then
    "$REPO/scripts/push_done.sh" 9>&- || echo "=== $(date '+%F %T') push hook failed"
  fi
  exit "$rc"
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
    if lock_holder_is once; then
      echo "$(date '+%F %T') a libby-start.sh --once pass is running; not starting the loop"
    else
      echo "$(date '+%F %T') libby-start already running (pid $(cat "$LIBBY_PIDFILE" 2>/dev/null || echo unknown))"
    fi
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

run_stop() {
  local pid="" loops="" p cmd all="" found=0
  if [[ -f "$LIBBY_PIDFILE" ]]; then
    pid=$(cat "$LIBBY_PIDFILE" 2>/dev/null || true)
    if [[ -n "$pid" ]] && pid_running "$pid"; then loops="$pid"; fi
  fi
  for p in $(pgrep -f "$REPO/scripts/libby-start.sh --(foreground|once)" || true); do
    [[ "$p" == "$$" || "$p" == "$pid" ]] && continue
    cmd=$(tr '\0' ' ' <"/proc/$p/cmdline" 2>/dev/null || true)
    [[ " $loops " == *" $p "* ]] && continue
    if [[ "$cmd" == *"libby-start.sh --foreground"* || "$cmd" == *"libby-start.sh --once"* ]]; then loops="$loops $p"; fi
  done
  for p in $loops; do
    all="$all $p $(descendants "$p" | tr '\n' ' ')"
    found=1
  done
  if [[ "$found" -eq 1 ]]; then
    # The loop first: its own trap stops the pass, the browser and the Xvfb. Then sweep what is left.
    # shellcheck disable=SC2086
    terminate_pids $loops
    # shellcheck disable=SC2086
    terminate_pids $all
    # shellcheck disable=SC2086
    release_claims $all
    echo "$(date '+%F %T') stopped libby-start (pid$loops) and its $(( $(echo $all | wc -w) - $(echo $loops | wc -w) )) child process(es)"
  else
    echo "$(date '+%F %T') libby-start is not running"
  fi
  stop_xvfb
  rm -f "$LIBBY_PIDFILE"
}

if [[ "${BASH_SOURCE[0]}" != "$0" ]]; then
  return 0
fi

mode=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --once) mode=once ;;
    --foreground) mode=foreground ;;
    --ensure) mode=ensure ;;
    --stop) mode=stop ;;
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

case "$mode" in
  once) run_once ;;
  foreground) run_foreground ;;
  stop) run_stop ;;
  *) run_ensure ;;
esac
