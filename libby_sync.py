"""Goodreads Want to Read -> Libby hold, download, and return.

The browser steps call the existing Libby helpers. What to do for each title
is decided by decide_sync_action, which is pure and covered by unit tests.
Search, borrow, and return selectors those helpers use are marked LIVE TEST
in libby_download.py and have not been run against a signed-in session.
"""

import contextlib
import fcntl
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone

import libby_download as ld
import libby_ledger as led
from libby_download import (
    HOLD_ALREADY_BORROWED,
    HOLD_ALREADY_ON_HOLD,
    HOLD_BORROWED,
    HOLD_DEFERRED,
    HOLD_DEFERRED_HOLDS,
    HOLD_NOT_OWNED,
    HOLD_PLACED,
    PlaywrightTimeoutError,
    PLAYWRIGHT_TIMEOUT_MS,
    audiobook_hold_tiles,
    audiobook_loan_tiles,
    author_last_name,
    borrow_audiobook_hold,
    borrow_success_visible,
    build_book_download_dir,
    click_open_audiobook,
    collect_shelf_audiobook_holds,
    count_shelf_loans,
    hold_limit_from_config,
    loan_limit_from_config,
    page_is_alive,
    reserve_holds_from_config,
    reserve_loans_from_config,
    shelf_hold_counts,
    display_name_to_file_as,
    download_cover_image,
    download_playing_audiobook,
    fetch_title_metadata,
    hold_is_ready,
    hold_status_from_tile,
    matching_entries,
    navigate_to_shelf,
    normalize_text,
    place_audiobook_hold,
    return_audiobook_loan,
    scrape_borrow_success_biblio,
    _loan_entries,
    _matching_shelf_rows,
    cancel_audiobook_hold,
    edition_log,
    extract_title_id_from_tile,
)


SYNC_STATE_FILE = 'libby_sync_state.json'
CARD_LIMITS_SECTION = 'card_limits'  # last known hold limit/count per Libby card
PART_FILE_RE = re.compile(r'^Part_(\d+)\.mp3$', re.IGNORECASE)
DEFAULT_RECHECK_DAYS = 30
# After this many downloads that never verified, automatic mode stops borrowing the book
# (the loan keeps expiring and being borrowed again otherwise). --forget-book resets it.
MAX_DOWNLOAD_ATTEMPTS = 3


def _utc_now(now=None):
    """UTC timestamp. ``now`` may be a datetime or an already formatted string."""
    if now is None:
        return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    if isinstance(now, datetime):
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    return str(now)


def parse_utc_stamp(stamp):
    """Parse a ``YYYY-MM-DDTHH:MM:SSZ`` stamp. Returns None when it is unusable."""
    text = str(stamp or '').strip()
    if text.endswith('Z'):
        text = text[:-1]
    if not text:
        return None
    try:
        parsed = datetime.strptime(text, '%Y-%m-%dT%H:%M:%S')
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc)


def resolve_recheck_days(cli_value=None, environ=None, config=None):
    """Days to wait before searching again for a title the library does not carry.

    ``--recheck-days`` wins, then the ``LIBBY_RECHECK_DAYS`` environment variable, then the
    ``LIBBY_RECHECK_DAYS`` key in libby_config.json, then 30.
    """
    if cli_value is not None and str(cli_value).strip() != '':
        raw = cli_value
        source = '--recheck-days'
    else:
        env = os.environ if environ is None else environ
        raw = env.get('LIBBY_RECHECK_DAYS', '')
        source = 'LIBBY_RECHECK_DAYS'
        if not str(raw).strip():
            raw = (config or {}).get('LIBBY_RECHECK_DAYS', '')
            source = 'LIBBY_RECHECK_DAYS in libby_config.json'
        if raw is None or not str(raw).strip():
            return DEFAULT_RECHECK_DAYS
    try:
        days = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f'{source} must be a whole number of days (got {raw!r}).')
    if days < 0:
        raise ValueError(f'{source} must be zero or greater (got {days}).')
    return days


def not_owned_recheck_due(record, now=None, recheck_days=DEFAULT_RECHECK_DAYS):
    """True when a not-owned title should be searched again.

    A missing or unreadable ``last_checked`` is due, so an older state file
    does not skip the title forever. ``recheck_days`` of 0 is always due.
    """
    if not record or record.get('reason') != 'not_owned':
        return True
    last = parse_utc_stamp(record.get('last_checked') or '')
    if last is None:
        return True
    if isinstance(now, datetime):
        current = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    elif now:
        current = parse_utc_stamp(now) or datetime.now(timezone.utc)
    else:
        current = datetime.now(timezone.utc)
    return (current - last) >= timedelta(days=int(recheck_days))


def _clear_not_owned(state, key):
    skipped = state.get('skipped')
    if isinstance(skipped, dict):
        skipped.pop(key, None)


def book_sync_key(title, author=''):
    """Stable key for one Goodreads title. Author is the last name only."""
    title_key = re.sub(r'[^a-z0-9]+', ' ', normalize_text(title).lower()).strip()
    return f"{title_key}|{author_last_name(author)}"


def verify_book_parts(book_dir, min_parts=1):
    """True when Part_01.mp3 exists and part numbers are contiguous from 1."""
    if not book_dir or not os.path.isdir(book_dir):
        return False, 'download folder is missing'
    numbers = []
    for name in os.listdir(book_dir):
        match = PART_FILE_RE.match(name)
        if match:
            numbers.append(int(match.group(1)))
    numbers = sorted(set(numbers))
    if len(numbers) < min_parts:
        return False, f'found {len(numbers)} part file(s)'
    if numbers[0] != 1:
        return False, f'missing Part_01 (have {numbers})'
    expected = list(range(1, numbers[-1] + 1))
    if numbers != expected:
        missing = [n for n in expected if n not in set(numbers)]
        return False, f'missing parts {missing}'
    return True, f'{len(numbers)} parts'


def is_finished_record(record):
    """True when a completed-bucket record means the book is done, wherever its files are now.

    A record in "completed" is final: it never depends on the files still being at
    its path (a moved or deleted book must not be downloaded again). Only an
    explicit finished=False opts out.
    """
    return isinstance(record, dict) and record.get('finished', True) is not False


def _own_download(record):
    """True for a book this tool (or the user in CLI or interactive mode) downloaded."""
    return (record or {}).get('source') in (None, '', led.SOURCE_AUTOMATIC, led.SOURCE_CLI, led.SOURCE_INTERACTIVE)


def completed_download_still_present(record):
    """True when a state record points at a folder whose parts still verify."""
    if not record or not record.get('verified'):
        return False
    ok, _detail = verify_book_parts(record.get('path') or '')
    return ok


def empty_sync_state():
    return {'version': 1, 'completed': {}, 'holds': {}, 'skipped': {}, 'errors': {}, 'editions': {}, 'edition_holds': {},
            'allowed': {}, 'attempts': {}, 'borrowed': {}}


def load_sync_state(path=None):
    path = path or SYNC_STATE_FILE
    if not os.path.exists(path):
        return empty_sync_state()
    with open(path, 'r') as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f'{path} is not a JSON object')
    for key in ('completed', 'holds', 'skipped', 'errors'):
        if not isinstance(data.get(key), dict):
            data[key] = {}
    if not isinstance(data.get('editions'), dict):
        data['editions'] = {}
    if not isinstance(data.get('edition_holds'), dict):
        data['edition_holds'] = {}
    for section in ('allowed', 'attempts', 'borrowed'):
        if not isinstance(data.get(section), dict):
            data[section] = {}
    data.setdefault('version', 1)
    data[EDITIONS_LOADED] = set(data['editions'])
    data[ALLOWED_LOADED] = set(data['allowed'])
    return data


# Per-book edition choices ("editions" section of the sync state file).
#
# state['editions'][book_sync_key(title, author)] = {
#     'media_id': '534859',          # OverDrive media id of the chosen audiobook
#     'chosen_at': '2026-12-13T20:10:00Z',
#     'note': 'optional free text',
# }
# The section sits beside the completed/holds/skipped/errors buckets, so a
# choice survives a book moving between buckets. It is written by
# set_book_edition (the --set-edition command), never by the sync loop.
EDITIONS_LOADED = '_editions_loaded'  # in-memory only: keys that were on disk at load time
ALLOWED_LOADED = '_allowed_loaded'  # same, for the allowed section
ALLOWED_REMOVED = '_allowed_removed'  # in-memory only: allowed keys this process finished with
_MEMORY_ONLY = (EDITIONS_LOADED, ALLOWED_LOADED, ALLOWED_REMOVED)


@contextlib.contextmanager
def _state_lock(path):
    """Serialise read-modify-write of the state file between processes."""
    handle = open(path + '.lock', 'w')
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(handle, fcntl.LOCK_UN)
        finally:
            handle.close()


def _read_disk_state(path):
    """The state file as a dict; {} when missing or unreadable."""
    try:
        with open(path, 'r') as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_disk_editions(path):
    """The editions section currently on disk; {} when missing or unreadable."""
    editions = _read_disk_state(path).get('editions')
    return dict(editions) if isinstance(editions, dict) else {}


def _merge_completed(memory, disk):
    """Keep completed records written by another process (CLI mode).

    A disk record memory lacks is kept; a disk record with a newer
    updated_at than memory's replaces it. memory is changed in place.
    """
    for key, record in (disk or {}).items():
        if not isinstance(record, dict):
            continue
        mine = memory.get(key)
        if not isinstance(mine, dict) or str(record.get('updated_at') or '') > str(mine.get('updated_at') or ''):
            memory[key] = record


def _atomic_write_state(state, path):
    if led.is_read_only():
        return  # --dry-run: the state file is never written
    temporary = f'{path}.{os.getpid()}.tmp'
    payload = {k: v for k, v in state.items() if k not in _MEMORY_ONLY}
    with open(temporary, 'w') as handle:
        json.dump(payload, handle, indent=2)
        handle.write('\n')
    os.replace(temporary, path)


def remember_card_limits(state, state_path, learned):
    """Save the card hold limits read from Libby in the state file."""
    section = state.get(CARD_LIMITS_SECTION)
    section = dict(section) if isinstance(section, dict) else {}
    stamp = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    for key, info in learned.items():
        section[key] = {'library': info.get('library'), 'limit': info.get('limit'),
                        'residency': info.get('residency'),
                        'holds': info.get('holds'), 'read_at': stamp}
    state[CARD_LIMITS_SECTION] = section
    try:
        save_sync_state(state, state_path)
    except Exception as exc:
        print(f"  Could not save the card hold limits: {exc}")


