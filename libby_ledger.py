"""Durable record of the books this tool has already downloaded, and helpers to avoid doing it twice.

Why this exists: libby_sync_state.json lives next to the code, and "completed"
there used to mean "the files are still at the recorded path". A clean checkout
lost it, and moving a finished book out of the output folder made the book look
unfinished, so automatic mode borrowed and downloaded it again.

Three independent records now say a book is done, and any one is enough:

* the state file's "completed" bucket (a record there is final; the files may
  have been moved since),
* the ledger, a small JSON file kept in the output root (default
  <audiobooks root>/.libby-downloaded.json) so it travels with the books,
* an existing book folder with audio files in the output root (or in the extra
  roots named by LIBBY_EXISTING_BOOK_ROOTS).

Libby's own Timeline is a fourth, weaker signal (see parse_timeline_text).

This module has no browser or Libby dependencies, so it can be imported from
libby_download (CLI and interactive modes) and libby_sync without a cycle.
"""

import contextlib
import fcntl
import json
import os
import re
import time

LEDGER_NAME = '.libby-downloaded.json'
LEDGER_VERSION = 1
DOWNLOADING_NAME = '.libby-downloading'
COMPLETE_NAME = '.libby-complete'
EXTERNAL_SCAN_TIMEOUT_S = 120
AUDIO_EXTENSIONS = ('.mp3', '.m4b', '.m4a', '.flac', '.ogg', '.opus', '.aac', '.wma')
PART_FILE_RE = re.compile(r'^Part_(\d+)\.mp3$', re.IGNORECASE)

# Where a "finished" record came from. Everything except 'automatic' (a download
# this tool verified itself) is a statement that a copy exists somewhere.
SOURCE_AUTOMATIC = 'automatic'
SOURCE_CLI = 'cli'
SOURCE_INTERACTIVE = 'interactive'
SOURCE_LEDGER = 'ledger'
SOURCE_FOLDER = 'existing-folder'
SOURCE_NEPHILA = 'nephila-existing'
SOURCE_PUSHED = 'pushed-books'


# Dry run: nothing under the output root, the state file or the ledger may be written.
_READ_ONLY = False


def set_read_only(flag):
    global _READ_ONLY
    _READ_ONLY = bool(flag)


def is_read_only():
    return _READ_ONLY


@contextlib.contextmanager
def read_only_mode(flag=True):
    """Read-only while inside the block. Never switches off an outer read-only block."""
    global _READ_ONLY
    previous = _READ_ONLY
    _READ_ONLY = bool(flag) or previous
    try:
        yield
    finally:
        _READ_ONLY = previous


def utc_stamp(now=None):
    return str(now) if now else time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


# ---------------------------------------------------------------- keys

def _norm(text):
    text = (text or '').replace('\xa0', ' ').replace('&nbsp;', ' ').lower()
    text = text.replace('&', ' and ').replace('\u00bd', ' 1 2 ')
    text = re.sub(r"['\u2019]", '', text)
    return re.sub(r'[^a-z0-9]+', ' ', text).strip()


def _strip_article(text):
    return re.sub(r'^(the|a|an) ', '', text)


def author_last(name):
    """Surname of a display name ('Ann Leckie') or a file-as name ('Leckie, Ann')."""
    name = re.sub(r'\(.*?\)', '', (name or '').replace('\xa0', ' ')).strip().lower()
    if not name:
        return ''
    if ',' in name:
        name = name.split(',', 1)[0]
    parts = [p.strip('.') for p in name.split() if p.strip('.')]
    return parts[-1] if parts else ''


def book_key(title, author=''):
    """The state file's key for a book (same as libby_sync.book_sync_key)."""
    title_key = re.sub(r'[^a-z0-9]+', ' ', (title or '').replace('\xa0', ' ').replace('&nbsp;', ' ').strip().lower()).strip()
    return f"{title_key}|{author_last(author)}"


def main_title(title):
    """Title without a subtitle or a trailing (Series, #1)."""
    text = re.sub(r'\s*[\(\[].*?[\)\]]', '', title or '')
    return re.split(r'\s*[:\u2014\u2013]\s*|\s+-\s+', text)[0]


