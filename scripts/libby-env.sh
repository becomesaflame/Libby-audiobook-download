# Shared settings for the Libby downloader scripts. Source this file; do not execute it.
# A local scripts/libby-sync.env (gitignored) or LIBBY_ENV_FILE overrides the defaults.

if [[ -z "${LIBBY_REPO:-}" ]]; then
  LIBBY_REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
fi
REPO="$LIBBY_REPO"

LIBBY_ENV_FILE=${LIBBY_ENV_FILE:-$REPO/scripts/libby-sync.env}
if [[ -f "$LIBBY_ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "$LIBBY_ENV_FILE"
  set +a
fi

: "${LIBBY_HOME:=$REPO}"
: "${LIBBY_VENV:=$LIBBY_HOME/.venv}"
# PLAYWRIGHT_BROWSERS_PATH is left alone unless you set it, so Playwright uses its default cache
# (~/.cache/ms-playwright) and the browser the README install step downloaded is reused.
: "${LIBBY_LOG_DIR:=$LIBBY_HOME/logs}"
: "${LIBBY_HEARTBEAT:=$LIBBY_LOG_DIR/pass.heartbeat}"
: "${LIBBY_DISPLAY:=:99}"
: "${LIBBY_XVFB:=1}"
: "${LIBBY_STALL_SECONDS:=1200}"
: "${LIBBY_WATCH_INTERVAL:=15}"
: "${LIBBY_KILL_GRACE:=10}"
: "${LIBBY_SLEEP_OK:=21600}"
: "${LIBBY_SLEEP_FAIL:=600}"
: "${LIBBY_PUSH_INTERVAL:=120}"
: "${LIBBY_PIDFILE:=$LIBBY_HOME/libby-start.pid}"
: "${LIBBY_CONFIG:=$REPO/libby_config.json}"
: "${LIBBY_STATE:=$REPO/libby_sync_state.json}"
: "${LIBBY_PUSH_MARK:=$LIBBY_HOME/pushed_books.txt}"
PYTHON=${LIBBY_PYTHON:-$LIBBY_VENV/bin/python}

export LIBBY_REPO LIBBY_HOME LIBBY_VENV
if [[ -n "${PLAYWRIGHT_BROWSERS_PATH:-}" ]]; then export PLAYWRIGHT_BROWSERS_PATH; fi
export LIBBY_LOG_DIR LIBBY_HEARTBEAT LIBBY_DISPLAY LIBBY_XVFB
export LIBBY_STALL_SECONDS LIBBY_CONFIG LIBBY_STATE LIBBY_PUSH_MARK
export PYTHON