def save_sync_state(state, path=None):
    """Write the whole state file atomically.

    The running pass holds state in memory and saves after every book, while
    set_book_edition / clear_book_edition may change the file from another
    process. So the editions section is merged, not overwritten: an entry on
    disk that memory lacks is kept (it was added elsewhere), and an entry that
    memory loaded from disk but disk no longer has is dropped (it was cleared
    elsewhere). Entries set in memory since the load are written.

    Completed records are merged too, so a book finished by CLI mode while
    a pass runs is not overwritten (see _merge_completed).
    """
    path = path or SYNC_STATE_FILE
    with _state_lock(path):
        disk_state = _read_disk_state(path)
        disk = disk_state.get('editions') if isinstance(disk_state.get('editions'), dict) else {}
        if isinstance(state.get('completed'), dict) and isinstance(disk_state.get('completed'), dict):
            _merge_completed(state['completed'], disk_state['completed'])
        memory = state.get('editions')
        memory = memory if isinstance(memory, dict) else {}
        loaded = state.get(EDITIONS_LOADED) or set()
        merged = dict(disk)
        for key, value in memory.items():
            if key in disk or key not in loaded:
                merged[key] = value
        # Mutate in place: libby_download holds a reference to this dict.
        memory.clear()
        memory.update(merged)
        state['editions'] = memory
        state[EDITIONS_LOADED] = set(merged)
        _merge_allowed(state, disk_state)
        _atomic_write_state(state, path)


def _merge_allowed(state, disk_state):
    """Merge the allowed section like editions: --forget-book may run in another process.

    An entry on disk that memory lacks is kept (added elsewhere); an entry memory
    loaded but disk no longer has is dropped; an entry this process finished with
    (it downloaded the book again) is removed from both.
    """
    disk = disk_state.get('allowed') if isinstance(disk_state.get('allowed'), dict) else {}
    memory = state.get('allowed') if isinstance(state.get('allowed'), dict) else {}
    loaded = state.get(ALLOWED_LOADED) or set()
    removed = state.get(ALLOWED_REMOVED) or set()
    merged = dict(disk)
    for key, value in memory.items():
        if key in disk or key not in loaded:
            merged[key] = value
    for key in removed:
        merged.pop(key, None)
    memory.clear()
    memory.update(merged)
    state['allowed'] = memory
    state[ALLOWED_LOADED] = set(merged)
    state[ALLOWED_REMOVED] = set()


def refresh_editions(state, path=None):
    """Re-read the editions section from disk into the in-memory state."""
    path = path or SYNC_STATE_FILE
    disk = _read_disk_editions(path)
    memory = state.setdefault('editions', {})
    memory.clear()
    memory.update(disk)
    state[EDITIONS_LOADED] = set(disk)
    return memory


def set_book_edition(title, author, media_id, note='', state_path=None, now=None):
    """Record the OverDrive media id chosen for one book. Returns its key."""
    media_id = str(media_id or '').strip()
    if not media_id.isdigit():
        raise ValueError(f'media id must be the numeric OverDrive id, got {media_id!r}')
    if not (title or '').strip():
        raise ValueError('a title is required')
    path = state_path or SYNC_STATE_FILE
    key = book_sync_key(title, author)
    entry = {'media_id': media_id, 'chosen_at': now or _utc_now()}
    if note:
        entry['note'] = note
    with _state_lock(path):
        state = load_sync_state(path)
        state['editions'][key] = entry
        _atomic_write_state(state, path)
    return key


def clear_book_edition(title, author, state_path=None):
    """Remove a book's recorded edition. Returns True when one was removed."""
    path = state_path or SYNC_STATE_FILE
    key = book_sync_key(title, author)
    with _state_lock(path):
        state = load_sync_state(path)
        removed = state['editions'].pop(key, None) is not None
        if removed:
            _atomic_write_state(state, path)
    return removed


def _download_attempts(state, key):
    return int(((state.get('attempts') or {}).get(key) or {}).get('count') or 0)


def decide_sync_action(title, author, loans, holds, state, recheck_days=DEFAULT_RECHECK_DAYS, now=None,
                       finished=None, history=None):
    """Choose the next step for one Goodreads title. Pure: no browser writes.

    'loans' and 'holds' are dicts with title, author, and (for holds) status/ready.
    A title already borrowed or already on hold is not searched again.
    A title the library does not carry is skipped until 'recheck_days' after
    'last_checked' (default 30). Returns (action, key, payload).

    A book that is already done is never borrowed, held or downloaded again.
    'finished' is what lookup_finished found (state record, ledger entry or an
    existing folder); without it only the state file's completed bucket is
    consulted. Nothing here looks at whether the files are still where they were
    put: moving a finished book must not start another download.
    'history' is Libby's Timeline entry when it shows the book was borrowed
    before; it blocks a new borrow or hold unless an earlier download of ours
    failed and the retry budget (MAX_DOWNLOAD_ATTEMPTS) is not used up.
    """
    key = book_sync_key(title, author)
    if finished is None:
        finished = _finished_in_state(state, title, author)
    loan_hits = matching_entries(loans, title, author)
    if finished:
        record = finished.get('record') or {}
        if finished.get('source') == 'state' and _own_download(record) and record.get('verified') \
                and not record.get('returned') and loan_hits:
            return 'return_only', key, record
        return 'skip_done', key, record
    # Shelf beats a previous not-owned note: if Libby already has the title,
    # borrow or leave the existing hold. Do not place a second one.
    if len(loan_hits) > 1:
        # Several editions on loan: download one, return the others.
        return 'download_multi', key, loan_hits
    if len(loan_hits) == 1:
        return 'download', key, loan_hits[0]
    hold_hits = matching_entries(holds, title, author)
    tracked = tracked_edition_ids(state, key)
    blocked = _borrow_block(state, key, history)
    if len(hold_hits) > 1 or (hold_hits and len(tracked) > 1):
        # Holds on several editions of one book (see the edition policy).
        if blocked and any(h.get('ready') or hold_is_ready(h.get('status', '')) for h in hold_hits):
            return blocked[0], key, blocked[1]
        return 'multi_hold', key, hold_hits
    if len(hold_hits) == 1:
        hold = hold_hits[0]
        if hold.get('ready') or hold_is_ready(hold.get('status', '')):
            if blocked:
                return blocked[0], key, blocked[1]
            return 'borrow', key, hold
        return 'waiting', key, hold
    if blocked:
        return blocked[0], key, blocked[1]
    skipped = (state.get('skipped') or {}).get(key) or {}
    if skipped.get('reason') == 'not_owned' and not not_owned_recheck_due(
        skipped, now=now, recheck_days=recheck_days,
    ):
        return 'skip_not_owned', key, skipped
    return 'place_hold', key, None


def _borrow_block(state, key, history):
    """('skip_attempts'|'skip_history', payload) when a new borrow or hold must not happen, else None."""
    attempts = _download_attempts(state, key)
    if attempts >= MAX_DOWNLOAD_ATTEMPTS:
        return 'skip_attempts', {'attempts': attempts}
    if history and not attempts:
        return 'skip_history', history
    return None


def _finished_in_state(state, title, author=''):
    """The completed record for a title, matched by key, then by the recorded title."""
    key = book_sync_key(title, author)
    if key in (state.get('allowed') or {}):
        return None
    completed = state.get('completed') or {}
    if is_finished_record(completed.get(key)):
        return {'source': 'state', 'record': completed[key], 'key': key}
    requested = led.match_keys(title, author)
    for other_key, record in completed.items():
        if not is_finished_record(record):
            continue
        record_author = record.get('author') or ''
        if led.author_last(record_author) not in ('', led.author_last(author)):
            continue
        if led.keys_hit(requested, {led.match_keys(record.get('title') or '', author)[0]}):
            return {'source': 'state', 'record': record, 'key': other_key}
    return None


def sync_config_problems(config):
    """Problems that would make --sync prompt or guess. Empty when it can run."""
    problems = []
    saved_once = (
        'Run python libby_download.py once interactively so libby_config.json '
        'saves this, then rerun --sync.'
    )
    for field in ('LIBRARY_CARD_NUMBER', 'LIBBY_PASSWORD', 'LIBRARY'):
        if not (config or {}).get(field):
            problems.append(f'{field} is missing. {saved_once}')
    if 'LIBRARY_SEARCH_RESULT_INDEX' not in (config or {}):
        problems.append(f'LIBRARY_SEARCH_RESULT_INDEX is missing. {saved_once}')
    if 'LIBRARY_CARD_USAGE_OPTION_INDEX' not in (config or {}):
        problems.append(f'LIBRARY_CARD_USAGE_OPTION_INDEX is missing. {saved_once}')
    from goodreads_shelf import GoodreadsFeedError, goodreads_settings_from_config
    try:
        settings = goodreads_settings_from_config(config)
    except GoodreadsFeedError as exc:
        problems.append(str(exc))
    else:
        if not settings['user_id']:
            problems.append(
                'GOODREADS_USER_ID is missing. Add the numeric id from your public '
                'profile URL. No Goodreads password is stored.'
            )
    return problems


def _collect_hold_entries(page):
    """Audiobook holds as dicts. ready is True for a ready status or a Borrow link.

    The Borrow-link check is LIVE TEST (same a[href*="/borrow"] as shelf borrows).
    """
    titles, authors = collect_shelf_audiobook_holds(page)
    tiles = audiobook_hold_tiles(page)
    entries = []
    for index, (title, author) in enumerate(zip(titles, authors)):
        status = ''
        ready = False
        try:
            tile = tiles.nth(index)
            status = hold_status_from_tile(tile)
            ready = hold_is_ready(status)
            if tile.locator('a[href*="/borrow"]').count() > 0:
                ready = True
        except Exception:
            pass
        title_id = ''
        try:
            title_id = extract_title_id_from_tile(tiles.nth(index)) or ''
        except Exception:
            pass
        entries.append({
            'title': title,
            'author': author,
            'status': status,
            'ready': ready,
            'index': index,
            'title_id': title_id,
        })
    return entries


def _download_result(ok, path, detail, parts=0, title='', author=''):
    return {
        'ok': ok,
        'path': path,
        'detail': detail,
        'parts': parts,
        'title': title,
        'author': author,
    }