def match_keys(title, author=''):
    """(full, main) comparable keys: article-insensitive title plus the author's surname."""
    last = author_last(author)
    full = _strip_article(_norm(title))
    main = _strip_article(_norm(main_title(title)))
    return f"{full}|{last}", f"{main}|{last}"


def authors_in(text):
    """Surnames in an author credit such as 'Bill Burnett, Dave Evans' or 'A and B'."""
    parts = [p for p in re.split(r',|&|\band\b', text or '') if p.strip()]
    lasts = {author_last(p) for p in parts}
    lasts.add(author_last(text))
    return {x for x in lasts if x}


def keys_hit(requested, known):
    """True when a requested (full, main) pair matches a set of known full keys.

    The main key only matches a known FULL key, never another book's main key,
    so 'Mistborn: The Final Empire' does not match 'Mistborn: The Well of
    Ascension'. A requested title with a subtitle still matches a record that
    stored the shorter title ('Wild: From Lost to Found...' against 'Wild').
    """
    full, main = requested
    return full in known or main in known


# ---------------------------------------------------------------- config

def resolve_ledger_path(audiobooks_root, config=None, cli_path=None, environ=None):
    """Ledger file path: --ledger, then LIBBY_LEDGER_FILE (env), then the config key, then the output root."""
    env = os.environ if environ is None else environ
    cli_path = cli_path or CLI_OVERRIDE['path']
    for value in (cli_path, env.get('LIBBY_LEDGER_FILE'), (config or {}).get('LIBBY_LEDGER_FILE')):
        if value and str(value).strip():
            return os.path.abspath(os.path.expanduser(str(value).strip()))
    return os.path.join(os.path.abspath(audiobooks_root or '.'), LEDGER_NAME)


def existing_book_roots(audiobooks_root, config=None, environ=None):
    """Folders searched for books that already exist: the output root plus LIBBY_EXISTING_BOOK_ROOTS."""
    env = os.environ if environ is None else environ
    roots = [os.path.abspath(audiobooks_root)] if audiobooks_root else []
    extra = env.get('LIBBY_EXISTING_BOOK_ROOTS') or (config or {}).get('LIBBY_EXISTING_BOOK_ROOTS') or []
    if isinstance(extra, str):
        extra = [p for p in re.split(r'[:;\n]', extra) if p.strip()]
    for path in extra:
        path = os.path.abspath(os.path.expanduser(str(path).strip()))
        if path not in roots:
            roots.append(path)
    return roots


def _config_text(name, config=None, environ=None):
    env = os.environ if environ is None else environ
    raw = env.get(name)
    if raw is None:
        raw = (config or {}).get(name) or ''
    return str(raw).strip()


def existing_books_file(config=None, environ=None):
    """Path of LIBBY_EXISTING_BOOKS_FILE, or '' when unset."""
    path = _config_text('LIBBY_EXISTING_BOOKS_FILE', config, environ)
    return os.path.abspath(os.path.expanduser(path)) if path else ''


def external_scan_command(config=None, environ=None):
    """Command of LIBBY_EXTERNAL_SCAN_COMMAND, or '' when unset."""
    return _config_text('LIBBY_EXTERNAL_SCAN_COMMAND', config, environ)


def parse_external_book_list(text):
    """Books named by an external list.

    Accepts a JSON list of {title, author, path} objects, a JSON object with a
    "books" list, or one entry per line: a folder path, or "Title | Author".
    Blank lines and lines starting with # are ignored.
    """
    text = (text or '').strip()
    if not text:
        return []
    if text[0] in '[{':
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, dict):
            data = data.get('books') or []
        if isinstance(data, list):
            books = []
            for item in data:
                if isinstance(item, str):
                    books.extend(parse_external_book_list(item))
                elif isinstance(item, dict) and (item.get('title') or item.get('path')):
                    books.append({
                        'title': str(item.get('title') or '').strip(),
                        'author': str(item.get('author') or '').strip(),
                        'path': str(item.get('path') or '').strip(),
                    })
            return books
    books = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        if '|' in line and os.path.sep not in line.split('|', 1)[0]:
            title, author = [part.strip() for part in line.split('|', 1)]
            if title:
                books.append({'title': title, 'author': author, 'path': ''})
            continue
        books.append({'title': '', 'author': '', 'path': line})
    return books


