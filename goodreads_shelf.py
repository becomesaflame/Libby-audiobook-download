"""Read a public Goodreads shelf (title and author) without stored credentials.

Access decision (confirmed against live Goodreads on 2026-12-10):

* The official API has been closed to new developer keys since 2020-12-08.
* ``/review/list_rss/<user_id>`` (the public shelf RSS feed) was discontinued
  in October 2026. It now returns HTTP 404, including for public user 1.
* ``/review/list/<user_id>?shelf=to-read`` redirects anonymous clients to
  the sign-in page, so a signed-out HTML scrape of the shelf does not work.
* The embeddable blog widget still serves a public shelf with no login:

      https://www.goodreads.com/review/custom_widget/<user_id>
          ?shelf=to-read&num_books=100&sort=date_added&order=d
          &show_author=1&widget_id=<unique>

  The profile page ``/user/show/<user_id>`` still publishes the per-shelf
  count, which is how a harvest knows it is done.

``GOODREADS_METHOD`` in ``libby_config.json`` selects the client:

* ``widget`` (default) — the endpoint above. Lightest method that still
  returns data. The profile and the shelf must be public. No password,
  cookie, or API key is read or stored. Each response holds at most 100
  books and ignores ``page``, so larger shelves are collected by walking
  several sort orders (and a few random samples) until the profile count
  is met or the request budget runs out. Requests are spaced by one second.
* ``rss`` — the retired feed. Parsing remains so a saved export can be read,
  and a live fetch reports the 404 instead of pretending the feed works.

A signed-in Playwright scrape of the web shelf would also see a private
shelf, at the cost of storing a Goodreads password and driving another
browser session. That path is not implemented. The widget is preferred
while it works and the shelf is public.
"""

from __future__ import annotations

import html
import re
import time
import urllib.parse
from html.parser import HTMLParser

import requests


class GoodreadsFeedError(Exception):
    """The shelf could not be read. The message is safe to print."""


USER_AGENT = (
    'Mozilla/5.0 (compatible; libby-goodreads-sync/1.0; +https://www.goodreads.com/)'
)

# Sort keys the custom widget still honors. ``page`` is ignored and
# ``num_books`` is capped at 100, so each (sort, order) pair is a different
# window of at most 100 books.
WIDGET_SORTS = (
    'date_added',
    'title',
    'author',
    'date_pub',
    'avg_rating',
    'num_pages',
    'num_ratings',
    'isbn',
)
WIDGET_PAGE_CAP = 100
WIDGET_MAX_REQUESTS = 40
WIDGET_MAX_RANDOM = 8
WIDGET_PAUSE_SECONDS = 1.0

DEFAULT_METHOD = 'widget'
DEFAULT_SHELF = 'to-read'


def goodreads_settings_from_config(config):
    """Read Goodreads keys from a libby config dict. Missing keys use defaults.

    Recognized keys: GOODREADS_USER_ID, GOODREADS_SHELF, GOODREADS_METHOD.
    A numeric id pasted inside a profile URL is accepted. Nothing else in
    the config (library card, PIN) is read.
    """
    config = config or {}
    method = str(config.get('GOODREADS_METHOD') or DEFAULT_METHOD).strip().lower()
    shelf = str(config.get('GOODREADS_SHELF') or DEFAULT_SHELF).strip() or DEFAULT_SHELF
    raw_id = config.get('GOODREADS_USER_ID')
    user_id = ''
    if raw_id is not None and str(raw_id).strip():
        user_id = normalize_goodreads_user_id(raw_id)
    return {'user_id': user_id, 'shelf': shelf, 'method': method}


def normalize_goodreads_user_id(value):
    """Return the numeric id from ``123``, ``123-name``, or a profile URL."""
    text = str(value or '').strip()
    match = re.search(r'(\d+)', text)
    if not match:
        raise GoodreadsFeedError(
            'GOODREADS_USER_ID must be the numeric id from a public profile URL '
            '(goodreads.com/user/show/NUMERIC_ID). No password is used.'
        )
    return match.group(1)


def _clean_text(text):
    text = html.unescape(text or '')
    text = text.replace('\xa0', ' ').replace('&nbsp;', ' ')
    text = re.sub(r'\s+', ' ', text).strip()
    return text


def _local_tag(tag):
    if not tag:
        return ''
    if '}' in tag:
        return tag.rsplit('}', 1)[-1]
    return tag