@ld.mutates_account('download a loan')
def download_loan_for_sync(page, title, author, opened_from_borrow_success=False, attempts=2, media_id=None):
    """Download one loan, retrying once from the shelf when parts are missing.

    A retry reopens the player from the shelf loan tile. Part files already
    on disk are kept (same-size parts are skipped), so a retry only has to
    fill the gaps. With media_id the loan tile of that OverDrive edition is used.
    """
    result = _download_loan_once(page, title, author, opened_from_borrow_success, media_id=media_id)
    attempt = 1
    while not result.get('ok') and attempt < attempts and page_is_alive(page):
        attempt += 1
        print(f"  Download not complete ({result.get('detail')}); retrying from the shelf ({attempt}/{attempts}).")
        retry = _download_loan_once(page, title, author, False, media_id=media_id)
        if retry.get('ok') or retry.get('path') or not result.get('path'):
            result = retry
    if media_id:
        result['media_id'] = str(media_id)
    return result


def _download_loan_once(page, title, author, opened_from_borrow_success=False, media_id=None):
    """Open a borrowed audiobook, run the existing download, verify part files.

    Does not return the loan. Restores the audiobooks root on config.
    On the post-borrow success page, pass opened_from_borrow_success=True.
    Series metadata is skipped in that case, same as the interactive path.
    """
    base = ld.config['_DOWNLOAD_DIR']
    selected_title = title
    selected_author = author
    selected_tile = None
    if opened_from_borrow_success:
        scraped_title, scraped_author = scrape_borrow_success_biblio(page)
        if scraped_title:
            selected_title = scraped_title
        if scraped_author:
            selected_author = scraped_author
        title_metadata = {
            'title': selected_title,
            'author_name': selected_author,
            'author_file_as': display_name_to_file_as(selected_author),
            'series_name': '',
            'series_index': '',
            'cover_url': '',
        }
    else:
        if not navigate_to_shelf(page):
            return _download_result(False, '', 'could not open the shelf', title=title, author=author)
        loans = _loan_entries(page)
        if media_id:
            hits = _matching_shelf_rows(loans, title, author, media_id)
        else:
            hits = matching_entries(loans, title, author)
        if len(hits) != 1:
            return _download_result(
                False, '', f'{len(hits)} loan tile(s) matched', title=title, author=author,
            )
        selected_tile = audiobook_loan_tiles(page).nth(hits[0]['index'])
        selected_title = hits[0].get('title') or title
        selected_author = hits[0].get('author') or author
        title_metadata = fetch_title_metadata(
            page,
            selected_tile,
            fallback_title=selected_title,
            fallback_author=selected_author,
        )
    book_dir = build_book_download_dir(
        base, title_metadata, selected_title, selected_author,
    )
    print(f"Download directory for this book: {book_dir}")
    os.makedirs(book_dir, exist_ok=True)
    led.mark_download_started(book_dir)
    download_cover_image(title_metadata.get('cover_url'), book_dir)
    ld.config['_DOWNLOAD_DIR'] = book_dir
    parts = 0
    ld.reset_download_state()
    ld.last_download_status['player_ready'] = False
    ld.last_download_status['reached_end'] = False
    try:
        if not click_open_audiobook(page, tile=selected_tile):
            return _download_result(
                False, book_dir, 'Open Audiobook was not found',
                title=selected_title, author=selected_author,
            )
        try:
            page.wait_for_load_state('networkidle', timeout=PLAYWRIGHT_TIMEOUT_MS)
        except PlaywrightTimeoutError:
            pass
        time.sleep(3)
        parts = download_playing_audiobook(
            page, book_dir, title_metadata, selected_title, selected_author,
        )
    finally:
        ld.config['_DOWNLOAD_DIR'] = base
    ok, detail = verify_book_parts(book_dir)
    status = getattr(ld, 'last_download_status', {}) or {}
    if ok and not status.get('player_ready'):
        ok, detail = False, "player did not load (" + detail + " on disk)"
    elif ok and not status.get('reached_end'):
        # Contiguous parts are not proof of a whole book: the forward pass has
        # to reach the last chapter before the loan is returned.
        ok, detail = False, "forward pass stopped before the last chapter (" + detail + " on disk)"
    return _download_result(
        ok, book_dir, detail, parts=parts or 0,
        title=title_metadata.get('title') or selected_title,
        author=title_metadata.get('author_name') or selected_author,
    )


def _save_state_record(state, bucket, key, record, state_path):
    state.setdefault(bucket, {})[key] = record
    save_sync_state(state, state_path)


def _finish_verified_download(page, state, key, download, title, author, summary, state_path,
                              media_id='', multi=False):
    """Return the loan only after part files verify. A short download stays borrowed.

    With several editions in play (multi, or tracked edition holds), the
    downloaded edition is recorded as the book's chosen edition and the holds
    on the other editions are cancelled.
    """
    if not download.get('ok'):
        print(
            f"  Parts not verified ({download.get('detail')}). "
            "Leaving the loan checked out so a rerun can retry."
        )
        attempts = state.setdefault('attempts', {})
        count = int((attempts.get(key) or {}).get('count') or 0) + 1
        attempts[key] = {'count': count, 'last': _utc_now(), 'detail': download.get('detail') or 'verify failed'}
        _save_state_record(state, 'errors', key, {
            'title': title,
            'author': author,
            'detail': download.get('detail') or 'verify failed',
            'path': download.get('path') or '',
            'updated_at': _utc_now(),
        }, state_path)
        if count >= MAX_DOWNLOAD_ATTEMPTS:
            print(f"  [ledger] this is download failure {count} for '{title}'; automatic mode will not borrow it "
                  "again until you run --forget-book.")
        summary['failed'] += 1
        navigate_to_shelf(page)
        return
    returned = return_audiobook_loan(
        page, download.get('title') or title, download.get('author') or author,
        **({'media_id': media_id} if media_id else {}),
    )
    record = {
        'title': download.get('title') or title,
        'author': download.get('author') or author,
        'path': download.get('path') or '',
        'parts': download.get('parts') or 0,
        'verified': True,
        'returned': bool(returned),
        'updated_at': _utc_now(),
    }
    if media_id:
        record['media_id'] = str(media_id)
    state.setdefault('completed', {})[key] = record
    state.setdefault('errors', {}).pop(key, None)
    (state.get('attempts') or {}).pop(key, None)
    (state.get('skipped') or {}).pop(key, None)
    if returned:
        (state.get('borrowed') or {}).pop(key, None)
    if record.get('path'):
        led.mark_download_complete(record['path'])
    if key in (state.get('allowed') or {}):
        state['allowed'].pop(key, None)
        state.setdefault(ALLOWED_REMOVED, set()).add(key)
    save_sync_state(state, state_path)
    if CURRENT_CONTEXT is not None and (record['path'] or record['parts']):
        CURRENT_CONTEXT.record(
            record['title'], record['author'], led.SOURCE_AUTOMATIC,
            media_ids=[media_id] if media_id else [], book_path=record['path'], parts=record['parts'],
            folder_titles=[title], key=key,
        )
    tracked = key in (state.get('edition_holds') or {})
    if media_id and (multi or tracked):
        if _record_chosen_edition(state, key, title, media_id, 'first edition that could be borrowed'):
            save_sync_state(state, state_path)
    if tracked:
        _cleanup_edition_holds(page, state, key, title, author, media_id, state_path)
    summary['downloaded'] += 1
    if returned:
        summary['returned'] += 1
        print(f"  Verified {record['parts']} part(s) in {record['path']} and returned the loan.")
    else:
        summary['failed'] += 1
        print(
            "  Files verified, but the return did not complete. "
            "The next run will only retry the return."
        )


# --- Not downloading a book twice: ledger, existing folders, Libby history ---

TIMELINE_URL = 'https://libbyapp.com/timeline'


class SyncContext:
    """What one automatic pass knows about books that are already done.

    ledger_path: the ledger file (None to run without one, as unit tests do).
    ledger: its books dict as read at the start of the pass.
    folders: book folders found under the output root and the extra roots.
    history: Libby Timeline entries, or None when the Timeline could not be read.
    """

    def __init__(self, ledger_path=None, ledger=None, folders=None, history=None, history_enabled=True):
        self.ledger_path = ledger_path
        self.ledger = ledger if ledger is not None else {}
        self.folders = folders or []
        self.history = history
        self.history_enabled = history_enabled

    def record(self, title, author, source, media_ids=(), book_path='', parts=0, folder_titles=(), note='',
               key=None):
        """Write one book to the ledger (best effort: a failure is logged, never raised)."""
        if not self.ledger_path:
            return None
        try:
            key = led.record_book(self.ledger_path, title, author, source, media_ids=media_ids,
                                  book_path=book_path, parts=parts, folder_titles=folder_titles, note=note, key=key)
        except OSError as exc:
            print(f"[ledger] could not write {self.ledger_path}: {exc}")
            return None
        key = key or led.book_key(title, author)
        self.ledger[key] = {'title': title, 'author': author, 'source': source,
                            'keys': [led.match_keys(title, author)[0]], 'media_ids': [str(m) for m in media_ids or []]}
        return key


CURRENT_CONTEXT = None


def set_context(context):
    """Install the SyncContext the per-book code uses (None clears it)."""
    global CURRENT_CONTEXT
    CURRENT_CONTEXT = context


def lookup_finished(state, title, author='', context=None):
    """Is this book already done? {'source': 'state'|'ledger'|'existing-folder', 'record', 'key'} or None.

    Order: the state file's completed bucket, the ledger, then a book folder on
    disk. A book the user re-enabled with --forget-book (state['allowed']) is
    never finished, so automatic mode may fetch it again.
    """
    key = book_sync_key(title, author)
    if key in (state.get('allowed') or {}):
        return None
    found = _finished_in_state(state, title, author)
    if found:
        return found
    context = context if context is not None else CURRENT_CONTEXT
    if context is None:
        return None
    media_ids = []
    edition = (state.get('editions') or {}).get(key) or {}
    if edition.get('media_id'):
        media_ids.append(edition['media_id'])
    hit = led.find_entry(context.ledger, title, author, media_ids=media_ids)
    if hit:
        ledger_key, entry = hit
        return {'source': 'ledger', 'record': dict(entry, source=entry.get('source') or led.SOURCE_LEDGER),
                'key': ledger_key}
    failed_path = ((state.get('errors') or {}).get(key) or {}).get('path')
    folder = led.find_folder(context.folders, title, author, ignore_paths=[failed_path] if failed_path else ())
    if folder:
        return {'source': 'existing-folder', 'key': key,
                'record': {'title': folder['title'], 'author': folder['author'], 'path': folder['path'],
                           'source': led.SOURCE_FOLDER}}
    return None


