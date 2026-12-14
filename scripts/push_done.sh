#!/usr/bin/env bash
# Copy verified book folders to another machine. No-op unless a destination is set.
# Never deletes and never overwrites an existing file.
#   LIBBY_RSYNC_TARGET=user@host:/path     rsync, skip files that already exist
#   LIBBY_PUSH_HOST and LIBBY_PUSH_DEST    ssh + tar --skip-old-files
set -u

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck disable=SC1091 source=libby-env.sh
source "$SCRIPT_DIR/libby-env.sh"

if [[ -z "${LIBBY_RSYNC_TARGET:-}" && ( -z "${LIBBY_PUSH_HOST:-}" || -z "${LIBBY_PUSH_DEST:-}" ) ]]; then
  exit 0
fi

mkdir -p "$LIBBY_HOME"
exec 9>"$LIBBY_HOME/push_done.lock"
flock -n 9 || exit 0

STATE=${LIBBY_STATE:-$REPO/libby_sync_state.json}
[[ -f "$STATE" ]] || exit 0
MARK=${LIBBY_PUSH_MARK:-$LIBBY_HOME/pushed_books.txt}
touch "$MARK"

SOURCE=${LIBBY_PUSH_SOURCE:-}
if [[ -z "$SOURCE" && -f "$LIBBY_CONFIG" ]]; then
  SOURCE=$("$PYTHON" - "$LIBBY_CONFIG" <<'PY'
import json, sys
with open(sys.argv[1], "r", encoding="utf-8") as handle:
    cfg = json.load(handle)
# Same order as the downloader: environment, then AUDIOBOOKS_ROOT, then the legacy names.
import os
print(os.environ.get("LIBBY_AUDIOBOOKS_ROOT") or os.environ.get("LIBBY_DOWNLOAD_DIRECTORY")
      or cfg.get("AUDIOBOOKS_ROOT") or cfg.get("DOWNLOAD_DIRECTORY") or "")
PY
)
fi
if [[ -z "$SOURCE" || ! -d "$SOURCE" ]]; then
  echo "$(date '+%F %T') push skipped: LIBBY_PUSH_SOURCE is not a directory"
  exit 0
fi

squote() {
  printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"
}

list_books() {
  LIBBY_PUSH_SOURCE="$SOURCE" LIBBY_STATE="$STATE" "$PYTHON" - <<'PY'
import json
import os
root = os.path.abspath(os.environ["LIBBY_PUSH_SOURCE"])
with open(os.environ["LIBBY_STATE"], "r", encoding="utf-8") as handle:
    state = json.load(handle)
prefix = root + os.sep
for record in state.get("completed", {}).values():
    path = record.get("path") or ""
    if not (record.get("verified") and path):
        continue
    path = os.path.abspath(path)
    if path.startswith(prefix) and os.path.isdir(path):
        print(os.path.relpath(path, root))
PY
}

copy_one() {
  local rel=$1
  if [[ -n "${LIBBY_RSYNC_TARGET:-}" ]]; then
    rsync -a --ignore-existing "$SOURCE/$rel/" "$LIBBY_RSYNC_TARGET/$rel/"
    return $?
  fi
  local dest_q
  dest_q=$(squote "$LIBBY_PUSH_DEST")
  (cd "$SOURCE" && tar -cf - "./$rel") | timeout 3600 ssh \
    -o BatchMode=yes -o ConnectTimeout=20 -o ServerAliveInterval=15 -o ServerAliveCountMax=4 \
    "$LIBBY_PUSH_HOST" \
    "tar -xf - --skip-old-files --no-overwrite-dir --no-same-owner -C $dest_q"
}

verified_copy() {
  local rel=$1
  local local_list remote_list q diff
  local_list=$(cd "$SOURCE" && find "./$rel" -type f -printf '%s %p\n' | sort)
  if [[ -n "${LIBBY_RSYNC_TARGET:-}" ]]; then
    diff=$(rsync -rcni --out-format='%n' "$SOURCE/$rel/" "$LIBBY_RSYNC_TARGET/$rel/") || return 1
    [[ -z "$diff" ]]
    return
  fi
  q=$(squote "./$rel")
  remote_list=$(timeout 300 ssh \
    -o BatchMode=yes -o ConnectTimeout=20 \
    "$LIBBY_PUSH_HOST" "cd $(squote "$LIBBY_PUSH_DEST") && find $q -type f -printf '%s %p\n'" | sort) || return 1
  [[ -n "$local_list" && "$local_list" = "$remote_list" ]]
}

while IFS= read -r rel; do
  [[ -n "$rel" ]] || continue
  if grep -Fxq -- "$rel" "$MARK"; then
    continue
  fi
  echo "$(date '+%F %T') push: $rel"
  if ! copy_one "$rel"; then
    echo "$(date '+%F %T') copy failed (will retry): $rel"
    continue
  fi
  if verified_copy "$rel"; then
    echo "$rel" >>"$MARK"
    echo "$(date '+%F %T') copy verified, marked pushed: $rel"
  else
    echo "$(date '+%F %T') copy differs (nothing overwritten; will recheck): $rel"
  fi
done < <(list_books)