def _books_from_paths(paths):
    """Turn folder paths into complete-book records by scanning their parents' layout."""
    books = []
    for path in paths:
        path = os.path.abspath(os.path.expanduser(path))
        if not os.path.isdir(path):
            continue
        parent = os.path.dirname(path)
        # A book folder is Author/Title or Author/Series/Title. Scan from two levels up
        # when that directory exists so the author folder is the first relative part.
        root = os.path.dirname(parent) if os.path.basename(parent) else parent
        scanned = scan_book_folders([root] if os.path.isdir(root) else [parent])
        hit = next((folder for folder in scanned if os.path.abspath(folder['path']) == path and folder['complete']), None)
        if hit:
            books.append({'title': hit['title'], 'author': hit['author'], 'path': hit['path']})
        else:
            title = folder_title(os.path.basename(path))
            author = os.path.basename(parent)
            if title:
                books.append({'title': title, 'author': author, 'path': path})
    return books


def load_external_books(config=None, environ=None, runner=None):
    """Books from LIBBY_EXISTING_BOOKS_FILE and LIBBY_EXTERNAL_SCAN_COMMAND.

    The file and the command are read on every call, so a pass sees books added
    since the last one. A missing file or a failed command is reported and
    skipped; the rest of the pass continues. runner(command) -> (code, stdout)
    is for tests.
    """
    books = []
    path = existing_books_file(config, environ)
    if path:
        try:
            with open(path, 'r') as handle:
                books.extend(parse_external_book_list(handle.read()))
        except OSError as exc:
            print(f"[ledger] could not read LIBBY_EXISTING_BOOKS_FILE {path}: {exc}")
    command = external_scan_command(config, environ)
    if command:
        try:
            if runner is None:
                import subprocess
                proc = subprocess.run(
                    command, shell=True, capture_output=True, text=True,
                    timeout=EXTERNAL_SCAN_TIMEOUT_S,
                )
                code, output = proc.returncode, proc.stdout
                if code != 0:
                    err = (proc.stderr or '').strip().splitlines()
                    print(f"[ledger] LIBBY_EXTERNAL_SCAN_COMMAND exited {code}"
                          + (f": {err[-1]}" if err else ''))
                    output = ''
            else:
                code, output = runner(command)
                if code != 0:
                    print(f"[ledger] LIBBY_EXTERNAL_SCAN_COMMAND exited {code}")
                    output = ''
            if output:
                books.extend(parse_external_book_list(output))
        except Exception as exc:
            print(f"[ledger] LIBBY_EXTERNAL_SCAN_COMMAND failed: {exc}")
    resolved = []
    paths = []
    for book in books:
        if book.get('title'):
            resolved.append(book)
        elif book.get('path'):
            paths.append(book['path'])
    resolved.extend(_books_from_paths(paths))
    return resolved


def history_check_enabled(config=None, environ=None):
    env = os.environ if environ is None else environ
    raw = env.get('LIBBY_HISTORY_CHECK')
    if raw is None:
        raw = (config or {}).get('LIBBY_HISTORY_CHECK', True)
    return str(raw).strip().lower() not in ('0', 'false', 'no', 'off')


# ---------------------------------------------------------------- the ledger file

@contextlib.contextmanager
def _ledger_lock(path):
    directory = os.path.dirname(path) or '.'
    os.makedirs(directory, exist_ok=True)
    handle = open(path + '.lock', 'w')
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(handle, fcntl.LOCK_UN)
        finally:
            handle.close()


def _read(path):
    """The whole ledger dict, or None when it is missing. Raises ValueError when unreadable."""
    if not os.path.exists(path):
        return None
    with open(path, 'r') as handle:
        data = json.load(handle)
    if not isinstance(data, dict) or not isinstance(data.get('books', {}), dict):
        raise ValueError(f'{path} is not a ledger file')
    return data