def lookup_history(state, title, author='', context=None):
    """The Libby Timeline entry showing this audiobook was borrowed before, or None."""
    context = context if context is not None else CURRENT_CONTEXT
    if context is None or not context.history_enabled or not context.history:
        return None
    if book_sync_key(title, author) in (state.get('allowed') or {}):
        return None
    return led.find_history(context.history, title, author)


def fetch_libby_history(page, wait_s=180, scrolls=40, sleep=time.sleep):
    """Borrow history from libbyapp.com/timeline, or None when it cannot be read.

    Read-only. Libby fills the Timeline in from the account a moment after the
    page opens ('Recovering history for card'), so this waits for that to finish
    and scrolls until the list stops growing. The Timeline lists borrows only,
    by title and author (no media id, no returns).
    """
    try:
        page.goto(TIMELINE_URL, wait_until='domcontentloaded')
        deadline = time.time() + wait_s
        text = ''
        while time.time() < deadline:
            text = page.evaluate('document.body.innerText') or ''
            if not isinstance(text, str):
                raise RuntimeError('the Timeline page did not return text')
            if 'Timeline' in text and 'Recovering history' not in text and 'Cover image' in text:
                break
            sleep(3)
        stable, last = 0, -1
        for _ in range(scrolls):
            page.evaluate("""() => {
                const els = [...document.querySelectorAll('*')].filter(e => e.scrollHeight > e.clientHeight + 50
                    && getComputedStyle(e).overflowY != 'visible');
                els.forEach(e => e.scrollTop = e.scrollHeight);
                window.scrollTo(0, document.body.scrollHeight);
            }""")
            sleep(1.2)
            text = page.evaluate('document.body.innerText') or text
            count = len(led.parse_timeline_text(text))
            stable = stable + 1 if count == last else 0
            last = count
            if stable >= 3:
                break
        entries = led.parse_timeline_text(text)
    except Exception as exc:
        print(f"[history] could not read the Libby Timeline: {ld.mask_secrets_in_text(str(exc))}")
        return None
    finally:
        try:
            navigate_to_shelf(page)
        except Exception:
            pass
    if not entries:
        print("[history] the Libby Timeline showed no loans (or its layout changed); not using it this pass.")
        return None
    audiobooks = sum(1 for e in entries if e.get('format') == 'Audiobook')
    print(f"[history] read {len(entries)} Timeline loan(s), {audiobooks} audiobook(s).")
    return entries


def build_sync_context(page, state, state_path, config=None, ledger_path=None, fetch_history=True):
    """Load the ledger, scan existing book folders, merge both into the state, read the Timeline."""
    config = config if config is not None else (getattr(ld, 'config', None) or {})
    root = config.get('_DOWNLOAD_DIR') or ''
    ledger_path = ledger_path or led.resolve_ledger_path(root, config)
    ledger = led.load_ledger(ledger_path)
    roots = led.existing_book_roots(root, config)
    folders = led.scan_book_folders(
        roots, download_root=root, incomplete_keys=led.incomplete_download_keys(state),
    )
    context = SyncContext(ledger_path=ledger_path, ledger=ledger, folders=folders,
                          history_enabled=led.history_check_enabled(config))
    print(f"[ledger] {ledger_path}: {len(ledger)} book(s); {len(folders)} book folder(s) under "
          f"{', '.join(roots) or 'no root'}.")
    refresh_external_ledger(context, state, config, download_root=root)
    merge_ledger_and_state(context, state, state_path)
    if fetch_history and context.history_enabled and page is not None:
        context.history = fetch_libby_history(page)
    elif not context.history_enabled:
        print("[history] Timeline check is off (LIBBY_HISTORY_CHECK).")
    return context


def refresh_external_ledger(context, state, config=None, download_root='', runner=None):
    """Rescan external libraries into the ledger. Called on every sync pass.

    Complete folders under LIBBY_EXISTING_BOOK_ROOTS, plus books named by
    LIBBY_EXISTING_BOOKS_FILE or printed by LIBBY_EXTERNAL_SCAN_COMMAND, are
    recorded so a book added to that library after setup is seen on the next
    pass. Folders under the download root are not written here: those count
    only after this tool verifies them, or when a later lookup finds a folder
    that is not an unfinished download.
    """
    if not context or not context.ledger_path:
        return []
    allowed = (state or {}).get('allowed') or {}
    items = []
    download_root = os.path.abspath(download_root) if download_root else ''
    for folder in context.folders or ():
        if not folder.get('complete'):
            continue
        path = os.path.abspath(folder.get('path') or '')
        if download_root and (path == download_root or path.startswith(download_root + os.sep)):
            continue
        key = book_sync_key(folder.get('title') or '', folder.get('author') or '')
        if key in allowed or key in context.ledger:
            continue
        items.append(dict(
            title=folder.get('title') or '', author=folder.get('author') or '',
            source=led.SOURCE_FOLDER, book_path=path, key=key,
            folder_titles=[folder.get('title') or ''],
        ))
    for book in led.load_external_books(config, runner=runner):
        title, author = book.get('title') or '', book.get('author') or ''
        if not title:
            continue
        key = book_sync_key(title, author)
        if key in allowed or key in context.ledger or any(item.get('key') == key for item in items):
            continue
        items.append(dict(
            title=title, author=author, source=led.SOURCE_FOLDER,
            book_path=book.get('path') or '', key=key, folder_titles=[title],
        ))
    if not items:
        return []
    try:
        keys = led.record_books(context.ledger_path, items)
        context.ledger.update(led.load_ledger(context.ledger_path))
        print(f"[ledger] recorded {len(keys)} book(s) from the external library scan.")
        return keys
    except OSError as exc:
        print(f"[ledger] could not write {context.ledger_path}: {exc}")
        return []


def merge_ledger_and_state(context, state, state_path):
    """Both ways: ledger-only books become completed records, and completed records reach the ledger."""
    completed = state.setdefault('completed', {})
    allowed = state.get('allowed') or {}
    added = 0
    for key, entry in list(context.ledger.items()):
        if key in completed or key in allowed or not isinstance(entry, dict):
            continue
        completed[key] = {
            'title': entry.get('title') or key.split('|')[0], 'author': entry.get('author') or '',
            'path': entry.get('path') or '', 'parts': entry.get('parts') or 0, 'verified': False,
            'finished': True, 'source': entry.get('source') or led.SOURCE_LEDGER,
            'media_id': (entry.get('media_ids') or [''])[0],
            'updated_at': entry.get('updated_at') or _utc_now(),
        }
        if not completed[key]['media_id']:
            completed[key].pop('media_id')
        added += 1
    items = []
    for key, record in completed.items():
        if not is_finished_record(record) or key in context.ledger or key in allowed:
            continue
        items.append(dict(
            title=record.get('title') or key.split('|')[0], author=record.get('author') or '',
            source=record.get('source') or led.SOURCE_AUTOMATIC,
            media_ids=[record['media_id']] if record.get('media_id') else [],
            book_path=record.get('path') or '', parts=record.get('parts') or 0,
            folder_titles=[key.split('|')[0]], key=key,
        ))
    if items and context.ledger_path:
        try:
            keys = led.record_books(context.ledger_path, items)
            context.ledger.update(led.load_ledger(context.ledger_path))
            print(f"[ledger] recorded {len(keys)} finished book(s) from the state file.")
        except OSError as exc:
            print(f"[ledger] could not write {context.ledger_path}: {exc}")
    if added:
        print(f"[ledger] {added} book(s) in the ledger were missing from the state file; added as completed.")
        save_sync_state(state, state_path)


def _note_finished(title, author, finished, state, state_path, summary, context=None):
    """Say why a finished book is left alone, and remember a newly found copy."""
    source = finished.get('source')
    record = finished.get('record') or {}
    where = record.get('path') or ''
    if source == 'state':
        recorded = record.get('source')
        if recorded and recorded != led.SOURCE_AUTOMATIC:
            print(f"  [ledger] '{title}' is already done ({recorded}: {where or 'no path'}). "
                  "No borrow, hold or download.")
        elif where and not completed_download_still_present(record):
            print(f"  [ledger] '{title}' was downloaded before; its files are no longer at {where} "
                  "(moved or deleted). Not downloading it again.")
        return
    print(f"  [ledger] '{title}' is already done ({source}: {where or 'no path'}). No borrow, hold or download.")
    key = book_sync_key(title, author)
    state.setdefault('completed', {})[key] = {
        'title': record.get('title') or title, 'author': record.get('author') or author,
        'path': where, 'parts': record.get('parts') or 0, 'verified': False, 'finished': True,
        'source': record.get('source') or source, 'updated_at': _utc_now(),
    }
    save_sync_state(state, state_path)
    context = context if context is not None else CURRENT_CONTEXT
    if context is not None and source == 'existing-folder':
        context.record(title, author, led.SOURCE_FOLDER, book_path=where,
                       folder_titles=[record.get('title') or ''])


def forget_book_everywhere(title, author='', state_path=None, ledger_path=None, now=None):
    """Make automatic mode treat a book as new again. Returns what was cleared.

    Removes its completed record, ledger entry, history/attempt skips and error,
    and adds it to state['allowed'], which beats the ledger, existing folders and
    the Timeline until the book has been downloaded again.
    """
    path = state_path or SYNC_STATE_FILE
    key = book_sync_key(title, author)
    cleared = []
    with _state_lock(path):
        state = load_sync_state(path)
        for section in ('completed', 'skipped', 'errors', 'attempts', 'deferred', 'borrowed'):
            bucket = state.get(section)
            if isinstance(bucket, dict) and bucket.pop(key, None) is not None:
                cleared.append(section)
        requested = led.match_keys(title, author)
        for other_key, record in list((state.get('completed') or {}).items()):
            if isinstance(record, dict) and led.keys_hit(requested, {led.match_keys(
                    record.get('title') or '', author)[0]}) and led.author_last(
                    record.get('author') or '') in ('', led.author_last(author)):
                state['completed'].pop(other_key, None)
                if 'completed' not in cleared:
                    cleared.append('completed')
        state['allowed'][key] = {'at': _utc_now(now), 'title': title, 'author': author}
        _atomic_write_state(state, path)
    if ledger_path and led.forget_book(ledger_path, title, author):
        cleared.append('ledger')
    return key, cleared


def note_script_borrow(state, key, title, author, state_path, media_id=''):
    """Remember that this script borrowed the book, so a later skip_done can return it."""
    record = {'title': title, 'author': author, 'at': _utc_now()}
    if media_id:
        record['media_id'] = str(media_id)
    state.setdefault('borrowed', {})[key] = record
    save_sync_state(state, state_path)


