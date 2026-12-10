"""Goodreads Want to Read -> Libby hold, download, and return.

The browser steps call the existing Libby helpers. What to do for each title
is decided by decide_sync_action, which is pure and covered by unit tests.
Search, borrow, and return selectors those helpers use are marked LIVE TEST
in libby_download.py and have not been run against a signed-in session.
"""

import json
import os
import re
import time

import libby_download as ld
from libby_download import (
    HOLD_ALREADY_BORROWED,
    HOLD_ALREADY_ON_HOLD,
    HOLD_BORROWED,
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
)


SYNC_STATE_FILE = 'libby_sync_state.json'
PART_FILE_RE = re.compile(r'^Part_(\d+)\.mp3$', re.IGNORECASE)


def _utc_now():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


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


def completed_download_still_present(record):
    """True when a state record points at a folder whose parts still verify."""
    if not record or not record.get('verified'):
        return False
    ok, _detail = verify_book_parts(record.get('path') or '')
    return ok


def empty_sync_state():
    return {'version': 1, 'completed': {}, 'holds': {}, 'skipped': {}, 'errors': {}}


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
    data.setdefault('version', 1)
    return data


def save_sync_state(state, path=None):
    path = path or SYNC_STATE_FILE
    temporary = path + '.tmp'
    with open(temporary, 'w') as handle:
        json.dump(state, handle, indent=2)
        handle.write('\n')
    os.replace(temporary, path)


def decide_sync_action(title, author, loans, holds, state):
    """Choose the next step for one Goodreads title. Pure: no browser writes.

    ``loans`` and ``holds`` are dicts with title, author, and (for holds) status/ready.
    Returns ``(action, key, payload)``.
    """
    key = book_sync_key(title, author)
    done = (state.get('completed') or {}).get(key)
    if done and done.get('verified') and completed_download_still_present(done):
        if done.get('returned'):
            return 'skip_done', key, done
        return 'return_only', key, done
    skipped = (state.get('skipped') or {}).get(key) or {}
    if skipped.get('reason') == 'not_owned':
        return 'skip_not_owned', key, skipped
    loan_hits = matching_entries(loans, title, author)
    if len(loan_hits) > 1:
        return 'ambiguous_shelf', key, loan_hits
    if len(loan_hits) == 1:
        return 'download', key, loan_hits[0]
    hold_hits = matching_entries(holds, title, author)
    if len(hold_hits) > 1:
        return 'ambiguous_shelf', key, hold_hits
    if len(hold_hits) == 1:
        hold = hold_hits[0]
        if hold.get('ready') or hold_is_ready(hold.get('status', '')):
            return 'borrow', key, hold
        return 'waiting', key, hold
    return 'place_hold', key, None