def parse_goodreads_rss(xml_text):
    """Parse a Goodreads shelf RSS document into title/author records.

    The live ``list_rss`` endpoint was discontinued in October 2026. This
    parser is for a saved feed body (and for tests). Each record has
    ``title``, ``author``, ``book_id``, and ``review_id`` (review id is
    empty; RSS items are keyed by book id).
    """
    import xml.etree.ElementTree as ET

    if xml_text is None or not str(xml_text).strip():
        return []
    text = str(xml_text).lstrip('\ufeff').strip()
    if text[:1] == '<' and not text.lower().lstrip().startswith('<?xml') and not text.lower().lstrip().startswith('<rss'):
        lowered = text[:300].lower()
        if '<html' in lowered or '<!doctype html' in lowered:
            raise GoodreadsFeedError(
                'Goodreads returned HTML instead of a shelf RSS feed.'
            )
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise GoodreadsFeedError(f'Goodreads RSS was not valid XML: {exc}') from exc

    books = []
    for item in root.iter():
        if _local_tag(item.tag) != 'item':
            continue
        fields = {}
        for child in list(item):
            fields[_local_tag(child.tag)] = _clean_text(''.join(child.itertext()))
        title = fields.get('title') or ''
        if not title:
            continue
        author = fields.get('author_name') or ''
        books.append({
            'title': title,
            'author': author,
            'book_id': fields.get('book_id') or '',
            'review_id': '',
        })
    return books


def _decode_js_string_contents(body):
    """Decode the inside of a JavaScript single- or double-quoted string."""
    out = []
    i = 0
    length = len(body)
    while i < length:
        ch = body[i]
        if ch == '\\' and i + 1 < length:
            nxt = body[i + 1]
            mapped = {
                'n': '\n',
                'r': '\r',
                't': '\t',
                '\\': '\\',
                "'": "'",
                '"': '"',
                '/': '/',
            }
            if nxt in mapped:
                out.append(mapped[nxt])
                i += 2
                continue
            if nxt == 'u' and i + 5 < length:
                hexpart = body[i + 2:i + 6]
                try:
                    out.append(chr(int(hexpart, 16)))
                    i += 6
                    continue
                except ValueError:
                    pass
        out.append(ch)
        i += 1
    return ''.join(out)


def _extract_widget_html(js_text):
    marker = 'var widget_code = '
    start = js_text.find(marker)
    if start < 0:
        raise GoodreadsFeedError('Goodreads widget response had no widget_code assignment.')
    start += len(marker)
    if start >= len(js_text) or js_text[start] not in ("'", '"'):
        raise GoodreadsFeedError('Goodreads widget_code was not a quoted string.')
    quote = js_text[start]
    i = start + 1
    buf = []
    while i < len(js_text):
        if js_text[i] == '\\' and i + 1 < len(js_text):
            buf.append(js_text[i:i + 2])
            i += 2
            continue
        if js_text[i] == quote:
            break
        buf.append(js_text[i])
        i += 1
    else:
        raise GoodreadsFeedError('Goodreads widget_code string was not terminated.')
    return _decode_js_string_contents(''.join(buf))