def load_ledger(path):
    """The ledger's books dict. A missing or unreadable file is an empty ledger (never raises)."""
    try:
        data = _read(path)
    except (OSError, ValueError) as exc:
        print(f"[ledger] could not read {path}: {exc}. Treating it as empty; it will not be overwritten blindly.")
        return {}
    return dict((data or {}).get('books') or {})


def _write(path, books):
    if _READ_ONLY:
        return
    temporary = f'{path}.{os.getpid()}.tmp'
    with open(temporary, 'w') as handle:
        json.dump({'version': LEDGER_VERSION, 'books': books}, handle, indent=2, sort_keys=True)
        handle.write('\n')
    os.replace(temporary, path)


def _read_for_update(path):
    """Books dict to modify. An unreadable file is set aside as .corrupt-<time>, never silently lost."""
    try:
        data = _read(path)
    except (OSError, ValueError):
        backup = f'{path}.corrupt-{time.strftime("%Y%m%d-%H%M%S")}'
        if _READ_ONLY:
            return {}
        try:
            os.replace(path, backup)
            print(f"[ledger] {path} was unreadable; moved it to {backup} and started a new ledger.")
        except OSError:
            pass
        return {}
    return dict((data or {}).get('books') or {})


CLI_OVERRIDE = {'path': ''}  # set by --ledger (libby_download.main); beats env and config


def set_cli_override(path):
    CLI_OVERRIDE['path'] = str(path or '').strip()


def _apply_record(books, title, author, source, media_ids=(), book_path='', parts=0, folder_titles=(),
                  note='', stamp=None, key=None):
    key = key or book_key(title, author)
    entry = books.get(key) if isinstance(books.get(key), dict) else {}
    ids = sorted({str(m) for m in list(entry.get('media_ids') or []) + list(media_ids or []) if m})
    keys = set(entry.get('keys') or [])
    keys.add(match_keys(title, author)[0])
    for extra in folder_titles or ():
        keys.add(match_keys(extra, author)[0])
    kept_source = entry.get('source')
    entry.update({
        'title': entry.get('title') or title,
        'author': entry.get('author') or author,
        'keys': sorted(keys),
        'media_ids': ids,
        'source': kept_source if kept_source == SOURCE_AUTOMATIC else source,
        'first_recorded': entry.get('first_recorded') or stamp,
        'updated_at': stamp,
    })
    if book_path:
        entry['path'] = book_path
    if parts:
        entry['parts'] = int(parts)
    if note:
        entry['note'] = note
    books[key] = entry
    return key


def record_book(path, title, author, source, media_ids=(), book_path='', parts=0, folder_titles=(),
                note='', now=None, key=None):
    """Add or update one book in the ledger (read-modify-write under a lock). Returns its key."""
    return record_books(path, [dict(title=title, author=author, source=source, media_ids=media_ids,
                                    book_path=book_path, parts=parts, folder_titles=folder_titles,
                                    note=note, key=key)], now=now)[0]


def record_books(path, items, now=None):
    """Add or update several books with one read and one write. Returns their keys."""
    if _READ_ONLY:
        return []
    stamp = utc_stamp(now)
    with _ledger_lock(path):
        books = _read_for_update(path)
        keys = [_apply_record(books, stamp=stamp, **item) for item in items]
        if keys:
            _write(path, books)
    return keys


def forget_book(path, title, author=''):
    """Remove a book from the ledger. Returns True when an entry was removed."""
    if _READ_ONLY:
        return False
    key = book_key(title, author)
    requested = match_keys(title, author)
    with _ledger_lock(path):
        books = _read_for_update(path)
        gone = [k for k, e in books.items()
                if k == key or (isinstance(e, dict) and keys_hit(requested, set(e.get('keys') or [])))]
        for k in gone:
            books.pop(k, None)
        if gone:
            _write(path, books)
    return bool(gone)


def find_entry(books, title, author='', media_ids=()):
    """(key, entry) of the ledger entry for this book, or None. Exact key, then media ids, then titles."""
    wanted = {str(m) for m in media_ids or () if m}
    requested = match_keys(title, author)
    exact = book_key(title, author)
    if exact in books and isinstance(books[exact], dict):
        return exact, books[exact]
    for key, entry in books.items():
        if not isinstance(entry, dict):
            continue
        if wanted and wanted & {str(m) for m in entry.get('media_ids') or []}:
            return key, entry
        if keys_hit(requested, set(entry.get('keys') or [])):
            return key, entry
    return None


