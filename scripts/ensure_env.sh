#!/usr/bin/env bash
# Rebuild the virtualenv and Playwright Chromium when they are missing.
set -u

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck disable=SC1091 source=libby-env.sh
source "$SCRIPT_DIR/libby-env.sh"

export PLAYWRIGHT_BROWSERS_PATH
mkdir -p "$PLAYWRIGHT_BROWSERS_PATH" "$LIBBY_LOG_DIR"

if ! "$PYTHON" -c "import playwright, playwright_stealth, requests" 2>/dev/null; then
  echo "=== $(date '+%F %T') python env missing or broken; rebuilding $LIBBY_VENV"
  rm -rf "$LIBBY_VENV"
  python3 -m venv "$LIBBY_VENV" || exit 1
  "$PYTHON" -m pip install -q -r "$REPO/requirements.txt" || exit 1
fi

if ! compgen -G "$PLAYWRIGHT_BROWSERS_PATH/chromium*" >/dev/null; then
  echo "=== $(date '+%F %T') chromium missing; installing into $PLAYWRIGHT_BROWSERS_PATH"
  "$PYTHON" -m playwright install chromium || exit 1
fi