def _return_script_borrow(page, state, key, title, author, state_path, summary):
    """Return a loan this script borrowed. A loan with no borrowed record is left alone."""
    print("  [ledger] it is still on loan in Libby, and this script borrowed it; returning the loan.")
    if return_audiobook_loan(page, title, author):
        (state.get('borrowed') or {}).pop(key, None)
        record = (state.get('completed') or {}).get(key)
        if isinstance(record, dict):
            record['returned'] = True
            record['updated_at'] = _utc_now()
        save_sync_state(state, state_path)
        summary['returned'] += 1
    else:
        _save_state_record(state, 'errors', key, {
            'title': title, 'author': author, 'detail': 'return failed', 'updated_at': _utc_now(),
        }, state_path)
        summary['failed'] += 1


def loan_hits_on_shelf(loans, title, author=''):
    return matching_entries(loans or [], title, author)


def _skip_claimed_book(title, author, summary, busy):
    """Log and count a book left alone because a hands-on mode is working on it."""
    ld.claim_log(
        f"skipping '{title}'" + (f" by {author}" if author else '')
        + f": {busy}. No download, return, hold, or edition change this pass."
    )
    summary['claimed'] = summary.get('claimed', 0) + 1



def _would(summary, name):
    summary[name] = summary.get(name, 0) + 1


def _dry(message):
    print(f"  [dry-run] {message}")


def _dry_run_place_hold(page, title, author, state, key, at_loan_cap, holds_full, summary, recheck_days):
    """Read-only: search Libby and say what a real pass would do for a book that is not on the shelf."""
    pin, where = ld.resolve_edition_override(title, author)
    try:
        editions, _query = ld.list_audiobook_editions(page, title, author)
    except Exception as exc:
        _dry(f"could not search Libby for '{title}' ({ld.mask_secrets_in_text(str(exc))}); a real pass would retry it.")
        _would(summary, 'would_retry')
        return
    if not editions:
        _dry(f"no audiobook edition of '{title}' matched in this library's catalog. A real pass would record it "
             f"as not carried and search again after {recheck_days} day(s) (unless the search did not settle).")
        _would(summary, 'would_not_carried')
        return
    for number, row in enumerate(editions, 1):
        flag = row.get('available')
        status = ' — available now' if flag is True else (' — wait list' if flag is False else '')
        print('    ' + ld.format_edition_line(number, row) + status)
    candidates = list(editions)
    if pin:
        pinned = [e for e in editions if str(e.get('title_id') or '') == str(pin)]
        if pinned:
            candidates = pinned
            edition_log(f"(dry-run) '{title}': pinned OverDrive {pin} ({where}); only that edition would be used.")
        else:
            edition_log(f"(dry-run) '{title}': pinned OverDrive {pin} ({where}) is not among the search results.")
    available = [e for e in candidates if e.get('available') is True]
    unknown = [e for e in candidates if e.get('available') is None]
    if available or (unknown and not any(e.get('available') is False for e in candidates)):
        pick = (available or unknown)[0]
        mid = str(pick.get('title_id') or '?')
        if at_loan_cap:
            _dry(f"would NOT borrow '{title}' now: the loan slot is reserved. It would be deferred to a later pass.")
            _would(summary, 'would_defer')
            return
        how = 'the first available edition' if len(candidates) > 1 else 'the only edition'
        edition_log(f"(dry-run) '{title}': would borrow OverDrive {mid}, {how}, then download, verify and return it.")
        _dry(f"would borrow '{title}' (OverDrive {mid}), download its parts, verify them and return the loan.")
        _would(summary, 'would_borrow')
        return
    ids = [str(e.get('title_id') or '?') for e in candidates]
    if holds_full:
        _dry(f"would NOT place a hold on '{title}': the hold slot is reserved. It would be deferred to a later pass.")
        _would(summary, 'would_defer')
        return
    if len(ids) > 1:
        edition_log(f"(dry-run) '{title}': none available; would place a hold on every edition that fits in the hold "
                    f"reserve ({', '.join('OverDrive ' + i for i in ids)}), then cancel the others once one comes in.")
    else:
        edition_log(f"(dry-run) '{title}': not available now; would place a hold on OverDrive {ids[0]}.")
    _dry(f"would place {len(ids)} hold(s) for '{title}'.")
    _would(summary, 'would_hold')


def _dry_run_book(page, title, author, key, action, payload, finished, state, summary, loans, holds,
                  at_loan_cap, holds_full, recheck_days):
    """--dry-run: say what a real pass would do for this book. Changes nothing on the account or on disk."""
    if action == 'skip_done':
        summary['skip_done'] += 1
        record = (finished or {}).get('record') or payload or {}
        source = (finished or {}).get('source') or 'state'
        _dry(f"would skip '{title}': already finished ({source}: {record.get('path') or 'no path recorded'}). "
             "Nothing borrowed, held or downloaded.")
        if loan_hits_on_shelf(loans, title, author):
            if key in (state.get('borrowed') or {}):
                _dry("it is still on loan in Libby, and this script borrowed it; the loan would be returned.")
                _would(summary, 'would_return')
            else:
                _dry("it is still on loan in Libby; the loan would be left alone.")
        if key in (state.get('edition_holds') or {}):
            if _own_download(payload):
                _dry("leftover edition holds for it would be cancelled.")
                _would(summary, 'would_cancel')
            else:
                _dry("edition holds exist for it; they would be left in place for you to cancel.")
        return
    if action == 'skip_history':
        summary['skip_history'] = summary.get('skip_history', 0) + 1
        when = (payload or {}).get('date') or 'an earlier date'
        _dry(f"would skip '{title}': Libby's Timeline shows it was borrowed on {when} and no failed download of ours "
             "is waiting to be retried.")
        return
    if action == 'skip_attempts':
        summary['skip_attempts'] = summary.get('skip_attempts', 0) + 1
        count = (payload or {}).get('attempts') or MAX_DOWNLOAD_ATTEMPTS
        _dry(f"would skip '{title}': {count} earlier download(s) never verified (limit {MAX_DOWNLOAD_ATTEMPTS}).")
        return
    if action == 'skip_not_owned':
        summary['not_owned'] += 1
        _dry(f"would skip '{title}': the library did not carry it at the last check "
             f"({(payload or {}).get('last_checked') or 'unknown'}); searched again after {recheck_days} day(s).")
        return
    if action == 'waiting':
        summary['waiting'] += 1
        _dry(f"would leave the existing hold on '{title}' alone ({(payload or {}).get('status') or 'waiting'}).")
        return
    if action == 'return_only':
        _dry(f"would return the loan on '{title}' (its files are already verified).")
        _would(summary, 'would_return')
        return
    if action == 'download':
        _dry(f"'{title}' is on loan: would download its parts, verify them and return the loan.")
        _would(summary, 'would_download')
        return
    if action == 'download_multi':
        hits = list(payload or [])
        ids = [str(h.get('title_id') or '') for h in hits]
        if not all(ids) or len(set(ids)) != len(ids):
            _dry(f"'{title}' has several loans whose editions cannot be told apart; a real pass would record an error.")
            return
        pin = str(((state.get('editions') or {}).get(key) or {}).get('media_id') or '')
        mid = pin if pin in ids else ids[0]
        why = 'the pinned edition' if pin and mid == pin else 'the first one on the shelf'
        edition_log(f"(dry-run) '{title}': {len(hits)} editions on loan ({', '.join(ids)}); would download OverDrive {mid}, "
                    f"{why}, then return the other loans.")
        _would(summary, 'would_download')
        return
    if action == 'borrow':
        if at_loan_cap:
            _dry(f"hold on '{title}' is ready, but the loan slot is reserved; it would be left for a later pass.")
            _would(summary, 'would_defer')
        else:
            _dry(f"hold on '{title}' is ready: would borrow it, download, verify and return it.")
            _would(summary, 'would_borrow')
        return
    if action == 'multi_hold':
        hits = list(payload or [])
        ready = [h for h in hits if h.get('ready') or hold_is_ready(h.get('status', ''))]
        if ready:
            mid = str(ready[0].get('title_id') or '?')
            if at_loan_cap:
                edition_log(f"(dry-run) '{title}': hold on OverDrive {mid} is ready but the loan slot is reserved; "
                            "it would be left for a later pass.")
                _would(summary, 'would_defer')
            else:
                edition_log(f"(dry-run) '{title}': would borrow OverDrive {mid}, the first edition whose hold came in, "
                            "then cancel the holds on the other editions.")
                _would(summary, 'would_borrow')
            return
        shelf_ids = [str(h.get('title_id') or '') for h in hits if h.get('title_id')]
        missing = [m for m in tracked_edition_ids(state, key) if m not in shelf_ids]
        if missing:
            edition_log(f"(dry-run) '{title}': edition hold(s) {', '.join(missing)} are not on the shelf; would place them again.")
            _would(summary, 'would_hold')
        else:
            summary['waiting'] += 1
            _dry(f"would leave the {len(hits)} edition hold(s) on '{title}' alone (none is ready).")
        return
    if action == 'place_hold':
        _dry_run_place_hold(page, title, author, state, key, at_loan_cap, holds_full, summary, recheck_days)
        return
    _dry(f"nothing to report for action {action}.")


def _sync_one_book(page, title, author, state, state_path, summary,
                   recheck_days=DEFAULT_RECHECK_DAYS, now=None):
    """Handle one Goodreads title. Takes the book's claim first.

    A book that CLI mode or interactive mode is downloading is skipped
    entirely, and while this pass works on a book those modes refuse it.
    """
    try:
        claim = ld.acquire_book_claim('sync', title, author)
    except ld.BookClaimBusy as busy:
        _skip_claimed_book(title, author, summary, busy)
        return
    try:
        _sync_one_book_claimed(page, title, author, state, state_path, summary,
                               recheck_days=recheck_days, now=now, claim=claim)
    finally:
        claim.release()