# ---------------------------------------------------------------- existing book folders

def folder_title(name):
    """Book title from a folder name: drops '3_', '1.5_' and 'Series 3 -- ' prefixes."""
    name = re.sub(r'^\d+(\.\d+)?[_ ]+', '', name or '')
    if ' -- ' in name:
        name = name.split(' -- ', 1)[1]
    return name.strip()


def _audio_state(directory):
    """(audio file count, part numbers) for the files directly inside a folder."""
    count, numbers = 0, []
    try:
        names = os.listdir(directory)
    except OSError:
        return 0, []
    for name in names:
        if name.startswith('.'):
            continue
        if os.path.splitext(name)[1].lower() in AUDIO_EXTENSIONS and os.path.isfile(os.path.join(directory, name)):
            count += 1
            match = PART_FILE_RE.match(name)
            if match:
                numbers.append(int(match.group(1)))
    return count, sorted(set(numbers))


def mark_download_started(book_dir):
    """Write the in-progress marker before parts are fetched. Safe to call again."""
    if not book_dir or _READ_ONLY:
        return
    os.makedirs(book_dir, exist_ok=True)
    path = os.path.join(book_dir, DOWNLOADING_NAME)
    with open(path, 'w') as handle:
        handle.write('downloading\n')
    complete = os.path.join(book_dir, COMPLETE_NAME)
    try:
        os.remove(complete)
    except OSError:
        pass


def mark_download_complete(book_dir):
    """Drop the in-progress marker and write the completion marker after verification."""
    if not book_dir or _READ_ONLY:
        return
    try:
        os.remove(os.path.join(book_dir, DOWNLOADING_NAME))
    except OSError:
        pass
    try:
        with open(os.path.join(book_dir, COMPLETE_NAME), 'w') as handle:
            handle.write('complete\n')
    except OSError:
        pass


def download_in_progress(book_dir):
    return bool(book_dir) and os.path.isfile(os.path.join(book_dir, DOWNLOADING_NAME))


def _under_root(path, root):
    if not root:
        return False
    path = os.path.abspath(path)
    root = os.path.abspath(root)
    return path == root or path.startswith(root + os.sep)


def scan_book_folders(roots, max_depth=5, download_root=None, incomplete_keys=None):
    """Folders under the roots that hold audio files directly: Author/[Series/]Title.

    Each entry: {'path', 'author', 'title', 'key', 'complete'}. A folder of
    Part_NN.mp3 files with gaps (or no Part_01) is a half-finished download,
    complete=False. Anything else with audio in it counts as a finished book.

    Under download_root (the tool's own output folder), a folder that still has
    .libby-downloading, or whose book is in incomplete_keys, is not complete.
    A contiguous run of parts is not proof the download finished. Extra roots
    from LIBBY_EXISTING_BOOK_ROOTS are left alone: those are libraries the user
    already had, and this tool does not write markers there.
    """
    incomplete = set(incomplete_keys or ())
    found = []
    for root in roots or ():
        root = os.path.abspath(root)
        if not os.path.isdir(root):
            continue
        ours = _under_root(root, download_root) if download_root else False
        base_depth = root.rstrip(os.sep).count(os.sep)
        for current, dirs, _files in os.walk(root):
            dirs[:] = sorted(d for d in dirs if not d.startswith('.') and d != '@eaDir')
            depth = current.count(os.sep) - base_depth
            if depth > max_depth:
                dirs[:] = []
                continue
            if current == root:
                continue
            count, numbers = _audio_state(current)
            if not count:
                continue
            relative = os.path.relpath(current, root).split(os.sep)
            author_dir = relative[0]
            title = folder_title(relative[-1])
            key = match_keys(title, author_dir)[0]
            complete = True
            if numbers:
                complete = numbers[0] == 1 and numbers == list(range(1, numbers[-1] + 1))
            if ours and (download_in_progress(current) or key in incomplete
                         or book_key(title, author_dir) in incomplete):
                complete = False
            found.append({
                'path': current, 'author': author_dir, 'title': title,
                'key': key, 'complete': complete,
            })
    return found


