#!/usr/bin/env bash
# Make sure the Python packages and a browser are in place before a pass.
# It never deletes a virtualenv: a broken one is reported and left for you to fix.
# Set LIBBY_SKIP_ENSURE_ENV=1 to skip this check (for example when your own tooling manages the environment).
set -u

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck disable=SC1091 source=libby-env.sh
source "$SCRIPT_DIR/libby-env.sh"

if [[ "${LIBBY_SKIP_ENSURE_ENV:-0}" == "1" ]]; then
  exit 0
fi

mkdir -p "$LIBBY_LOG_DIR"

if [[ ! -x "$PYTHON" ]]; then
  if [[ -e "$LIBBY_VENV" ]]; then
    echo "=== $(date '+%F %T') WARNING: $LIBBY_VENV exists but $PYTHON is not usable. Leaving it alone."
    echo "    Repair or remove it yourself, or point LIBBY_VENV / LIBBY_PYTHON at a working one."
    exit 1
  fi
  echo "=== $(date '+%F %T') no virtualenv at $LIBBY_VENV; creating it"
  python3 -m venv "$LIBBY_VENV" || exit 1
fi

if ! "$PYTHON" -c "import playwright, playwright_stealth, requests" 2>/dev/null; then
  echo "=== $(date '+%F %T') installing requirements into $LIBBY_VENV"
  "$PYTHON" -m pip install -q -r "$REPO/requirements.txt" || exit 1
fi

# 0 ready, 10 Playwright's Chromium is the chosen browser and is not downloaded yet, 11 the chosen browser is missing.
"$PYTHON" "$REPO/scripts/check_browser.py"
rc=$?
case "$rc" in
  0) ;;
  10)
    echo "=== $(date '+%F %T') Playwright's Chromium is missing; downloading it into Playwright's cache"
    "$PYTHON" -m playwright install chromium || exit 1
    ;;
  *)
    echo "=== $(date '+%F %T') WARNING: the chosen browser is not installed (see the message above)."
    exit 1
    ;;
esac