def _sync_one_book_claimed(page, title, author, state, state_path, summary,
                           recheck_days=DEFAULT_RECHECK_DAYS, now=None, claim=None):
    if not navigate_to_shelf(page):
        raise RuntimeError('could not open the Libby shelf')
    key = book_sync_key(title, author)
    loans = _loan_entries(page)
    holds = _collect_hold_entries(page)
    if claim is not None:
        # The shelf may call the book by another title than Goodreads does. Compare the
        # shelf tiles' titles and OverDrive ids with what the other modes claimed, then
        # publish them on this claim so the other modes see them too.
        shelf_rows = matching_entries(loans, title, author) + matching_entries(holds, title, author)
        names = [{'title': r.get('title') or '', 'author': r.get('author') or ''} for r in shelf_rows]
        ids = [str(r.get('title_id')) for r in shelf_rows if r.get('title_id')]
        try:
            claim.check_others(title, author, ids, names)
        except ld.BookClaimBusy as busy:
            _skip_claimed_book(title, author, summary, busy)
            return
        claim.update(names, ids)
    # Already done (state file, ledger, or a book folder on disk)? Then nothing below may
    # borrow, hold or download it, whether or not its files are still where they were put.
    finished = lookup_finished(state, title, author)
    history_hit = None if finished else lookup_history(state, title, author)
    action, key, payload = decide_sync_action(
        title, author, loans, holds, state, recheck_days=recheck_days, now=now,
        finished=finished, history=history_hit,
    )
    print(f"\n[{action}] {title}" + (f" — {author}" if author else ""))
    if action not in ('borrow', 'place_hold', 'multi_hold') and isinstance(state.get('deferred'), dict):
        state['deferred'].pop(key, None)
    loan_limit = loan_limit_from_config(getattr(ld, 'config', None))
    loan_count = count_shelf_loans(page) if action in ('borrow', 'place_hold', 'multi_hold') else None
    loan_reserve = reserve_loans_from_config(getattr(ld, 'config', None))
    at_loan_cap = loan_count is not None and loan_count >= loan_limit - loan_reserve
    if loan_count is not None:
        print(f"  Loans on shelf: {loan_count} of {loan_limit} ({loan_reserve} kept free).")
    hold_guard = None
    holds_full = False
    if action in ('place_hold', 'multi_hold'):
        hold_reserve = reserve_holds_from_config(getattr(ld, 'config', None))
        hold_counts = shelf_hold_counts(page)
        hold_limit = (hold_counts[1] if hold_counts and hold_counts[1] else None) \
            or hold_limit_from_config(getattr(ld, 'config', None))
        if hold_counts is not None:
            print(f"  Holds on shelf: {hold_counts[0]} of {hold_limit} ({hold_reserve} kept free).")

        # Read once, here on the shelf. The guard is called later from the search
        # page, where the shelf is not rendered and a fresh read counts 0 holds.
        hold_guard = ld.HoldBudget(
            hold_counts[0] if hold_counts is not None else None, hold_limit, hold_reserve,
        )
        learned = ld.ensure_card_hold_limits(page, hold_counts[0] if hold_counts is not None else None)
        if learned and not led.is_read_only():
            remember_card_limits(state, state_path, learned)

        holds_full = hold_counts is not None and hold_counts[0] >= hold_limit - hold_reserve

    if led.is_read_only():
        _dry_run_book(page, title, author, key, action, payload, finished, state, summary, loans, holds,
                      at_loan_cap, holds_full, recheck_days)
        return
    if action == 'skip_done':
        summary['skip_done'] += 1
        _note_finished(title, author, finished or {'source': 'state', 'record': payload or {}}, state, state_path,
                       summary)
        if loan_hits_on_shelf(loans, title, author):
            if key in (state.get('borrowed') or {}):
                _return_script_borrow(page, state, key, title, author, state_path, summary)
            else:
                print("  [ledger] it is still on loan in Libby; leaving the loan alone (return it there to free the slot).")
        if key in (state.get('edition_holds') or {}):
            if _own_download(payload):
                chosen = ((state.get('editions') or {}).get(key) or {}).get('media_id') \
                    or (payload or {}).get('media_id') or ''
                _cleanup_edition_holds(page, state, key, title, author, chosen, state_path)
            else:
                print("  [ledger] edition holds exist for this book; leaving them in place for you to cancel.")
        return
    if action == 'skip_history':
        entry = payload or {}
        when = entry.get('date') or 'an earlier date'
        print(
            f"  [history] skipping '{title}': Libby's Timeline shows it was borrowed on {when}, and there is no "
            "failed download of ours to retry. Nothing borrowed, held or downloaded. To allow it again run: "
            f'python libby_download.py --forget-book "{title}"' + (f' --author "{author}"' if author else '')
        )
        _save_state_record(state, 'skipped', key, {
            'title': title, 'author': author, 'reason': 'previously_borrowed',
            'detail': f"Libby Timeline: {entry.get('event') or 'Borrowed'} {when}",
            'last_checked': _utc_now(), 'updated_at': _utc_now(),
        }, state_path)
        summary['skip_history'] = summary.get('skip_history', 0) + 1
        return
    if action == 'skip_attempts':
        count = (payload or {}).get('attempts') or MAX_DOWNLOAD_ATTEMPTS
        print(
            f"  [ledger] not borrowing '{title}' again: {count} download(s) of it never verified "
            f"(limit {MAX_DOWNLOAD_ATTEMPTS}). Look at the files and the log, then run: "
            f'python libby_download.py --forget-book "{title}"' + (f' --author "{author}"' if author else '')
        )
        _save_state_record(state, 'skipped', key, {
            'title': title, 'author': author, 'reason': 'too_many_failed_downloads',
            'detail': f'{count} downloads did not verify', 'last_checked': _utc_now(), 'updated_at': _utc_now(),
        }, state_path)
        summary['skip_attempts'] = summary.get('skip_attempts', 0) + 1
        return
    if action == 'skip_not_owned':
        last = (payload or {}).get('last_checked') or 'unknown'
        print(
            f"  Library did not carry this title at last check ({last}). "
            f"It will be searched again after {recheck_days} day(s)."
        )
        summary['not_owned'] += 1
        return
    if action == 'waiting':
        _save_state_record(state, 'holds', key, {
            'title': title,
            'author': author,
            'status': (payload or {}).get('status') or 'waiting',
            'updated_at': _utc_now(),
        }, state_path)
        summary['waiting'] += 1
        return
    if action == 'download_multi':
        hits = list(payload or [])
        ids = [str(h.get('title_id') or '') for h in hits]
        if not all(ids) or len(set(ids)) != len(ids):
            _save_state_record(state, 'errors', key, {
                'title': title,
                'author': author,
                'detail': 'more than one loan matched and their editions could not be told apart',
                'updated_at': _utc_now(),
            }, state_path)
            summary['failed'] += 1
            return
        pin = str(((state.get('editions') or {}).get(key) or {}).get('media_id') or '')
        chosen = next((h for h in hits if str(h.get('title_id')) == pin), hits[0])
        mid = str(chosen.get('title_id'))
        why = 'the pinned edition' if pin and mid == pin else 'the first one on the shelf'
        edition_log(f"'{title}': {len(hits)} editions on loan ({', '.join(ids)}); downloading OverDrive {mid}, {why}.")
        _clear_not_owned(state, key)
        download = download_loan_for_sync(page, title, author, media_id=mid)
        _finish_verified_download(page, state, key, download, title, author, summary, state_path,
                                  media_id=mid, multi=True)
        if download.get('ok'):
            for other in hits:
                other_id = str(other.get('title_id'))
                if other_id == mid:
                    continue
                if return_audiobook_loan(page, other.get('title') or title, other.get('author') or author,
                                         media_id=other_id):
                    edition_log(f"returned extra loan: '{title}' OverDrive {other_id}.")
                else:
                    edition_log(f"could not return the extra loan '{title}' OverDrive {other_id}; return it in Libby.")
        return
    replacing = False
    if action == 'multi_hold':
        hits = list(payload or [])
        shelf_ids = [str(h.get('title_id') or '') for h in hits if h.get('title_id')]
        if shelf_ids:
            _track_edition_holds(state, key, title, author, {'held': shelf_ids})
        ready = [h for h in hits if h.get('ready') or hold_is_ready(h.get('status', ''))]
        if ready:
            pick = ready[0]
            mid = str(pick.get('title_id') or '')
            if at_loan_cap:
                edition_log(f"'{title}': hold on OverDrive {mid} is ready, but the loan slot is reserved; "
                            "leaving it for a later pass.")
                _record_deferred(state, key, title, author, 'ready hold; loan slot reserved', state_path,
                                 summary, reason='loan slot reserved')
                return
            edition_log(f"hold granted: '{title}' OverDrive {mid} is ready to borrow.")
            if not navigate_to_shelf(page):
                raise RuntimeError('could not open the shelf to borrow')
            fresh = matching_entries(_collect_hold_entries(page), title, author)
            if mid:
                fresh = [f for f in fresh if str(f.get('title_id') or '') == mid]
            if not fresh:
                _save_state_record(state, 'errors', key, {
                    'title': title, 'author': author,
                    'detail': 'ready hold was not on the shelf at borrow time',
                    'updated_at': _utc_now(),
                }, state_path)
                summary['failed'] += 1
                return
            tile = audiobook_hold_tiles(page).nth(fresh[0]['index'])
            borrowed_title = fresh[0].get('title') or title
            _clear_not_owned(state, key)
            if not borrow_audiobook_hold(page, tile, borrowed_title):
                _save_state_record(state, 'errors', key, {
                    'title': title, 'author': author,
                    'detail': 'borrow did not complete',
                    'updated_at': _utc_now(),
                }, state_path)
                summary['failed'] += 1
                return
            note_script_borrow(state, key, borrowed_title, author, state_path, media_id=mid)
            edition_log(f"choice: '{title}' -> OverDrive {mid}, the first edition whose hold came in. Borrowed.")
            opened = borrow_success_visible(page, borrowed_title)
            download = download_loan_for_sync(
                page, borrowed_title, author, opened_from_borrow_success=opened,
                **({'media_id': mid} if mid else {}),
            )
            _finish_verified_download(
                page, state, key, download, borrowed_title, author, summary, state_path,
                media_id=mid, multi=True,
            )
            return
        missing = [m for m in tracked_edition_ids(state, key) if m not in shelf_ids]
        _save_state_record(state, 'holds', key, {
            'title': title,
            'author': author,
            'status': 'waiting',
            'editions': shelf_ids,
            'updated_at': _utc_now(),
        }, state_path)
        if not missing:
            summary['waiting'] += 1
            return
        edition_log(f"'{title}': edition hold(s) {', '.join(missing)} not on the shelf "
                    "(cancelled, expired, or deferred); placing them again.")
        replacing = True
        action = 'place_hold'  # continue with the place_hold path below
    if action == 'return_only':
        if return_audiobook_loan(page, title, author):
            payload = dict(payload or {})
            payload['returned'] = True
            payload['updated_at'] = _utc_now()
            state.setdefault('completed', {})[key] = payload
            state.setdefault('errors', {}).pop(key, None)
            (state.get('borrowed') or {}).pop(key, None)
            save_sync_state(state, state_path)
            summary['returned'] += 1
        else:
            _save_state_record(state, 'errors', key, {
                'title': title,
                'author': author,
                'detail': 'return failed',
                'updated_at': _utc_now(),
            }, state_path)
            summary['failed'] += 1
        return
    if action == 'download':
        _clear_not_owned(state, key)
        mid = ''
        if key in (state.get('edition_holds') or {}):
            mid = str((payload or {}).get('title_id') or '')
        download = download_loan_for_sync(page, title, author, **({'media_id': mid} if mid else {}))
        _finish_verified_download(page, state, key, download, title, author, summary, state_path,
                                  media_id=mid)
        return
    if action == 'borrow' and at_loan_cap:
        print("  Hold is ready, but the loan limit is reached. Leaving it for a later pass.")
        _record_deferred(state, key, title, author, 'ready hold; loan slot reserved', state_path, summary,
                         reason='loan slot reserved')
        return
    if action == 'borrow':
        if not navigate_to_shelf(page):
            raise RuntimeError('could not open the shelf to borrow')
        fresh = matching_entries(_collect_hold_entries(page), title, author)
        if len(fresh) != 1:
            _save_state_record(state, 'errors', key, {
                'title': title, 'author': author,
                'detail': 'ready hold was not on the shelf at borrow time',
                'updated_at': _utc_now(),
            }, state_path)
            summary['failed'] += 1
            return
        tile = audiobook_hold_tiles(page).nth(fresh[0]['index'])
        borrowed_title = fresh[0].get('title') or title
        _clear_not_owned(state, key)
        if not borrow_audiobook_hold(page, tile, borrowed_title):
            _save_state_record(state, 'errors', key, {
                'title': title, 'author': author,
                'detail': 'borrow did not complete',
                'updated_at': _utc_now(),
            }, state_path)
            summary['failed'] += 1
            return
        mid = ''
        if key in (state.get('edition_holds') or {}):
            mid = str(fresh[0].get('title_id') or '')
            edition_log(f"hold granted: '{title}' OverDrive {mid or '?'} was borrowed.")
        note_script_borrow(state, key, borrowed_title, author, state_path, media_id=mid)
        opened = borrow_success_visible(page, borrowed_title)
        download = download_loan_for_sync(
            page, borrowed_title, author, opened_from_borrow_success=opened,
            **({'media_id': mid} if mid else {}),
        )
        _finish_verified_download(
            page, state, key, download, borrowed_title, author, summary, state_path,
            media_id=mid,
        )
        return
    if action != 'place_hold':
        summary['failed'] += 1
        return

    if tracked_edition_ids(state, key) and not replacing:
        edition_log(f"'{title}': tracked edition holds are no longer on the shelf; placing them again.")
    if at_loan_cap:
        # Holds do not count against the loan limit, so a hold is still placed
        # when the title is checked out. An available-now title is deferred.
        result = place_audiobook_hold(page, title, author, allow_borrow=False, hold_guard=hold_guard)
    else:
        result = place_audiobook_hold(page, title, author, hold_guard=hold_guard)
    status = result.get('status')
    matched_title = result.get('title') or title
    matched_author = result.get('author') or author
    multi_ids = result.get('media_ids')  # set when several editions matched
    picked_id = str(result.get('media_id') or '') if multi_ids else ''
    picked = {'media_id': picked_id} if picked_id else {}
    if status == HOLD_BORROWED:
        # Available now: borrow was already clicked. No operator prompt.
        _clear_not_owned(state, key)
        note_script_borrow(state, key, matched_title, matched_author, state_path, media_id=picked_id)
        download = download_loan_for_sync(
            page, matched_title, matched_author, opened_from_borrow_success=True, **picked,
        )
        _finish_verified_download(
            page, state, key, download, matched_title, matched_author, summary, state_path,
            media_id=picked_id, multi=bool(multi_ids),
        )
        return
    if status == HOLD_ALREADY_BORROWED:
        _clear_not_owned(state, key)
        download = download_loan_for_sync(page, matched_title, matched_author, **picked)
        _finish_verified_download(
            page, state, key, download, matched_title, matched_author, summary, state_path,
            media_id=picked_id, multi=bool(multi_ids),
        )
        return
    if status == HOLD_DEFERRED:
        _clear_not_owned(state, key)
        _record_deferred(
            state, key, result.get('title') or title, result.get('author') or author,
            result.get('detail') or 'loan slot reserved', state_path, summary,
            reason='loan slot reserved',
        )
        return
    if status == ld.HOLD_LIMIT_REFUSED:
        if multi_ids:
            _track_edition_holds(state, key, title, author, multi_ids)
        _record_deferred(
            state, key, result.get('title') or title, result.get('author') or author,
            'Libby refused the hold: holds limit reached', state_path, summary,
            reason='holds limit reached',
        )
        return
    if status == HOLD_DEFERRED_HOLDS:
        if multi_ids:
            _track_edition_holds(state, key, title, author, multi_ids)
        _record_deferred(
            state, key, result.get('title') or title, result.get('author') or author,
            'hold slot reserved', state_path, summary, reason='hold slot reserved',
        )
        return
    if isinstance(state.get('deferred'), dict):
        state['deferred'].pop(key, None)
    if status in (HOLD_PLACED, HOLD_ALREADY_ON_HOLD):
        _clear_not_owned(state, key)
        hold_record = {
            'title': matched_title,
            'author': matched_author,
            'status': status,
            'updated_at': _utc_now(),
        }
        if multi_ids:
            _track_edition_holds(state, key, title, author, multi_ids)
            hold_record['editions'] = list(multi_ids.get('held') or [])
        _save_state_record(state, 'holds', key, hold_record, state_path)
        state.setdefault('errors', {}).pop(key, None)
        save_sync_state(state, state_path)
        summary['placed'] += 1
        return
    # Only a confirmed "library does not carry this" result starts the
    # 30-day timer. failed, and not_found from a search that never settled,
    # are recorded as errors and retried on the next run.
    if status == HOLD_NOT_OWNED:
        checked = _utc_now(now)
        _save_state_record(state, 'skipped', key, {
            'title': matched_title,
            'author': matched_author,
            'reason': 'not_owned',
            'detail': result.get('detail') or '',
            'last_checked': checked,
            'updated_at': checked,
        }, state_path)
        print(
            f"  Library does not carry '{matched_title}'. "
            f"Next search after {recheck_days} day(s) ({checked})."
        )
        summary['not_owned'] += 1
        return
    _save_state_record(state, 'errors', key, {
        'title': matched_title,
        'author': matched_author,
        'detail': f"{status}: {result.get('detail') or ''}".strip(),
        'updated_at': _utc_now(),
    }, state_path)
    summary['failed'] += 1