def sync_config_problems(config):
    """Problems that would make --sync prompt or guess. Empty when it can run."""
    problems = []
    saved_once = (
        'Run python libby_download.py once interactively so libby_config.json '
        'saves this, then rerun --sync.'
    )
    for field in ('LIBRARY_CARD_NUMBER', 'LIBBY_PASSWORD', 'LIBRARY', 'DOWNLOAD_DIRECTORY'):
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
        entries.append({
            'title': title,
            'author': author,
            'status': status,
            'ready': ready,
            'index': index,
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


def download_loan_for_sync(page, title, author, opened_from_borrow_success=False):
    """Open a borrowed audiobook, run the existing download, verify part files.

    Does not return the loan. Restores the audiobooks root on config.
    On the post-borrow success page, pass opened_from_borrow_success=True.
    Series metadata is skipped in that case, same as the interactive path.
    """
    base = ld.config['DOWNLOAD_DIRECTORY']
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
        hits = matching_entries(_loan_entries(page), title, author)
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
    download_cover_image(title_metadata.get('cover_url'), book_dir)
    ld.config['DOWNLOAD_DIRECTORY'] = book_dir
    parts = 0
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
        ld.config['DOWNLOAD_DIRECTORY'] = base
    ok, detail = verify_book_parts(book_dir)
    return _download_result(
        ok, book_dir, detail, parts=parts or 0,
        title=title_metadata.get('title') or selected_title,
        author=title_metadata.get('author_name') or selected_author,
    )


def _save_state_record(state, bucket, key, record, state_path):
    state.setdefault(bucket, {})[key] = record
    save_sync_state(state, state_path)


def _finish_verified_download(page, state, key, download, title, author, summary, state_path):
    """Return the loan only after part files verify. A short download stays borrowed."""
    if not download.get('ok'):
        print(
            f"  Parts not verified ({download.get('detail')}). "
            "Leaving the loan checked out so a rerun can retry."
        )
        _save_state_record(state, 'errors', key, {
            'title': title,
            'author': author,
            'detail': download.get('detail') or 'verify failed',
            'path': download.get('path') or '',
            'updated_at': _utc_now(),
        }, state_path)
        summary['failed'] += 1
        navigate_to_shelf(page)
        return
    returned = return_audiobook_loan(
        page, download.get('title') or title, download.get('author') or author,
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
    state.setdefault('completed', {})[key] = record
    state.setdefault('errors', {}).pop(key, None)
    save_sync_state(state, state_path)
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


def _sync_one_book(page, title, author, state, state_path, summary):
    if not navigate_to_shelf(page):
        raise RuntimeError('could not open the Libby shelf')
    key = book_sync_key(title, author)
    done = (state.get('completed') or {}).get(key)
    if done and done.get('verified') and not completed_download_still_present(done):
        print(f"  Recorded files for '{title}' are gone. The title will be processed again.")
        done = dict(done)
        done['verified'] = False
        done['returned'] = False
        state.setdefault('completed', {})[key] = done
    loans = _loan_entries(page)
    holds = _collect_hold_entries(page)
    action, key, payload = decide_sync_action(title, author, loans, holds, state)
    print(f"\n[{action}] {title}" + (f" — {author}" if author else ""))

    if action == 'skip_done':
        summary['skip_done'] += 1
        return
    if action == 'skip_not_owned':
        print("  Skipping: marked not owned by the library. Delete that entry in the state file to retry.")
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
    if action == 'ambiguous_shelf':
        _save_state_record(state, 'errors', key, {
            'title': title,
            'author': author,
            'detail': 'more than one shelf tile matched',
            'updated_at': _utc_now(),
        }, state_path)
        summary['failed'] += 1
        return
    if action == 'return_only':
        if return_audiobook_loan(page, title, author):
            payload = dict(payload or {})
            payload['returned'] = True
            payload['updated_at'] = _utc_now()
            state.setdefault('completed', {})[key] = payload
            state.setdefault('errors', {}).pop(key, None)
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
        download = download_loan_for_sync(page, title, author)
        _finish_verified_download(page, state, key, download, title, author, summary, state_path)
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
        if not borrow_audiobook_hold(page, tile, borrowed_title):
            _save_state_record(state, 'errors', key, {
                'title': title, 'author': author,
                'detail': 'borrow did not complete',
                'updated_at': _utc_now(),
            }, state_path)
            summary['failed'] += 1
            return
        opened = borrow_success_visible(page, borrowed_title)
        download = download_loan_for_sync(
            page, borrowed_title, author, opened_from_borrow_success=opened,
        )
        _finish_verified_download(
            page, state, key, download, borrowed_title, author, summary, state_path,
        )
        return
    if action != 'place_hold':
        summary['failed'] += 1
        return

    result = place_audiobook_hold(page, title, author)
    status = result.get('status')
    matched_title = result.get('title') or title
    matched_author = result.get('author') or author
    if status == HOLD_BORROWED:
        download = download_loan_for_sync(
            page, matched_title, matched_author, opened_from_borrow_success=True,
        )
        _finish_verified_download(
            page, state, key, download, matched_title, matched_author, summary, state_path,
        )
        return
    if status == HOLD_ALREADY_BORROWED:
        download = download_loan_for_sync(page, matched_title, matched_author)
        _finish_verified_download(
            page, state, key, download, matched_title, matched_author, summary, state_path,
        )
        return
    if status in (HOLD_PLACED, HOLD_ALREADY_ON_HOLD):
        _save_state_record(state, 'holds', key, {
            'title': matched_title,
            'author': matched_author,
            'status': status,
            'updated_at': _utc_now(),
        }, state_path)
        state.setdefault('errors', {}).pop(key, None)
        save_sync_state(state, state_path)
        summary['placed'] += 1
        return
    if status == HOLD_NOT_OWNED:
        _save_state_record(state, 'skipped', key, {
            'title': matched_title,
            'author': matched_author,
            'reason': 'not_owned',
            'detail': result.get('detail') or '',
            'updated_at': _utc_now(),
        }, state_path)
        summary['not_owned'] += 1
        return
    _save_state_record(state, 'errors', key, {
        'title': matched_title,
        'author': matched_author,
        'detail': f"{status}: {result.get('detail') or ''}".strip(),
        'updated_at': _utc_now(),
    }, state_path)
    summary['failed'] += 1


def sync_goodreads_to_libby(page, state_path=None):
    """Poll Goodreads, place holds, download ready audiobooks, return them.

    Safe to rerun. Per-title failures are recorded and the loop continues.
    Returns 0 when every title was handled, 1 when any title failed, 3 when
    Goodreads itself could not be read.
    """
    from goodreads_shelf import GoodreadsFeedError, fetch_want_to_read

    state_path = state_path or SYNC_STATE_FILE
    try:
        shelf = fetch_want_to_read(ld.config)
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
    state = load_sync_state(state_path)
    summary = {
        'skip_done': 0,
        'waiting': 0,
        'placed': 0,
        'downloaded': 0,
        'returned': 0,
        'not_owned': 0,
        'failed': 0,
    }
    for book in books:
        title = book.get('title') or ''
        author = book.get('author') or ''
        if not title:
            continue
        try:
            _sync_one_book(page, title, author, state, state_path, summary)
        except Exception as exc:
            print(f"  Failed on '{title}': {exc}")
            key = book_sync_key(title, author)
            state.setdefault('errors', {})[key] = {
                'title': title,
                'author': author,
                'detail': str(exc),
                'updated_at': _utc_now(),
            }
            save_sync_state(state, state_path)
            summary['failed'] += 1
    print('Sync summary: ' + ', '.join(f'{name}={count}' for name, count in summary.items()))
    return 0 if summary['failed'] == 0 else 1