class _WidgetHTMLParser(HTMLParser):
    """Pull title, author, review id, and book id out of one widget document."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.books = []
        self._current = None
        self._in_title = False
        self._in_author = False
        self._buf = []

    def handle_starttag(self, tag, attrs):
        attr = {key: value or '' for key, value in attrs}
        classes = attr.get('class', '')
        if tag == 'div' and 'gr_custom_each_container' in classes:
            if self._current and self._current.get('title'):
                self.books.append(self._current)
            self._current = {'title': '', 'author': '', 'book_id': '', 'review_id': ''}
            self._in_title = False
            self._in_author = False
            self._buf = []
            return
        if self._current is None:
            return
        if tag == 'div' and 'gr_custom_title_' in classes:
            self._in_title = True
            self._in_author = False
            self._buf = []
        elif tag == 'div' and 'gr_custom_author_' in classes:
            self._in_author = True
            self._in_title = False
            self._buf = []
        if tag == 'a':
            href = attr.get('href', '')
            match = re.search(r'/review/show/(\d+)', href)
            if match and not self._current.get('review_id'):
                self._current['review_id'] = match.group(1)
        if tag == 'img':
            src = attr.get('src', '')
            match = re.search(r'/(\d+)\._[A-Z]+\d+_\.', src)
            if not match:
                match = re.search(r'/books/\d+[a-z]/(\d+)\.', src)
            if match and not self._current.get('book_id'):
                self._current['book_id'] = match.group(1)

    def handle_data(self, data):
        if self._in_title or self._in_author:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if tag != 'div' or self._current is None:
            return
        if self._in_title:
            self._current['title'] = _clean_text(''.join(self._buf))
            self._in_title = False
            self._buf = []
        elif self._in_author:
            author = _clean_text(''.join(self._buf))
            author = re.sub(r'^by\s+', '', author, flags=re.I)
            self._current['author'] = author
            self._in_author = False
            self._buf = []
            if self._current.get('title'):
                self.books.append(self._current)
            self._current = None


def parse_goodreads_widget(text):
    """Parse a custom-widget JavaScript body, or the HTML it embeds.

    Returns a list of ``{title, author, book_id, review_id}``.
    """
    if text is None or not str(text).strip():
        return []
    raw = str(text)
    if 'var widget_code' in raw:
        html_text = _extract_widget_html(raw)
    else:
        html_text = raw
    parser = _WidgetHTMLParser()
    parser.feed(html_text)
    if parser._current and parser._current.get('title'):
        parser.books.append(parser._current)
        parser._current = None
    return [book for book in parser.books if book.get('title')]


def parse_goodreads_shelf_count(profile_html, user_id, shelf):
    """Return the integer count shown on a public profile for ``shelf``.

    The profile markup looks like ``href="/review/list/1?shelf=to-read"``
    followed by the shelf name and ``(871)``. Returns None when that link
    is absent (private profile, renamed shelf, or a page that is not the
    profile).
    """
    if not profile_html:
        return None
    user = str(user_id)
    shelf_re = re.escape(shelf)
    # The count sits in the anchor text, which may include &lrm; and newlines.
    wide = re.compile(
        r'href="(?:https://www\.goodreads\.com)?/review/list/'
        + user
        + r'(?:-[^"?]*)?\?shelf='
        + shelf_re
        + r'(?:&[^"]*)?"[^>]*>((?:[^<]|<[^>]*>){0,200})',
        re.I,
    )
    match = wide.search(profile_html)
    if not match:
        return None
    blob = html.unescape(match.group(1))
    count_match = re.search(r'\(([\d,]+)\)', blob)
    if not count_match:
        return None
    return int(count_match.group(1).replace(',', ''))


def _widget_url(user_id, shelf, sort, order, widget_id, num_books=WIDGET_PAGE_CAP):
    query = urllib.parse.urlencode({
        'shelf': shelf,
        'num_books': min(int(num_books), WIDGET_PAGE_CAP),
        'sort': sort,
        'order': order,
        'show_author': 1,
        'widget_id': widget_id,
    })
    return f'https://www.goodreads.com/review/custom_widget/{user_id}?{query}'


def _rss_url(user_id, shelf, page, per_page=100):
    query = urllib.parse.urlencode({
        'shelf': shelf,
        'page': page,
        'per_page': per_page,
    })
    return f'https://www.goodreads.com/review/list_rss/{user_id}?{query}'


def _profile_url(user_id):
    return f'https://www.goodreads.com/user/show/{user_id}'


GET_ATTEMPTS = 3
GET_BACKOFF_SECONDS = (5, 15)


def _default_get(url, attempts=GET_ATTEMPTS, backoff=GET_BACKOFF_SECONDS, sleep=time.sleep,
                 request=None):
    """GET with retries on read timeouts and connection errors.

    Tries ``attempts`` times, sleeping ``backoff[i]`` (last value repeated)
    between tries. The last error is re-raised so the caller can report that
    Goodreads could not be read.
    """
    if request is None:
        from libby_download import http_get
        def request(url, **kw):
            kw.pop('timeout', None)
            return http_get(url, timeout=(10, 30), deadline_s=90, retries=0, **kw)
    last_exc = None
    for attempt in range(1, attempts + 1):
        try:
            response = request(
                url,
                headers={'User-Agent': USER_AGENT, 'Accept': '*/*'},
                timeout=30,
            )
            return response.status_code, response.text
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            last_exc = exc
            if attempt >= attempts:
                break
            wait = backoff[min(attempt - 1, len(backoff) - 1)] if backoff else 0
            print(f"Goodreads request failed ({exc.__class__.__name__}); retry {attempt}/{attempts - 1} in {wait}s.")
            sleep(wait)
    raise last_exc


def _new_widget_id(counter):
    return f'libby{int(time.time() * 1000)}_{counter}'


def _dedup_key(book):
    review_id = book.get('review_id') or ''
    if review_id:
        return ('review', review_id)
    return (
        'title',
        (book.get('title') or '').lower(),
        (book.get('author') or '').lower(),
    )


def _add_books(books, seen, batch):
    added = 0
    for book in batch:
        key = _dedup_key(book)
        if key in seen:
            continue
        seen.add(key)
        books.append(book)
        added += 1
    return added


def _rss_retired_message(status):
    return (
        f'Goodreads shelf RSS returned HTTP {status}. The official API has been '
        'closed to new keys since 2020, and Goodreads discontinued shelf RSS '
        'feeds in October 2026 (list_rss now 404s, and the shelf HTML redirects '
        'to sign-in). Set GOODREADS_METHOD to "widget" (the default). That reads '
        'the public embeddable shelf widget and needs only a numeric user id. '
        'The profile and the shelf must be public. A signed-in browser scrape '
        'would be required for a private shelf and is not implemented.'
    )


def _fetch_rss(user_id, shelf, get, pause_seconds, max_pages=20):
    books = []
    seen = set()
    last_len = 0
    for page in range(1, max_pages + 1):
        if page > 1 and pause_seconds:
            time.sleep(pause_seconds)
        url = _rss_url(user_id, shelf, page)
        status, text = get(url)
        if status in (404, 410):
            raise GoodreadsFeedError(_rss_retired_message(status))
        if status != 200:
            raise GoodreadsFeedError(f'Goodreads RSS request failed with HTTP {status}.')
        if text.lstrip()[:1] == '<' and '<html' in text[:400].lower():
            raise GoodreadsFeedError(_rss_retired_message(status))
        batch = parse_goodreads_rss(text)
        last_len = len(batch)
        added = _add_books(books, seen, batch)
        if last_len == 0 or added == 0 or last_len < 100:
            break
    return {
        'books': books,
        'shelf_count': None,
        'complete': last_len < 100 or last_len == 0,
        'method': 'rss',
        'requests': page,
    }


def _fetch_widget(user_id, shelf, get, pause_seconds, max_requests):
    print(f"Goodreads: reading public '{shelf}' shelf for user {user_id} via the shelf widget.")
    status, profile_html = get(_profile_url(user_id))
    shelf_count = None
    if status == 200:
        shelf_count = parse_goodreads_shelf_count(profile_html, user_id, shelf)
        if shelf_count is None:
            print(
                f"Goodreads: profile did not list a count for shelf '{shelf}'. "
                "The shelf may be private or renamed. Collecting the first widget windows only."
            )
        else:
            print(f"Goodreads: profile lists {shelf_count} book(s) on '{shelf}'.")
    else:
        print(f"Goodreads: profile page returned HTTP {status}. Continuing with the widget.")

    if shelf_count == 0:
        return {
            'books': [],
            'shelf_count': 0,
            'complete': True,
            'method': 'widget',
            'requests': 1,
        }

    # One response is at most 100 books. A shelf that fits in that window
    # finishes on the first sort; larger shelves walk the other windows.
    plan = [(sort, order) for sort in WIDGET_SORTS for order in ('d', 'a')]

    books = []
    seen = set()
    requests_made = 1  # the profile fetch
    last_batch_len = 0
    hit_budget = False
    stagnant_random = 0

    def pull(sort, order):
        nonlocal requests_made, last_batch_len, hit_budget
        if requests_made >= max_requests + 1:
            hit_budget = True
            return 0
        if pause_seconds and requests_made:
            time.sleep(pause_seconds)
        widget_id = _new_widget_id(requests_made)
        url = _widget_url(user_id, shelf, sort, order, widget_id)
        status_code, body = get(url)
        requests_made += 1
        if status_code in (404, 410):
            raise GoodreadsFeedError(
                'Goodreads shelf widget returned HTTP '
                f'{status_code}. The widget endpoint may have been removed, '
                'or this user id does not exist.'
            )
        if status_code != 200:
            raise GoodreadsFeedError(
                f'Goodreads shelf widget request failed with HTTP {status_code}.'
            )
        if 'var widget_code' not in body:
            head = body[:400].lower()
            if 'sign in' in head or 'sign_in' in head:
                raise GoodreadsFeedError(
                    'Goodreads asked for a sign-in instead of the shelf widget. '
                    'The profile or shelf is probably private. The widget only '
                    'works for a public profile and a public shelf.'
                )
            raise GoodreadsFeedError(
                'Goodreads response was not a shelf widget (no widget_code).'
            )
        batch = parse_goodreads_widget(body)
        last_batch_len = len(batch)
        return _add_books(books, seen, batch)

    for sort, order in plan:
        if shelf_count is not None and len(books) >= shelf_count:
            break
        if requests_made >= max_requests + 1:
            hit_budget = True
            break
        pull(sort, order)
        if shelf_count is None and last_batch_len < WIDGET_PAGE_CAP:
            break

    random_rounds = 0
    while (
        shelf_count is not None
        and len(books) < shelf_count
        and requests_made < max_requests + 1
        and random_rounds < WIDGET_MAX_RANDOM
        and stagnant_random < 2
    ):
        added = pull('random', 'd')
        random_rounds += 1
        if added == 0:
            stagnant_random += 1
        else:
            stagnant_random = 0

    if requests_made >= max_requests + 1 and (
        shelf_count is None or len(books) < shelf_count
    ):
        hit_budget = True

    if shelf_count is not None:
        complete = len(books) >= shelf_count
    elif hit_budget:
        complete = False
    else:
        complete = last_batch_len < WIDGET_PAGE_CAP

    if shelf_count is not None and not complete:
        print(
            f"Goodreads: collected {len(books)} of {shelf_count} '{shelf}' titles "
            f"in {requests_made} request(s). The harvest is incomplete; rerun to continue."
        )
    else:
        print(f"Goodreads: collected {len(books)} '{shelf}' title(s).")

    return {
        'books': books,
        'shelf_count': shelf_count,
        'complete': complete,
        'method': 'widget',
        'requests': requests_made,
    }


def fetch_goodreads_shelf(user_id, shelf=DEFAULT_SHELF, method=DEFAULT_METHOD,
                          get=None, pause_seconds=WIDGET_PAUSE_SECONDS,
                          max_requests=WIDGET_MAX_REQUESTS):
    """Fetch a public Goodreads shelf.

    ``get`` is ``callable(url) -> (status_code, text)``. Tests inject it.
    The default client is ``requests`` with a one-second pause between
    widget calls. Returns a dict: books, shelf_count, complete, method, requests.
    """
    user_id = normalize_goodreads_user_id(user_id)
    shelf = (shelf or DEFAULT_SHELF).strip() or DEFAULT_SHELF
    method = (method or DEFAULT_METHOD).strip().lower()
    getter = get or _default_get
    if method == 'rss':
        return _fetch_rss(user_id, shelf, getter, pause_seconds)
    if method != 'widget':
        raise GoodreadsFeedError(
            f"GOODREADS_METHOD={method!r} is not supported. Use 'widget' "
            "(public shelf widget; default) or 'rss' (retired feed)."
        )
    return _fetch_widget(
        user_id, shelf, getter, pause_seconds, max_requests=max_requests,
    )


def fetch_want_to_read(config, get=None, pause_seconds=WIDGET_PAUSE_SECONDS,
                       max_requests=WIDGET_MAX_REQUESTS):
    """Fetch the shelf named by a libby config dict (default shelf ``to-read``)."""
    settings = goodreads_settings_from_config(config)
    if not settings['user_id']:
        raise GoodreadsFeedError(
            'GOODREADS_USER_ID is not set in libby_config.json. Use the numeric id '
            'from your public profile URL (goodreads.com/user/show/NUMERIC_ID). '
            'The shelf must be public. No Goodreads password is stored.'
        )
    return fetch_goodreads_shelf(
        settings['user_id'],
        shelf=settings['shelf'],
        method=settings['method'],
        get=get,
        pause_seconds=pause_seconds,
        max_requests=max_requests,
    )


def cmd_list_goodreads(config, fetch=None):
    """Load a configured shelf. Returns ``(text, exit_code)``.

    Exit codes: 0 complete, 3 unreadable, 4 incomplete harvest.
    """
    fetch = fetch or fetch_want_to_read
    try:
        result = fetch(config)
    except GoodreadsFeedError as exc:
        return str(exc), 3
    return format_shelf_report(result)


def format_shelf_report(result):
    """Plain-text listing and an exit code: 0 complete, 4 incomplete."""
    books = result.get('books') or []
    method = result.get('method') or DEFAULT_METHOD
    shelf_count = result.get('shelf_count')
    complete = bool(result.get('complete'))
    lines = []
    note = '' if complete else ' (incomplete harvest — rerun to pick up the rest)'
    lines.append(f"Goodreads {method} shelf: {len(books)} title(s){note}")
    if shelf_count is not None:
        lines.append(f"Profile shelf count: {shelf_count}")
    for index, book in enumerate(books, 1):
        author = book.get('author') or ''
        suffix = f' — {author}' if author else ''
        lines.append(f"{index}. {book.get('title', '')}{suffix}")
    return '\n'.join(lines), (0 if complete else 4)