def _record_deferred(state, key, title, author, detail, state_path, summary, reason='loan slot reserved'):
    """Remember a borrow or hold skipped to keep a slot free. Retried on the next pass."""
    state.setdefault('deferred', {})[key] = {
        'title': title,
        'author': author,
        'reason': reason,
        'detail': detail,
        'updated_at': _utc_now(),
    }
    state.setdefault('errors', {}).pop(key, None)
    save_sync_state(state, state_path)
    summary['deferred'] = summary.get('deferred', 0) + 1


def tracked_edition_ids(state, key, statuses=('held', 'deferred')):
    """OverDrive ids of a book's tracked edition holds that are still wanted."""
    entry = (state.get('edition_holds') or {}).get(key) or {}
    editions = entry.get('editions') or {}
    return [mid for mid, info in editions.items() if (info or {}).get('status') in statuses]


def _track_edition_holds(state, key, title, author, media_ids):
    """Remember which editions of one book have holds (or still need one).

    state['edition_holds'][key] = {'title', 'author', 'updated_at',
    'editions': {media_id: {'status': held|deferred|unholdable|cancel_failed, 'updated_at'}}}
    """
    holds = state.get('edition_holds')
    if not isinstance(holds, dict):
        holds = state['edition_holds'] = {}
    entry = holds.setdefault(key, {'title': title, 'author': author, 'editions': {}})
    editions = entry.setdefault('editions', {})
    stamp = _utc_now()
    for mid in media_ids.get('held') or []:
        if mid:
            editions[str(mid)] = {'status': 'held', 'updated_at': stamp}
    for mid in list(media_ids.get('deferred') or []) + list(media_ids.get('failed') or []):
        if mid:
            editions[str(mid)] = {'status': 'deferred', 'updated_at': stamp}
    for mid in media_ids.get('unholdable') or []:
        if mid and str(mid) not in editions:
            editions[str(mid)] = {'status': 'unholdable', 'updated_at': stamp}
    entry['updated_at'] = stamp
    return entry


def _record_chosen_edition(state, key, title, media_id, reason):
    """Store the automatically chosen edition in the book's editions record."""
    if not media_id:
        return False
    editions = state.get('editions')
    if not isinstance(editions, dict):
        editions = state['editions'] = {}
    current = editions.get(key) if isinstance(editions.get(key), dict) else {}
    if str(current.get('media_id') or '') == str(media_id):
        return False
    editions[key] = {'media_id': str(media_id), 'chosen_at': _utc_now(), 'note': f'automatic: {reason}'}
    edition_log(f"chosen edition recorded: '{title}' -> OverDrive {media_id} ({reason}).")
    return True


def _cleanup_edition_holds(page, state, key, title, author, chosen_id, state_path):
    """Cancel the holds on every other tracked edition once one was downloaded.

    A cancel that fails stays tracked as cancel_failed and is retried on the
    next pass (the book is skip_done by then). Deferred editions that never got
    a hold are dropped: they are not placed again after a download.
    """
    entry = (state.get('edition_holds') or {}).get(key)
    if not entry:
        return
    chosen_id = str(chosen_id or '')
    editions = entry.setdefault('editions', {})
    pending = False
    for mid, info in list(editions.items()):
        status = (info or {}).get('status')
        stamp = _utc_now()
        if chosen_id and mid == chosen_id:
            editions[mid] = {'status': 'chosen', 'updated_at': stamp}
            continue
        if status in ('held', 'cancel_failed'):
            if cancel_audiobook_hold(page, title, author, media_id=mid):
                edition_log(
                    f"hold cancelled: '{title}' OverDrive {mid} "
                    f"(chosen edition: OverDrive {chosen_id or 'unknown'})."
                )
                editions[mid] = {'status': 'cancelled', 'updated_at': stamp}
            else:
                edition_log(f"could not cancel the hold on '{title}' OverDrive {mid}; will retry next pass.")
                editions[mid] = {'status': 'cancel_failed', 'updated_at': stamp}
                pending = True
        elif status == 'deferred':
            editions[mid] = {'status': 'dropped', 'updated_at': stamp}
    if pending:
        entry['chosen'] = chosen_id
        entry['updated_at'] = _utc_now()
    else:
        state['edition_holds'].pop(key, None)
    save_sync_state(state, state_path)