def incomplete_download_keys(state):
    """Book keys with a failed or unfinished download and no verified completion.

    A completed record, including one copied from the ledger, stays finished.
    """
    state = state or {}
    done = set()
    for key, record in (state.get('completed') or {}).items():
        if isinstance(record, dict) and record.get('finished', True) is not False:
            done.add(key)
    keys = set()
    for section in ('attempts', 'errors'):
        for key, record in (state.get(section) or {}).items():
            if key in done:
                continue
            if section == 'errors' and isinstance(record, dict):
                detail = str(record.get('detail') or '')
                if detail and 'return' in detail.lower() and 'download' not in detail.lower():
                    continue
            keys.add(key)
    for key in (state.get('borrowed') or {}):
        if key not in done:
            keys.add(key)
    match = set(keys)
    for section in ('errors', 'borrowed', 'attempts'):
        for key in keys:
            record = ((state.get(section) or {}).get(key) or {})
            if isinstance(record, dict) and record.get('title'):
                match.update(match_keys(record.get('title') or '', record.get('author') or ''))
    return match


def find_folder(index, title, author='', ignore_paths=()):
    """A complete existing book folder for this title and author, or None."""
    requested = match_keys(title, author)
    ignore = {os.path.abspath(p) for p in ignore_paths or () if p}
    for folder in index or ():
        if not folder['complete'] or os.path.abspath(folder['path']) in ignore:
            continue
        if keys_hit(requested, {folder['key']}):
            return folder
    return None


# ---------------------------------------------------------------- Libby's Timeline (history)

_TIMELINE_ENTRY_RE = re.compile(r"^(\w[\w ]*): '(.*)'\. Cover image\.$")
_TIMELINE_DATE_RE = re.compile(r'^\d{1,2} [A-Z]{3} \d{4}$')


def parse_timeline_text(text):
    """Entries from the visible text of libbyapp.com/timeline.

    Each loan reads, in order: "Audiobook: 'Title'. Cover image.", a length,
    the title, 'Title details at library', the author, an optional series
    line, 'Borrowed.' (or 'Borrowed for 14 days.') and a date such as
    '11 DEC 2026'. Returns [{'format', 'title', 'author', 'event', 'date'}].
    Only borrows are listed; the Timeline has no return events.
    """
    lines = [line.replace('\xa0', ' ').strip() for line in (text or '').split('\n')]
    starts = [i for i, line in enumerate(lines) if _TIMELINE_ENTRY_RE.match(line)]
    entries = []
    for number, start in enumerate(starts):
        end = starts[number + 1] if number + 1 < len(starts) else len(lines)
        block = lines[start + 1:min(end, start + 14)]
        fmt, title = _TIMELINE_ENTRY_RE.match(lines[start]).groups()
        author, event, date = '', '', ''
        if 'Title details at library' in block:
            after = block[block.index('Title details at library') + 1:]
            author = after[0] if after else ''
            for line in after[1:6]:
                if not event and re.match(r'^(Borrowed|Returned|Placed|Cancel|Expired|Hold)', line):
                    event = line
                elif event and not date and _TIMELINE_DATE_RE.match(line):
                    date = line
        if title and event:
            entries.append({'format': fmt, 'title': title.replace('\xa0', ' '), 'author': author,
                            'event': event, 'date': date})
    return entries


def find_history(entries, title, author=''):
    """The Timeline entry showing this audiobook was borrowed before, or None."""
    requested = match_keys(title, author)
    want_last = author_last(author)
    for entry in entries or ():
        if entry.get('format') != 'Audiobook' or not str(entry.get('event', '')).startswith('Borrowed'):
            continue
        full = match_keys(entry.get('title', ''), '')[0].split('|')[0]
        lasts = authors_in(entry.get('author', ''))
        if want_last and want_last not in lasts:
            continue
        known = {f"{full}|{want_last}"}
        if keys_hit(requested, known):
            return entry
    return None