def record_cli_download(title, author, download, media_id, returned, state_path=None, now=None):
    """CLI mode: record the verified download and the picked edition. Returns the key.

    Written under the state lock as a read-modify-write of the file, so a
    running pass keeps it: save_sync_state merges newer completed records
    and the editions section from disk.
    """
    path = state_path or SYNC_STATE_FILE
    key = book_sync_key(title, author)
    stamp = _utc_now(now)
    record = {
        'title': download.get('title') or title,
        'author': download.get('author') or author,
        'path': download.get('path') or '',
        'parts': download.get('parts') or 0,
        'verified': True,
        'returned': bool(returned),
        'cli': True,
        'source': led.SOURCE_CLI,
        'updated_at': stamp,
    }
    if media_id:
        record['media_id'] = str(media_id)
    with _state_lock(path):
        state = load_sync_state(path)
        state['completed'][key] = record
        if media_id:
            state['editions'][key] = {'media_id': str(media_id), 'chosen_at': stamp, 'note': 'CLI pick'}
        for bucket in ('errors', 'deferred', 'attempts'):
            if isinstance(state.get(bucket), dict):
                state[bucket].pop(key, None)
        if isinstance(state.get('skipped'), dict) and (state['skipped'].get(key) or {}).get('reason') in (
                'previously_borrowed', 'too_many_failed_downloads'):
            state['skipped'].pop(key, None)
        if isinstance(state.get('allowed'), dict):
            state['allowed'].pop(key, None)
        if returned and isinstance(state.get('borrowed'), dict):
            state['borrowed'].pop(key, None)
        _atomic_write_state(state, path)
    if record.get('path'):
        led.mark_download_complete(record['path'])
    try:
        cfg = getattr(ld, 'config', None) or {}
        root = cfg.get('_DOWNLOAD_DIR') or ''
        if root or led.CLI_OVERRIDE['path']:
            led.record_book(led.resolve_ledger_path(root, cfg), record['title'], record['author'],
                            led.SOURCE_CLI, media_ids=[media_id] if media_id else [],
                            book_path=record['path'], parts=record['parts'], folder_titles=[title], key=key)
    except OSError as exc:
        print(f"[ledger] could not record '{title}': {exc}")
    return key


def _remember_library_key(state_path, key):
    if not state_path or not key:
        return
    state = load_sync_state(state_path)
    state['libby_library_key'] = key
    save_sync_state(state, state_path)


def ensure_library_key(config, page=None, state_path=None, get=None):
    """Resolve the Libby library slug once, before any title is searched.

    Order: LIBBY_LIBRARY_KEY, the signed-in page (URL, links, localStorage),
    the key cached in the sync state file, then OverDrive's public library
    lookup for config LIBRARY. The resolved key is cached in the state file.
    """
    config_key = str((config or {}).get('LIBBY_LIBRARY_KEY') or '').strip()
    if config_key:
        ld.set_cached_library_key(config_key)
        return config_key
    detected = ''
    if page is not None and hasattr(page, 'locator'):
        try:
            detected = ld.detect_library_key_from_page(page) or ''
        except Exception as exc:
            print(f"Could not read a library key from the signed-in Libby page: {exc}")
    if detected:
        _remember_library_key(state_path, detected)
        ld.set_cached_library_key(detected)
        return detected
    state = load_sync_state(state_path) if state_path else {}
    cached = str((state or {}).get('libby_library_key') or '').strip()
    if cached:
        ld.set_cached_library_key(cached)
        return cached
    name = str((config or {}).get('LIBRARY') or '').strip()
    found = ld.lookup_library_key(name, get=get) if name else ''
    if found:
        _remember_library_key(state_path, found)
        ld.set_cached_library_key(found)
        return found
    raise ld.LibraryKeyError(
        'Libby library key was not found, so catalog search did not start.\n'
        'Set LIBBY_LIBRARY_KEY in libby_config.json to the slug in '
        'https://libbyapp.com/library/<key>.\n'
        'The signed-in page had no key, the sync state had none cached, and '
        f'OverDrive lookup for LIBRARY={name!r} did not return a match.'
    )


def adopt_runtime_config(config=None):
    """Use one config dict for --sync, including when the script is ``__main__``.

    ``python libby_download.py`` loads this file as ``__main__`` and a second
    time as ``libby_download``. Helpers must read the dict ``run()`` filled,
    which the caller passes in. That dict is also stored on the entry-point
    module so download code and ``ld.config`` stay aligned.
    """
    global ld
    module = ld.share_entrypoint_module()
    ld = module
    if config is None:
        return module.config
    if getattr(module, 'config', None) is not config:
        module.config = config
    return config


def sync_goodreads_to_libby(page, state_path=None, recheck_days=DEFAULT_RECHECK_DAYS, config=None,
                            limit=None, session=None, ledger_path=None, dry_run=False):
    """One automatic pass. With dry_run=True nothing is borrowed, held, cancelled, returned, downloaded or
    written: each title is reported as "[dry-run] would ...". --limit must be 1 or more (0 is not "no limit")."""
    if limit is not None and limit < 1:
        print(f"--limit must be 1 or more (got {limit}). Leave it out to process the whole shelf.")
        return 2
    with led.read_only_mode(bool(dry_run)):
        return _sync_goodreads_to_libby(page, state_path=state_path, recheck_days=recheck_days, config=config,
                                        limit=limit, session=session, ledger_path=ledger_path)


def _sync_goodreads_to_libby(page, state_path=None, recheck_days=DEFAULT_RECHECK_DAYS, config=None,
                             limit=None, session=None, ledger_path=None):
    """Poll Goodreads, place holds, download ready audiobooks, return them.

    Safe to rerun. Per-title failures are recorded and the loop continues.
    Returns 0 when every title was handled, 1 when any title failed, 3 when
    Goodreads itself could not be read, and 4 (EXIT_BROWSER_FAILED) when
    Chrome closed and could not be relaunched.

    ``session`` (a libby_download.BrowserSession) lets the loop relaunch a
    closed browser and retry the title it was on, instead of failing every
    remaining title against a dead page.

    ``config`` is the dict loaded by the process entry point. Pass it so a
    second import of libby_download cannot hide GOODREADS_USER_ID.
    """
    from goodreads_shelf import GoodreadsFeedError, fetch_want_to_read

    active = adopt_runtime_config(config)
    state_path = state_path or SYNC_STATE_FILE
    if led.is_read_only():
        print("DRY RUN: nothing will be borrowed, held, cancelled, returned, downloaded or saved. "
              "Libby is only read.")
    try:
        key = ensure_library_key(active, page=page, state_path=state_path)
    except ld.LibraryKeyError as exc:
        print(exc)
        return 2
    print(f"Libby library key: {key}")
    try:
        shelf = fetch_want_to_read(active)
    except GoodreadsFeedError as exc:
        print(exc)
        return 3
    except Exception as exc:
        print(f"Goodreads shelf could not be read: {exc}")
        return 3

    books = shelf.get('books') or []
    if not shelf.get('complete'):
        print(
            "Goodreads harvest was incomplete. Holds are placed for the titles "
            "that were read. Rerun to pick up the rest."
        )
    print(f"Goodreads want-to-read: {len(books)} title(s). State file: {state_path}")
    if limit is not None and limit > 0 and len(books) > limit:
        print(f"--limit {limit}: processing the first {limit} title(s) only.")
        books = books[:limit]
    state = load_sync_state(state_path)
    ld.set_book_editions(state['editions'])
    # Card hold limits learned in earlier passes, used when Libby's card data
    # cannot be read this pass.
    ld.begin_hold_pass(state.get(CARD_LIMITS_SECTION) if isinstance(state.get(CARD_LIMITS_SECTION), dict) else {})
    set_context(build_sync_context(page, state, state_path, active, ledger_path=ledger_path))
    summary = {
        'skip_done': 0,
        'waiting': 0,
        'placed': 0,
        'downloaded': 0,
        'returned': 0,
        'not_owned': 0,
        'deferred': 0,
        'claimed': 0,
        'skip_history': 0,
        'skip_attempts': 0,
        'failed': 0,
    }
    aborted = False
    for book in books:
        title = book.get('title') or ''
        author = book.get('author') or ''
        if not title:
            continue
        retried = False
        while True:
            if session is not None:
                page = session.page
            before = dict(summary)
            error = None
            try:
                refresh_editions(state, state_path)  # pick up a --set-edition made mid-pass
                _sync_one_book(
                    page, title, author, state, state_path, summary, recheck_days=recheck_days,
                )
            except Exception as exc:
                error = exc
            if session is not None and not session.alive():
                print(f"  Browser closed while working on '{title}'.")
                if not session.relaunch():
                    error = error or RuntimeError('browser closed')
                    aborted = True
                elif not retried:
                    retried = True
                    summary.clear()
                    summary.update(before)
                    print(f"  Retrying '{title}' in the new browser.")
                    continue
            if error is not None:
                _record_book_error(state, state_path, summary, title, author, error)
            break
        if aborted:
            print("Stopping this pass early: the browser could not be relaunched. "
                  "The next pass will pick up the remaining titles.")
            break
    set_context(None)
    print('Sync summary: ' + ', '.join(f'{name}={count}' for name, count in summary.items()))
    if led.is_read_only():
        print("DRY RUN finished. Nothing was borrowed, held, cancelled, returned, downloaded or saved.")
    if aborted:
        return ld.EXIT_BROWSER_FAILED
    return 0 if summary['failed'] == 0 else 1


def _record_book_error(state, state_path, summary, title, author, exc):
    print(f"  Failed on '{title}': {ld.mask_secrets_in_text(str(exc))}")
    key = book_sync_key(title, author)
    state.setdefault('errors', {})[key] = {
        'title': title,
        'author': author,
        'detail': ld.mask_secrets_in_text(str(exc)),
        'updated_at': _utc_now(),
    }
    save_sync_state(state, state_path)
    summary['failed'] += 1
