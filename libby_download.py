import sys

if sys.version_info < (3, 10):
    sys.exit('This tool needs Python 3.10 or newer (this is Python %d.%d). Install a newer Python and '
             'recreate the virtualenv.' % sys.version_info[:2])

import atexit
import contextlib
import fcntl
import functools
import os
import re
import shutil
import signal
import time
import urllib.parse
import base64
import argparse
import requests
import json # Import the json library for config file handling
import threading # Import threading for the lock
import libby_ledger as led
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError
from playwright_stealth import Stealth # Import the stealth library

class DryRunViolation(RuntimeError):
    """A step that changes the Libby account (or downloads a book) was reached during --dry-run."""


def mutates_account(what):
    """Decorator: the function changes Libby or downloads files, so --dry-run must never reach it."""
    def decorate(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            if led.is_read_only():
                raise DryRunViolation(f"--dry-run must not {what}")
            return func(*args, **kwargs)
        return wrapper
    return decorate


def install_termination_handlers():
    """Turn SIGTERM and SIGHUP into a normal exit so the browser, Xvfb and book claims are cleaned up."""
    def _terminate(signum, _frame):
        raise SystemExit(128 + signum)
    for name in ('SIGTERM', 'SIGHUP'):
        try:
            signal.signal(getattr(signal, name), _terminate)
        except (ValueError, OSError, AttributeError):
            pass  # not the main thread, or not available here


# --- Which browser drives Libby ---
# BROWSER_CHANNEL in libby_config.json (or LIBBY_BROWSER_CHANNEL in the environment):
#   auto (default)  Google Chrome when it is installed, otherwise Playwright's bundled Chromium
#   chrome          Google Chrome only (also: chrome-beta, msedge, and the other Playwright channels)
#   chromium        Playwright's bundled Chromium only
CHROME_PATHS = ('/opt/google/chrome/chrome', '/usr/bin/google-chrome', '/usr/bin/google-chrome-stable',
                '/usr/local/bin/google-chrome')


def chrome_installed(exists=os.path.exists, which=shutil.which):
    return any(exists(path) for path in CHROME_PATHS) or any(which(name) for name in ('google-chrome', 'google-chrome-stable'))


def browser_channel_setting(cfg=None, environ=None):
    environ = os.environ if environ is None else environ
    raw = environ.get('LIBBY_BROWSER_CHANNEL') or (cfg or {}).get('BROWSER_CHANNEL') or 'auto'
    return str(raw).strip().lower() or 'auto'


def resolve_browser_channel(cfg=None, environ=None, installed=None):
    """(channel, label): channel is None for Playwright's bundled Chromium."""
    setting = browser_channel_setting(cfg, environ)
    if setting == 'auto':
        if (installed or chrome_installed)():
            return 'chrome', 'Google Chrome'
        return None, "Playwright's bundled Chromium (Google Chrome is not installed)"
    if setting in ('chromium', 'bundled', 'playwright'):
        return None, "Playwright's bundled Chromium"
    return setting, f'browser channel {setting}'


def browser_launch_help(channel, error_text=''):
    """Plain-language next step for a browser that would not start, or ''."""
    text = (error_text or '').lower()
    if 'xserver' in text or 'missing x server' in text or '$display' in text:
        return ("The browser needs a screen. --sync starts a private Xvfb by itself when DISPLAY is not set "
                "(install the xvfb package: sudo apt install xvfb). For the other modes set DISPLAY, or use "
                "--private-display.")
    if "executable doesn't exist" in text or 'is not found' in text or 'distribution' in text \
            or 'not installed' in text or 'no such file' in text:
        if channel and channel != 'chrome':
            return (f"The browser channel '{channel}' is not installed. Install it with: "
                    f"python -m playwright install --with-deps {channel}\n"
                    "Or use Google Chrome (BROWSER_CHANNEL chrome) or Playwright's Chromium "
                    "(BROWSER_CHANNEL chromium; python -m playwright install --with-deps chromium).")
        if channel:
            return (f"The browser '{channel}' is not installed. Install Google Chrome, then run again:\n"
                    "  python -m playwright install --with-deps chrome\n"
                    "  (Debian/Ubuntu alternative: wget https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb"
                    " && sudo apt install ./google-chrome-stable_current_amd64.deb)\n"
                    "Or use Playwright's Chromium instead: python -m playwright install --with-deps chromium, "
                    'then set "BROWSER_CHANNEL": "chromium" in libby_config.json (or LIBBY_BROWSER_CHANNEL=chromium).')
        return ("Playwright's Chromium is not installed. Run: python -m playwright install --with-deps chromium\n"
                "(or install Google Chrome and set BROWSER_CHANNEL to chrome).")
    return ''


def launch_browser(p, headless=False, extra_args=(), cfg=None):
    """Start the browser on the chosen channel. Prints what to do when it cannot start."""
    channel, label = resolve_browser_channel(config if cfg is None else cfg)
    options = {
        'headless': bool(headless),
        'args': ["--no-sandbox", "--disable-setuid-sandbox"] + list(extra_args or ()),
    }
    if channel:
        options['channel'] = channel
    print(f"Browser: {label}.")
    try:
        return p.chromium.launch(**options)
    except Exception as exc:
        hint = browser_launch_help(channel, str(exc))
        if hint:
            print(hint)
        raise


def prepare_sync_display(environ=None, x_reachable=None, free=None):
    """A screen for automatic mode. Returns a DisplayHandle to close later, or None.

    A DISPLAY that answers is used as it is (the loop and the systemd unit set one). With none, or one that
    does not answer, a private Xvfb is started on the first free display from :67 (never :66).
    """
    environ = os.environ if environ is None else environ
    reachable = x_reachable or x_display_reachable
    shown = environ.get('DISPLAY') or ''
    if shown and reachable(shown):
        return None
    why = f'DISPLAY={shown} is not reachable' if shown else 'no DISPLAY is set'
    plan = DisplayPlan('private', (free or free_private_display)(), reason=f'{why}, so a private screen is used')
    handle = apply_display_plan(plan)
    print(plan.describe())
    return handle



def share_entrypoint_module(entrypoint=None):
    """Publish the running script as ``libby_download`` so config is not split.

    ``python libby_download.py`` executes this file as ``__main__``. A later
    ``import libby_download`` (from libby_sync) would otherwise load a second
    module whose ``config`` global is still empty. Returns the module that
    should own ``config``.
    """
    entry = entrypoint if entrypoint is not None else sys.modules.get('__main__')
    if entry is None:
        return sys.modules.get('libby_download')
    main_file = getattr(entry, '__file__', None) or ''
    if os.path.basename(os.path.realpath(main_file)) != 'libby_download.py':
        return sys.modules.get('libby_download') or entry
    sys.modules['libby_download'] = entry
    return entry


if __name__ == '__main__':
    share_entrypoint_module()

# --- Configuration File Path ---
CONFIG_FILE = 'libby_config.json'
RUN_LOG_FILE = 'libby_run.log'
DRY_RUN_LOG_FILE = 'libby_dry_run.log'


class _Tee:
    """Mirror writes to several streams. Used to copy all console output into a
    log file, because diagnostic lines scroll out of the terminal buffer long
    before a run finishes."""
    def __init__(self, *streams):
        self._streams = streams

    def write(self, data):
        for s in self._streams:
            s.write(data)
            s.flush()

    def flush(self):
        for s in self._streams:
            s.flush()


_log_file = None  # Set in __main__; target for log_only()


def log_only(msg):
    """Write a line to the run log file only, skipping the console. For noisy
    diagnostics (e.g. unmatched-CDN-request spam) that clog the printout but
    are still useful when digging through a run afterwards."""
    if _log_file:
        try:
            _log_file.write(redact_urls(msg) + "\n")
            _log_file.flush()
        except Exception:
            pass


# --- HTTP with timeouts ---------------------------------------------------------
# requests' timeout is per socket operation. When the box was suspended at
# ~21:20 ET on 2026-12-10 and restored at ~22:07, the Part 15 download sat in
# the TLS handshake of a dead connection for the whole time, with its 60s
# timeout never firing. So every call also has a wall-clock limit, enforced
# from a helper thread that shuts the connection's socket down.
HTTP_TIMEOUT = (15, 60)  # (connect, read) seconds


class HttpDeadlineExceeded(requests.exceptions.Timeout):
    """The whole request took longer than its wall-clock limit."""


def _shutdown_response_socket(response):
    """Best effort: unblock a thread stuck reading or handshaking on this response."""
    import socket as _socket
    candidates = []
    raw = getattr(response, 'raw', None)
    for obj in (raw, getattr(raw, '_fp', None), getattr(getattr(raw, '_fp', None), 'fp', None)):
        sock = getattr(obj, '_sock', None) or getattr(obj, 'sock', None)
        if sock is not None:
            candidates.append(sock)
    conn = getattr(raw, '_connection', None)
    if getattr(conn, 'sock', None) is not None:
        candidates.append(conn.sock)
    for sock in candidates:
        try:
            sock.shutdown(_socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            sock.close()
        except Exception:
            pass
    return bool(candidates)


def http_get(url, deadline_s=300, retries=2, retry_wait_s=3, **kwargs):
    """requests.get with (connect, read) timeouts, a wall-clock deadline, and retries.

    Returns a response whose body has been read. Raises the last
    requests exception when every attempt fails.
    """
    kwargs.setdefault('timeout', HTTP_TIMEOUT)
    last_error = None
    for attempt in range(1, retries + 2):
        holder = {}
        done = threading.Event()

        def worker():
            try:
                response = requests.get(url, stream=True, **kwargs)
                holder['response'] = response
                response.content  # read the body here, under the deadline
                holder['ok'] = True
            except Exception as exc:  # reported by the caller thread
                holder['error'] = exc
            finally:
                done.set()

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        if not done.wait(deadline_s):
            _shutdown_response_socket(holder.get('response'))
            done.wait(2)
            last_error = HttpDeadlineExceeded(
                f'request exceeded its {deadline_s}s wall-clock limit')
        elif 'error' in holder:
            last_error = holder['error']
            if not isinstance(last_error, (requests.exceptions.Timeout,
                                           requests.exceptions.ConnectionError,
                                           requests.exceptions.ChunkedEncodingError)):
                raise last_error
        else:
            return holder['response']
        if attempt <= retries:
            print(f"  HTTP attempt {attempt} failed ({type(last_error).__name__}: {last_error}); retrying...")
            time.sleep(retry_wait_s)
    raise last_error

# --- Testing Configuration ---

# Playwright action/navigation timeout. Raise this on slow connections; short
# intentional probe timeouts (chapter buttons, optional Next) stay hardcoded.
PLAYWRIGHT_TIMEOUT_MS = 15000

# --- Global Variables for Tracking Download Progress ---
downloaded_parts = set()
found_parts = set()  # Parts detected as soon as Libby triggers (updates before download completes)
max_part_number_found = 0
active_downloads_lock = threading.Lock()
active_downloads_count = 0
_latest_libby_part_number_trigger = None # Global variable to store the last part number seen in a Libby URL
_libby_url_template = None # Captured from first part trigger, used to construct URLs for missing parts
_signed_spine_urls = {} # spine_index -> full signed Libby URL, captured from openbook data
_sniffed_spine_urls = {} # part -> signed URL read from the player's manifest/JS responses
_last_seen_part = 0 # Most recent part number triggered by Libby, in or out of order (used for gap detection)
max_part_number_seen = 0 # Highest part number seen in ANY trigger, even out-of-order/unaccepted ones
_trigger_seq = 0 # Bumped on every part trigger; lets seek probes wait for a FRESH trigger instead of reading stale state
# The request handler ignores everything until this is True. It's flipped on only once
# we've reached the rewind step, so the player's initial auto-load (its resume position
# plus manifest requests, whose part numbers can mismatch the audio actually served)
# can't mis-pair a wrong-part CDN download onto Part 1.
downloads_enabled = False


def next_expected_part():
    """The next part we should accept: the smallest part number (from 1) not yet recorded.

    Parts are only recorded in strict ascending order, so this is always one past the
    contiguous run we've collected so far."""
    expected = 1
    while expected in found_parts:
        expected += 1
    return expected


def reset_download_state():
    """Clear per-book download tracking so the next audiobook starts fresh."""
    global downloaded_parts, found_parts, max_part_number_found
    global active_downloads_count, _latest_libby_part_number_trigger
    global _libby_url_template, _signed_spine_urls, _last_seen_part
    global max_part_number_seen, _trigger_seq, downloads_enabled, _sniffed_spine_urls

    downloaded_parts = set()
    found_parts = set()
    max_part_number_found = 0
    active_downloads_count = 0
    _latest_libby_part_number_trigger = None
    _libby_url_template = None
    _signed_spine_urls = {}
    _sniffed_spine_urls = {}
    _last_seen_part = 0
    max_part_number_seen = 0
    _trigger_seq = 0
    downloads_enabled = False


def title_already_downloaded(title, downloaded_titles):
    """True when title matches any title downloaded earlier in this session."""
    return any(title_matches(title, done) for done in downloaded_titles)


def close_audiobook_player(page):
    """Leave the listen.libbyapp.com player via its Back / Close Audiobook control."""
    try:
        player = page.frame_locator('iframe[src*="listen.libbyapp.com"]')
        back_btn = player.locator('button.client-back-button')
        if back_btn.count() == 0 or not back_btn.first.is_visible():
            return False
        print("Closing audiobook player...")
        back_btn.first.click(timeout=PLAYWRIGHT_TIMEOUT_MS)
        try:
            page.wait_for_load_state('networkidle', timeout=PLAYWRIGHT_TIMEOUT_MS)
        except PlaywrightTimeoutError:
            pass
        time.sleep(2)
        return True
    except Exception as e:
        print(f"Could not close audiobook player: {e}")
        return False


def mask_card_number(card):
    """Last 4 characters only. The rest of the card number is never logged."""
    raw = re.sub(r'\s+', '', str(card or ''))
    if len(raw) < 4:
        return '****'
    return '****' + raw[-4:]


def format_card_entry_log(card):
    return f"Entering library card number: {mask_card_number(card)}"


def format_pin_entry_log():
    """Do not reveal the PIN or how long it is."""
    return "PIN: set"


def shelf_is_ready_from_signals(tile_count=0, has_tile_list=False, visible_text=''):
    """True when the shelf UI is up, including a shelf with zero loans and holds.

    A tile is sufficient but not required. The list container, a Loans/Holds
    count (including 0), or an empty-state phrase also counts.
    """
    try:
        if int(tile_count or 0) > 0:
            return True
    except (TypeError, ValueError):
        pass
    if has_tile_list:
        return True
    text = re.sub(r'\s+', ' ', str(visible_text or '')).strip()
    if not text:
        return False
    if re.search(r'\bLoans\s+\d+\b', text, re.I):
        return True
    if re.search(r'\bHolds\s+\d+\b', text, re.I):
        return True
    lowered = text.lower()
    for phrase in (
        'your shelf is empty',
        'shelf is empty',
        'no loans',
        'no holds',
        'nothing on your shelf',
    ):
        if phrase in lowered:
            return True
    return False


def _locator_is_visible(page, selector):
    try:
        loc = page.locator(selector)
        if loc.count() == 0:
            return False
        return bool(loc.first.is_visible())
    except Exception:
        return False


def read_shelf_signals(page):
    """Read shelf-ready signals from the live page. Does not require a tile."""
    has_tile_list = _locator_is_visible(page, '.title-list-tiles')
    tile_count = 0
    try:
        if has_tile_list:
            tile_count = page.locator('.title-list-tiles .title-tile').count()
    except Exception:
        tile_count = 0
    if shelf_is_ready_from_signals(tile_count=tile_count, has_tile_list=has_tile_list):
        return True
    # Container missing: an empty shelf can be only a Loans 0 / Holds 0 header.
    visible = ''
    try:
        visible = page.locator('body').inner_text(timeout=1000)
    except Exception:
        visible = ''
    return shelf_is_ready_from_signals(
        tile_count=tile_count, has_tile_list=has_tile_list, visible_text=visible,
    )


def wait_for_shelf_ready(page, timeout_ms=None):
    """Wait until the shelf is showing, even when it has no loan or hold tiles."""
    timeout_ms = PLAYWRIGHT_TIMEOUT_MS if timeout_ms is None else timeout_ms
    deadline = time.time() + (timeout_ms / 1000.0)
    while True:
        if read_shelf_signals(page):
            return True
        if time.time() >= deadline:
            return False
        time.sleep(0.4)


SHELF_EXIT_LINK_SELECTORS = (
    'button:text-is("Go To Shelf")',
    'a:text-is("Go To Shelf")',
    'button:text-is("Keep Browsing")',
    'a:text-is("Keep Browsing")',
)


def _open_shelf_once(page):
    """Get to the shelf by whichever route is available. Returns the route used.

    1. The footer Shelf tab, when it is on screen.
    2. "Go To Shelf" / "Keep Browsing" on a hold or borrow confirmation screen,
       which has no footer.
    3. The direct URL, library-scoped when the library key is known.
    """
    footer = page.locator('#footer-nav-shelf')
    try:
        if footer.count() and footer.first.is_visible():
            footer.first.click(timeout=min(PLAYWRIGHT_TIMEOUT_MS, 8000))
            return 'footer'
    except Exception:
        pass
    clicked = _click_first_visible_selector(page, SHELF_EXIT_LINK_SELECTORS)
    if clicked:
        return 'exit-link'
    key = ''
    try:
        key = current_library_key() or ''
    except Exception:
        key = ''
    url = f'https://libbyapp.com/shelf/{key}' if key else 'https://libbyapp.com/shelf'
    print(f"  No Shelf tab on this screen. Opening {url}")
    page.goto(url, wait_until='domcontentloaded', timeout=PLAYWRIGHT_TIMEOUT_MS)
    return 'url'


def navigate_to_shelf(page, screenshot_dir=None):
    """Leave the player if open, then open the shelf.

    Works from the shelf, the player, and the footer-less hold / borrow
    confirmation screens. An empty shelf (no loans and no holds) is success.
    Search, borrow, and hold do not wait on shelf tiles; they run after this returns.
    """
    print("Returning to shelf...")
    try:
        # Footer nav is behind the player iframe and not clickable until Back is pressed.
        close_audiobook_player(page)
        route = _open_shelf_once(page)
        try:
            page.wait_for_load_state('networkidle', timeout=PLAYWRIGHT_TIMEOUT_MS)
        except PlaywrightTimeoutError:
            pass
        time.sleep(2)
        # Debug shots stay in ./debug even if a caller passes the audiobooks root.
        save_debug_screenshot(page, "14_on_shelf_page.png")
        ready = wait_for_shelf_ready(page)
        if not ready and route != 'url':
            # The click may have landed on a confirmation screen that is not
            # the shelf yet. Go straight to the URL once.
            print("  Shelf not showing after the click. Opening the shelf URL.")
            key = current_library_key() or ''
            page.goto(
                f'https://libbyapp.com/shelf/{key}' if key else 'https://libbyapp.com/shelf',
                wait_until='domcontentloaded', timeout=PLAYWRIGHT_TIMEOUT_MS,
            )
            time.sleep(2)
            ready = wait_for_shelf_ready(page)
        if not ready:
            print("Error: Could not return to the shelf.")
            save_snapshot(page, "shelf_return_failed")
            return False
        return True
    except PlaywrightTimeoutError:
        print("Error: Could not return to the shelf.")
        save_snapshot(page, "shelf_return_failed")
        return False
    except Exception as e:
        print(f"Error returning to shelf: {e}")
        save_snapshot(page, "shelf_return_failed")
        return False


# --- Debug output (issue #4) ---------------------------------------------------
# Page snapshots (snapshots/*.png, *.html), the numbered diagnostic screenshots
# (debug/*.png) and the verbose per-part / per-iteration lines are written only
# when LIBBY_DEBUG is set to 1/true/yes/on. Off by default.
DEBUG_ENV = 'LIBBY_DEBUG'


def debug_enabled(environ=None):
    environ = os.environ if environ is None else environ
    return str(environ.get(DEBUG_ENV, '') or '').strip().lower() in ('1', 'true', 'yes', 'on')


def debug_print(msg):
    """Print a verbose diagnostic line, only when LIBBY_DEBUG is on."""
    if debug_enabled():
        print(msg)


_URL_IN_TEXT = re.compile(r'https?://[^\s\'"<>]+')


def redact_urls(text):
    """Replace URLs in text with <url>. Signed CDN and spine URLs carry tokens,
    and error messages from requests or Playwright often quote the URL."""
    return _URL_IN_TEXT.sub('<url>', str(text))


SNAPSHOT_DIR = 'snapshots'
# Numbered Playwright screenshots (01_initial_load.png and the rest) go here,
# never into the audiobooks root that ShareSync mirrors.
DEBUG_SCREENSHOT_DIR = 'debug'


def debug_screenshot_path(filename):
    """Path for a diagnostic screenshot. Always under ./debug."""
    return os.path.join(DEBUG_SCREENSHOT_DIR, os.path.basename(str(filename or 'screenshot.png')))


# --- Secrets on screen -------------------------------------------------------
# Libby prints the full library card number on the borrow / hold / partner
# "Checking" screens and in the card field during sign-in. Screenshots of those
# screens are skipped and saved HTML has the number masked to ****1234.

def _card_secrets(cfg=None):
    cfg = config if cfg is None else cfg
    card = str((cfg or {}).get('LIBRARY_CARD_NUMBER') or '').strip() if isinstance(cfg, dict) else ''
    return [card] if len(card) >= 4 else []


def mask_secrets_in_text(text, cfg=None):
    """Replace the card number with ****<last4>. Other text is unchanged."""
    if not text:
        return text
    for card in _card_secrets(cfg):
        text = text.replace(card, mask_card_number(card))
        spaced = ' '.join(card[i:i + 4] for i in range(0, len(card), 4))
        if spaced != card:
            text = text.replace(spaced, mask_card_number(card))
    return text


def text_shows_card_number(text, cfg=None):
    if not text:
        return False
    for card in _card_secrets(cfg):
        if card in text:
            return True
        spaced = ' '.join(card[i:i + 4] for i in range(0, len(card), 4))
        if spaced in text:
            return True
    return False


_INPUT_VALUES_JS = """() => Array.from(document.querySelectorAll('input, textarea')).map(
    el => ({type: (el.type || '').toLowerCase(), value: el.value || ''}))"""


def page_shows_secret(page, html=None, cfg=None):
    """True when the page (or a frame) shows the card number or a filled PIN field.

    Fails closed: if the page cannot be read, it is treated as showing a secret
    so no screenshot is written.
    """
    try:
        if html is None:
            html = page.content()
        if text_shows_card_number(html, cfg):
            return True
        frames = list(getattr(page, 'frames', []) or [])
        targets = frames if frames else [page]
        for target in targets:
            try:
                values = target.evaluate(_INPUT_VALUES_JS) or []
            except Exception:
                continue
            for item in values:
                value = str(item.get('value') or '')
                if not value:
                    continue
                if item.get('type') == 'password':
                    return True
                if text_shows_card_number(value, cfg) or text_shows_card_number(re.sub(r'\D', '', value), cfg):
                    return True
        return False
    except Exception:
        return True


def save_debug_screenshot(page, filename):
    """Write a diagnostic screenshot under ./debug, not the audiobooks folder.

    Skipped when the screen shows the library card number or a filled PIN.
    Off unless LIBBY_DEBUG is set.
    """
    if not debug_enabled():
        return ''
    try:
        if page_shows_secret(page):
            print(f"  [debug] screenshot {filename} skipped: the screen shows the library card or PIN.")
            return ''
        os.makedirs(DEBUG_SCREENSHOT_DIR, exist_ok=True)
        path = debug_screenshot_path(filename)
        page.screenshot(path=path)
        return path
    except Exception as e:
        print(f"  [debug] screenshot failed for {filename}: {e}")
        return ''


def save_snapshot(page, name):
    """Save a full-page screenshot plus the page's and player iframe's HTML under
    snapshots/, so element structure at each screen can be inspected offline.

    The HTML always has the card number masked. The PNG is skipped when the
    screen shows the card number or a filled PIN field.
    Off unless LIBBY_DEBUG is set (issue #4).
    """
    if not debug_enabled():
        return
    try:
        os.makedirs(SNAPSHOT_DIR, exist_ok=True)
        base = os.path.join(SNAPSHOT_DIR, f"{time.strftime('%Y%m%d-%H%M%S')}_{name}")
        html = page.content()
        secret = page_shows_secret(page, html=html)
        if not secret:
            page.screenshot(path=f"{base}.png", full_page=True)
        with open(f"{base}.html", 'w') as f:
            f.write(mask_secrets_in_text(html))
        for frame in page.frames:
            if 'listen.libbyapp.com' in frame.url:
                with open(f"{base}_player_iframe.html", 'w') as f:
                    f.write(mask_secrets_in_text(frame.content()))
                break
        if secret:
            print(f"  [snapshot] saved {base}.html (card masked; screenshot skipped because the screen shows the card)")
        else:
            print(f"  [snapshot] saved {base}.(png|html)")
    except Exception as e:
        print(f"  [snapshot] failed for {name}: {e}")


# --- Browser health ------------------------------------------------------------
CLOSED_TARGET_MARKERS = (
    'target page, context or browser has been closed',
    'browser has been closed',
    'target closed',
    'browser closed',
    'connection closed',
    'has been disconnected',
)
# Exit code for a pass that stopped because Chrome could not be relaunched.
# run_live.sh retries anything other than 0/1 after 10 minutes.
EXIT_BROWSER_FAILED = 4


class LibbySignInError(RuntimeError):
    """The sign-in walk did not reach the shelf."""


def is_closed_target_error(exc):
    text = str(exc or '').lower()
    return any(marker in text for marker in CLOSED_TARGET_MARKERS)


def page_is_alive(page):
    """False when the page, its context, or the browser is gone."""
    if page is None:
        return False
    try:
        if page.is_closed():
            return False
    except Exception as exc:
        return not is_closed_target_error(exc)
    try:
        browser = page.context.browser
        if browser is not None and not browser.is_connected():
            return False
    except Exception as exc:
        if is_closed_target_error(exc):
            return False
    try:
        page.evaluate('1')
    except Exception as exc:
        # A navigation in flight also throws here; only a closed target counts.
        if is_closed_target_error(exc):
            return False
    return True


class BrowserSession:
    """Owns the Chrome instance for a sync pass and can relaunch it.

    ``launcher`` returns ``(browser, page)`` for a signed-in shelf page.
    """

    def __init__(self, launcher, max_attempts=3, max_relaunches=8, backoff_s=(15, 60), sleep=time.sleep):
        self.launcher = launcher
        self.max_attempts = max_attempts
        self.max_relaunches = max_relaunches
        self.backoff_s = tuple(backoff_s)
        self.sleep = sleep
        self.browser = None
        self.page = None
        self.relaunches = 0
        self.gave_up = False

    def start(self):
        self.browser, self.page = self.launcher()
        return self.page

    def alive(self):
        return page_is_alive(self.page)

    def _close_quietly(self):
        browser, self.browser, self.page = self.browser, None, None
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass

    def close(self):
        self._close_quietly()

    def relaunch(self):
        """Replace a dead browser. Returns True with a new signed-in page.

        Tries ``max_attempts`` times in a row. After ``max_relaunches`` in one
        pass, or when every attempt fails, sets ``gave_up`` and returns False.
        """
        if self.relaunches >= self.max_relaunches:
            print(f"  Browser relaunch limit reached ({self.max_relaunches} this pass); stopping the pass.")
            self.gave_up = True
            return False
        self._close_quietly()
        for attempt in range(1, self.max_attempts + 1):
            try:
                print(f"  Relaunching Chrome and signing in again (attempt {attempt}/{self.max_attempts})...")
                self.start()
                self.relaunches += 1
                print("  Browser relaunched and signed in.")
                return True
            except Exception as exc:
                print(f"  Relaunch attempt {attempt} failed: {mask_secrets_in_text(str(exc))}")
                self._close_quietly()
                if attempt < self.max_attempts:
                    delay = self.backoff_s[min(attempt - 1, len(self.backoff_s) - 1)] if self.backoff_s else 0
                    if delay:
                        self.sleep(delay)
        self.gave_up = True
        print("  Chrome could not be relaunched; stopping the pass early.")
        return False


# --- Signed part URLs from the player's own traffic -------------------------------
_SPINE_URL_RE = re.compile(
    r'([^"\'\s\\<>()]*?Part(\d+)\.mp3\?cmpt=[A-Za-z0-9+/=%_-]+--[a-f0-9]+)',
    re.IGNORECASE,
)


def extract_spine_urls(text, base_url=''):
    """{part_number: absolute signed URL} for every PartNN.mp3?cmpt=… in text."""
    found = {}
    for match in _SPINE_URL_RE.finditer(text or ''):
        raw = match.group(1).replace('\\/', '/')
        try:
            part = int(match.group(2))
        except ValueError:
            continue
        url = urllib.parse.urljoin(base_url, raw) if base_url else raw
        if url.startswith('http') and part not in found:
            found[part] = url
    return found


def capture_spine_urls_from_response(response):
    """Remember signed part URLs listed in the player's manifest/JS responses."""
    try:
        url = response.url
        if 'listen.libbyapp.com' not in url or '.mp3' in url.lower():
            return
        ctype = (response.headers.get('content-type') or '').lower()
        if not any(kind in ctype for kind in ('json', 'javascript', 'html', 'text')):
            return
        text = response.text()
        if 'cmpt=' not in text:
            return
        found = extract_spine_urls(text[:8_000_000], base_url=url)
        if found:
            with active_downloads_lock:
                for part, signed in found.items():
                    _sniffed_spine_urls.setdefault(part, signed)
    except Exception:
        return


# The Libby player's scrubber is the "seekometer": a horizontal tape that spans
# the ENTIRE book, time-linear at 2px per second of audio. Its CSS transform
# (translate3d(-<px>, 0, 0)) is the playhead position, and dragging the tape
# left/right seeks. See snapshots/*_player_iframe.html for the captured DOM.
TAPE_PX_PER_SEC = 2.0
# At the last chapter Libby relabels Previous/Next to these; match both.
PREV_CHAPTER_SELECTOR = 'button[aria-label*="Previous Chapter"], button[aria-label*="Start Of Chapter"]'
ADVANCE_15_SELECTOR = 'button[aria-label*="Advance 15 seconds"], button.mini-player-jump-ahead'
REWIND_15_SELECTOR = 'button[aria-label*="Rewind 15 seconds"], button.mini-player-jump-behind'
# Tape-search snaps with ~30s tolerance and will skip a part shorter than that.
# Sequential 15s steps are more reliable for short end-matter gaps.
SMALL_GAP_PX = 5 * 60 * TAPE_PX_PER_SEC


def tape_position_px(player_frame):
    """Current playhead position on the seekometer tape in px, or None."""
    try:
        tape = player_frame.locator('.seekometer-tape').first
        transform = tape.evaluate("el => window.getComputedStyle(el).transform")
        m = re.search(r'matrix\(([^)]+)\)', transform or '')
        if not m:
            return None
        tx = float(m.group(1).split(',')[4])
        return -tx
    except Exception as e:
        print(f"  [tape-seek] could not read tape position: {e}")
        return None


def seek_tape_to_px(page, player_frame, target_px):
    """Drag the seekometer tape until the playhead sits at target_px.

    Dragging the tape left advances the playhead. One drag gesture can cover at
    most ~one viewport width, so this runs closed-loop: read the tape transform,
    drag up to 80% of the visible tape width, wait for the ease-out transition
    to settle, re-read, repeat. Returns the final position, or None on failure."""
    try:
        clip = player_frame.locator('.seekometer').first
        box = clip.bounding_box()
    except Exception:
        box = None
    if not box or box['width'] < 50:
        return None
    cy = box['y'] + box['height'] / 2
    cur = None
    no_move_count = 0
    for _ in range(60):
        prev = cur
        cur = tape_position_px(player_frame)
        if cur is None:
            return None
        delta = target_px - cur
        # Loose tolerance (~30s of audio): probes are classified by where they
        # actually landed, so pixel precision buys nothing and chasing it makes
        # the loop fight the tape's snap/ease animations.
        if abs(delta) <= 60:
            return cur
        if prev is not None and abs(cur - prev) < 1.0:
            no_move_count += 1
            if no_move_count >= 3:
                print(f"  [tape-seek] tape not responding to drags (stuck at {cur:.0f}px, want {target_px:.0f}px).")
                return None
        else:
            no_move_count = 0
        max_step = box['width'] * 0.8
        step = max(-max_step, min(max_step, delta))
        # Start the gesture offset from center so both ends stay inside the tape.
        sx_start = box['x'] + box['width'] / 2 + step / 2
        sx_end = sx_start - step
        try:
            # Drag slowly and hold still before releasing: a fast flick gives the
            # tape momentum, so it coasts past the target (firing part triggers
            # for positions merely passed over) and never settles where asked.
            page.mouse.move(sx_start, cy)
            page.mouse.down()
            page.mouse.move(sx_end, cy, steps=25)
            time.sleep(0.4)
            page.mouse.up()
        except Exception as e:
            print(f"  [tape-seek] drag gesture failed: {e}")
            return None
        time.sleep(0.8)  # tape has a 500ms ease-out transition
    return cur


def click_first_visible(player_frame, selector, timeout=3000):
    """Click the first visible button matching selector, or raise TimeoutError."""
    loc = player_frame.locator(selector)
    deadline = time.time() + timeout / 1000.0
    last_err = None
    while time.time() < deadline:
        try:
            count = loc.count()
        except Exception as e:
            last_err = e
            time.sleep(0.1)
            continue
        for i in range(count):
            btn = loc.nth(i)
            try:
                if btn.is_visible():
                    btn.click(timeout=timeout)
                    return
            except Exception as e:
                last_err = e
        time.sleep(0.1)
    raise PlaywrightTimeoutError(f"No visible button matching {selector!r} ({last_err})")


def click_prev_chapter(player_frame, timeout=3000):
    """Step back a chapter, including the last-chapter 'Start Of Chapter' label."""
    click_first_visible(player_frame, PREV_CHAPTER_SELECTOR, timeout=timeout)


def _save_downloaded_part_bytes(part_number, body):
    """Write part bytes to disk and mark the part found+downloaded. Returns True on success."""
    global downloaded_parts, found_parts, max_part_number_found
    if not body or len(body) < 1000:
        print(f"  Direct fetch of Part {part_number} returned {0 if not body else len(body)} bytes")
        return False
    stripped = body.lstrip()
    if stripped.startswith(b'<') or stripped.startswith(b'{'):
        print(f"  Direct fetch of Part {part_number} did not return audio")
        return False
    file_name = f"Part_{part_number:02d}.mp3"
    file_path = os.path.join(config['_DOWNLOAD_DIR'], file_name)
    if os.path.exists(file_path) and len(body) < os.path.getsize(file_path):
        print(f"  Skipping {file_name}: already have larger file ({os.path.getsize(file_path)} bytes)")
        with active_downloads_lock:
            downloaded_parts.add(part_number)
            found_parts.add(part_number)
            max_part_number_found = max(max_part_number_found, part_number)
        return True
    with open(file_path, "wb") as f:
        f.write(body)
    with active_downloads_lock:
        downloaded_parts.add(part_number)
        found_parts.add(part_number)
        max_part_number_found = max(max_part_number_found, part_number)
    print(f"  Directly downloaded {file_name} ({len(body)} bytes)")
    return True


def download_part_from_signed_url(page, part_number, signed_url):
    """Save a part by fetching its signed Libby URL.

    Audio().load() is a no-op when the player already buffered that part (the
    usual situation at The End), and the order gate would reject an out-of-order
    re-trigger anyway. Fetch from the player iframe first so we have its
    cookies; fall back to the Playwright request context.
    """
    player_frame_obj = None
    for frame in page.frames:
        if 'listen.libbyapp.com' in frame.url:
            player_frame_obj = frame
            break
    if player_frame_obj:
        try:
            result = player_frame_obj.evaluate(
                """
                async (url) => {
                    const r = await fetch(url);
                    if (!r.ok && r.status !== 206) return {status: r.status};
                    const buf = await r.arrayBuffer();
                    const bytes = new Uint8Array(buf);
                    let binary = '';
                    const chunk = 0x8000;
                    for (let i = 0; i < bytes.length; i += chunk) {
                        binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
                    }
                    return {status: r.status, b64: btoa(binary)};
                }
                """,
                signed_url,
            )
            if result and result.get('b64'):
                return _save_downloaded_part_bytes(part_number, base64.b64decode(result['b64']))
            print(f"  Iframe fetch of Part {part_number} returned HTTP {result.get('status') if result else 'no result'}")
        except Exception as e:
            print(f"  Iframe fetch of Part {part_number} failed: {redact_urls(e)}")
    try:
        response = page.request.get(signed_url, timeout=60000, headers={"Range": "bytes=0-"})
    except Exception as e:
        print(f"  Direct fetch of Part {part_number} failed: {redact_urls(e)}")
        return False
    if response.status not in (200, 206):
        print(f"  Direct fetch of Part {part_number} returned HTTP {response.status}")
        return False
    return _save_downloaded_part_bytes(part_number, response.body())


def fill_gap_with_15s_skips(page, player_frame, landed_part, lo_px=None, skip_budget=200, wait_sec=2):
    """Walk 15s at a time through a skipped-part gap.

    Chapter jumps and tape-search skip tiny parts, especially in the last
    minutes of a book. Sequential 15s steps make the player request each part
    in order. If the playhead is already PAST the missing part (The End /
    Closing), rewind first — advancing from 100% is a no-op.
    """
    target = next_expected_part()
    if target >= landed_part:
        return

    past_gap = (not _last_seen_part) or (_last_seen_part >= target)
    if past_gap:
        restored = False
        if lo_px is not None:
            print(f"  Restoring tape to {lo_px:.0f}px (before Part {target}) before 15s walk.")
            if seek_tape_to_px(page, player_frame, lo_px) is not None:
                time.sleep(wait_sec)
                if _last_seen_part and _last_seen_part < target:
                    restored = True
        if not restored:
            print(f"  Playhead is in Part {_last_seen_part}; rewinding 15s toward Part {target}.")
            for i in range(skip_budget):
                if _last_seen_part and _last_seen_part < target:
                    print(f"  Rewound to Part {_last_seen_part} after {i} skips.")
                    break
                try:
                    click_first_visible(player_frame, REWIND_15_SELECTOR, timeout=3000)
                except (PlaywrightTimeoutError, Exception) as e:
                    print(f"  15s rewind failed: {e}")
                    break
                time.sleep(wait_sec)
                if (i + 1) % 20 == 0:
                    print(f"  Gap rewind: {i + 1}/{skip_budget}, last seen Part {_last_seen_part}, still need {next_expected_part()}")
            else:
                print(f"  Rewind budget exhausted; last seen Part {_last_seen_part}.")

    if next_expected_part() >= landed_part:
        return
    skip_clicks = 0
    while next_expected_part() < landed_part and skip_clicks < skip_budget:
        try:
            click_first_visible(player_frame, ADVANCE_15_SELECTOR, timeout=3000)
        except (PlaywrightTimeoutError, Exception) as e:
            print(f"  15s advance failed during gap recovery: {e}")
            break
        skip_clicks += 1
        time.sleep(wait_sec)
        if skip_clicks % 20 == 0:
            print(f"  Gap recovery: {skip_clicks}/{skip_budget} skips so far, next still-missing part is {next_expected_part()} (filling up to {landed_part - 1})")

# --- Configuration Management Functions ---
def default_download_directory():
    """Historical default: ./Libby_Audiobook_Downloads next to the working directory."""
    return os.path.join(os.getcwd(), 'Libby_Audiobook_Downloads')


def resolve_audiobooks_root(config=None, cli_override=None):
    """Where audiobook folders are written. Returns ``(path, source)``.

    The documented setting is AUDIOBOOKS_ROOT in libby_config.json, with the
    LIBBY_AUDIOBOOKS_ROOT environment variable and the --audiobooks-root flag
    as overrides. Precedence: --audiobooks-root, LIBBY_AUDIOBOOKS_ROOT,
    AUDIOBOOKS_ROOT, then ./Libby_Audiobook_Downloads.

    Legacy names from older versions are still read, quietly, so existing
    setups keep working in the same order as before: LIBBY_DOWNLOAD_DIRECTORY
    (environment) right after LIBBY_AUDIOBOOKS_ROOT, and the config key
    DOWNLOAD_DIRECTORY right after AUDIOBOOKS_ROOT. They are not documented
    and nothing writes them any more.
    """
    config = config or {}
    if cli_override and str(cli_override).strip():
        return str(cli_override).strip(), 'cli'
    for env_name in ('LIBBY_AUDIOBOOKS_ROOT', 'LIBBY_DOWNLOAD_DIRECTORY'):  # second one is legacy
        value = os.environ.get(env_name, '').strip()
        if value:
            return value, 'env:' + env_name
    for key in ('AUDIOBOOKS_ROOT', 'DOWNLOAD_DIRECTORY'):  # second one is legacy
        value = config.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip(), 'config:' + key
    return default_download_directory(), 'default'


def _apply_audiobooks_root(config, interactive, cli_override=None):
    """Resolve the audiobooks root and store it as the runtime value config['_DOWNLOAD_DIR'].

    ``_DOWNLOAD_DIR`` is internal: the folder files are written into right now
    (the audiobooks root between books, one book's own folder during a
    download). It starts with an underscore, so save_config never writes it, and
    it is never the user's saved AUDIOBOOKS_ROOT. A flag or environment override
    is used for the run only and is never saved.

    When nothing is configured and this is interactive, the first-run prompt
    asks for the folder and saves it as AUDIOBOOKS_ROOT. When nothing is
    configured and this is not interactive, ./Libby_Audiobook_Downloads is used
    in memory only.
    """
    path, source = resolve_audiobooks_root(config, cli_override=cli_override)
    if source == 'default' and interactive:
        typed = input(f"Enter the folder to save audiobooks in (default: {path}): ").strip() or path
        config['AUDIOBOOKS_ROOT'] = typed
        save_config(config)
        path = typed
        source = 'config:AUDIOBOOKS_ROOT'
    elif source != 'default' and source != 'config:DOWNLOAD_DIRECTORY':
        print(f"Audiobooks root ({source}): {path}")
    config['_AUDIOBOOKS_ROOT_SOURCE'] = source
    config['_DOWNLOAD_DIR'] = path
    if source != 'default' and path and not os.path.exists(path):
        os.makedirs(path)
        print(f"Created download directory: {path}")
    return config


def load_config(interactive=True, cli_audiobooks_root=None):
    """Loads configuration from a JSON file, or prompts user if not found/incomplete.

    Sync mode passes interactive=False so a cron run never blocks on input().
    Missing card fields stay missing and the caller reports them. The audiobooks
    root falls back to ./Libby_Audiobook_Downloads when no folder is configured.
    """
    config = {}
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, 'r') as f:
                config = json.load(f)
            print(f"Loaded configuration from {CONFIG_FILE}.")
        except json.JSONDecodeError:
            if interactive:
                print(f"Error reading {CONFIG_FILE}. It might be corrupted. Re-prompting for details.")
            else:
                print(f"Error reading {CONFIG_FILE}. It might be corrupted.")
            config = {} # Reset config if corrupted
    else:
        if interactive:
            print(f"Configuration file {CONFIG_FILE} not found. Will prompt for details.")
        else:
            print(f"Configuration file {CONFIG_FILE} not found.")

    # Check for required fields and prompt if missing.
    # LIBRARY_CARD_USAGE_OPTION_INDEX and LIBRARY_SEARCH_RESULT_INDEX are handled dynamically in run().
    # The audiobooks folder is resolved separately so a flag, environment
    # or AUDIOBOOKS_ROOT setting does not get prompted away.
    required_fields = ['LIBRARY_CARD_NUMBER', 'LIBBY_PASSWORD', 'LIBRARY']
    for field in required_fields:
        if field not in config or not config[field]:
            if not interactive:
                continue
            if field == 'LIBRARY_CARD_NUMBER':
                config[field] = input(f"Please enter your {field.replace('_', ' ')}: ")
            elif field == 'LIBBY_PASSWORD':
                config[field] = input(f"Please enter your {field.replace('_', ' ')} (PIN): ")
            elif field == 'LIBRARY':
                config[field] = input(f"Please enter your {field.replace('_', ' ')} (e.g., [REDACTED]): ")
            save_config(config) # Save after each new input

    return _apply_audiobooks_root(config, interactive, cli_override=cli_audiobooks_root)

def save_config(config_data):
    """Saves configuration to a JSON file.

    Runtime-only keys (names starting with an underscore, such as
    ``_DOWNLOAD_DIR``) are never written. Every other key the user has is kept
    as it is, including a legacy DOWNLOAD_DIRECTORY.
    """
    to_save = {key: value for key, value in config_data.items() if not str(key).startswith('_')}
    with open(CONFIG_FILE, 'w') as f:
        json.dump(to_save, f, indent=4)
    print(f"Saved configuration to {CONFIG_FILE}.")

def collect_shelf_titles(page, format_class):
    """Return (titles, authors) for shelf tiles of the given Libby format class."""
    tiles = page.locator(f'.title-list-tiles .title-tile.{format_class}').all()
    titles = []
    authors = []
    for tile in tiles:
        title_element = tile.locator('.title-tile-title').first
        if title_element:
            titles.append(normalize_text(title_element.text_content()))

        author_text = ""
        for author_selector in ['.title-tile-author', '.title-tile-creator', '.title-tile-subtitle']:
            try:
                author_element = tile.locator(author_selector).first
                if author_element and author_element.is_visible():
                    candidate = normalize_text(author_element.text_content())
                    if candidate:
                        author_text = candidate
                        break
            except Exception:
                continue
        authors.append(author_text)
    return titles, authors


def collect_shelf_audiobook_loans(page):
    """Return (titles, authors) for borrowed audiobook loans (not holds)."""
    return collect_shelf_titles(
        page, 'data-tile-class_loan.data-title-tile-format_audiobook'
    )


def collect_available_audiobook_loans(page, downloaded_titles=()):
    """Shelf loans excluding titles already downloaded in this session.

    Returns (titles, authors, tile_indices) where tile_indices maps each listed
    row back to audiobook_loan_tiles(page).nth(index).
    """
    all_titles, all_authors = collect_shelf_audiobook_loans(page)
    if not downloaded_titles:
        return all_titles, all_authors, list(range(len(all_titles)))

    titles, authors, tile_indices = [], [], []
    for i, (title, author) in enumerate(zip(all_titles, all_authors)):
        if title_already_downloaded(title, downloaded_titles):
            continue
        titles.append(title)
        authors.append(author)
        tile_indices.append(i)
    return titles, authors, tile_indices


def collect_shelf_audiobook_holds(page):
    """Return (titles, authors) for audiobook holds, including ready-to-borrow."""
    return collect_shelf_titles(
        page, 'data-tile-class_hold.data-title-tile-format_audiobook'
    )


def tile_is_hold(tile):
    """True when the shelf tile is a hold rather than an active loan."""
    try:
        class_attr = tile.get_attribute('class') or ''
        return 'data-tile-class_hold' in class_attr.split()
    except Exception:
        return False


def hold_status_from_tile(tile):
    """Best-effort hold status line from a shelf tile (e.g. 'Ready to borrow!')."""
    for selector in ['.shelf-whisperer span[role="text"]', '.wait-list-summary', '.title-status']:
        try:
            element = tile.locator(selector).first
            if element.is_visible():
                text = normalize_text(element.text_content())
                if text:
                    return text
        except Exception:
            continue
    return ''


def pause_browser_for_manual_borrow():
    """Leave Playwright open so the user can tap Borrow in the Libby UI."""
    if not _SCREEN_VISIBLE:
        print("\nWarning: this browser is on a private or headless screen, so you cannot see it. "
              "Rerun with --display :N on a desktop to borrow by hand.")
    print("\nBrowser left open — tap 'Borrow' on the Libby shelf (or in title details).")
    print("After borrowing, re-run this script once the tile shows 'Open Audiobook'.")
    try:
        input("Press Enter when you're done to close the browser...")
    except EOFError:
        # Non-interactive stdin (piped/CI): don't hang forever.
        print("(No interactive stdin; closing browser.)")


def audiobook_hold_tiles(page):
    """Locator for audiobook hold tiles on the shelf (ready or waiting)."""
    return page.locator(
        '.title-list-tiles .title-tile.data-tile-class_hold.data-title-tile-format_audiobook'
    )


def audiobook_loan_tiles(page):
    """Locator for borrowed audiobook loan tiles on the shelf."""
    return page.locator(
        '.title-list-tiles .title-tile.data-tile-class_loan.data-title-tile-format_audiobook'
    )


def borrow_success_open_button(page):
    """Open Audiobook on Libby's post-borrow success page (not the shelf tile)."""
    return page.locator('button.circ-option-action:has-text("Open Audiobook")')


def borrow_success_visible(page, title=None):
    """True when Libby shows the post-borrow 'Borrowed until…' success screen."""
    try:
        open_btn = borrow_success_open_button(page)
        if open_btn.count() == 0 or not open_btn.first.is_visible():
            return False
        if not title:
            return True
        circ_title = page.locator('.screen-title-circ-title').first
        if circ_title.count():
            return title_matches(title, normalize_text(circ_title.text_content()))
        return True
    except Exception:
        return False


def scrape_borrow_success_biblio(page):
    """Title and author from the post-borrow success page."""
    title = ''
    author = ''
    try:
        title_el = page.locator('.screen-title-circ-title').first
        if title_el.count():
            title = normalize_text(title_el.text_content())
        author_el = page.locator('.screen-title-circ-attribution').first
        if author_el.count():
            author = normalize_text(author_el.text_content())
    except Exception:
        pass
    return title, author


def click_open_audiobook(page, tile=None):
    """Click Open Audiobook on the borrow-success page or a shelf loan tile."""
    success_btn = borrow_success_open_button(page)
    try:
        if success_btn.count() > 0 and success_btn.first.is_visible():
            print("Opening audiobook from borrow success page...")
            success_btn.first.click(timeout=PLAYWRIGHT_TIMEOUT_MS)
            return True
    except Exception:
        pass

    if tile is not None:
        open_btn = tile.locator('button[role="button"]:has-text("Open Audiobook")')
        if open_btn.count() > 0:
            print("Opening audiobook from shelf loan tile...")
            open_btn.first.click(timeout=PLAYWRIGHT_TIMEOUT_MS)
            return True

    shelf_btn = page.locator(
        '.title-tile.data-tile-class_loan.data-title-tile-format_audiobook '
        'button[role="button"]:has-text("Open Audiobook")'
    )
    if shelf_btn.count() > 0:
        print("Opening audiobook from shelf...")
        shelf_btn.first.click(timeout=PLAYWRIGHT_TIMEOUT_MS)
        return True
    return False


@mutates_account('click Borrow on a hold')
def borrow_audiobook_hold(page, tile, title):
    """Click Borrow on a hold tile and wait until Libby shows it as a loan.

    Returns True when borrow completes (success page or shelf loan tile).
    """
    borrow_link = tile.locator('a[href*="/borrow"]')
    if borrow_link.count() == 0:
        borrow_link = tile.locator('a:has-text("Borrow")')
    if borrow_link.count() == 0:
        print(f"  No Borrow link on hold tile for '{title}'.")
        return False

    print(f"Clicking Borrow for '{title}'...")
    borrow_link.first.click(timeout=PLAYWRIGHT_TIMEOUT_MS)
    try:
        page.wait_for_load_state('networkidle', timeout=PLAYWRIGHT_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        pass
    time.sleep(2)
    save_snapshot(page, "after_borrow_click")

    # Libby opens a borrow confirmation page (title "Borrow: …") with a
    # .circ-confirm-button, sometimes after a partner-library "Checking" screen.
    # Do NOT match :has-text("Borrow") broadly — the shelf behind still has a
    # disabled "Ready to borrow!" whisperer that steals the hit.
    confirmed = _confirm_circ_action(page, 'borrow')
    if confirmed == CIRC_LOAN_CAP:
        return False
    if confirmed == CIRC_CONFIRMED:
        save_snapshot(page, "after_borrow_confirm")
    else:
        print("  (Checking for the loan directly.)")

    print("Waiting for borrow to complete...")
    # Success page appears immediately; shelf tiles behind may stay stale for a while.
    wait_sec = min(45, PLAYWRIGHT_TIMEOUT_MS / 1000.0)
    deadline = time.time() + wait_sec
    retries_left = 2
    while time.time() < deadline:
        if retry_after_circ_error(page, 'borrow', retries_left):
            retries_left -= 1
            deadline = time.time() + wait_sec
            continue
        if borrow_success_visible(page, title):
            print(f"Borrow succeeded: '{title}' (Open Audiobook on success page).")
            save_snapshot(page, "after_borrow_loan")
            return True

        loans = audiobook_loan_tiles(page).all()
        for loan_tile in loans:
            try:
                title_el = loan_tile.locator('.title-tile-title').first
                loan_title = normalize_text(title_el.text_content()) if title_el else ''
                if title_matches(title, loan_title):
                    open_btn = loan_tile.locator(
                        'button[role="button"]:has-text("Open Audiobook")'
                    )
                    if open_btn.count() > 0:
                        print(f"Borrow succeeded: '{loan_title}' is on your loans shelf.")
                        save_snapshot(page, "after_borrow_loan")
                        return True
            except Exception:
                continue
        time.sleep(0.5)

    print(f"Timed out waiting for '{title}' borrow to complete.")
    save_snapshot(page, "borrow_timeout")
    return False


# LIVE TEST: catalog search, the audiobook filter, and Place Hold / Borrow on
# the title page. These selectors mirror the shelf tile and borrow-confirm
# patterns already used above. They have not been run against a signed-in
# Libby session.
LIBBY_SEARCH_OPEN_SELECTORS = (
    '#footer-nav-search',  # LIVE TEST
    'button[aria-label="Search"]',  # LIVE TEST
    'a[aria-label="Search"]',  # LIVE TEST
    'button[aria-label*="Search"]',  # LIVE TEST
    'button.header-search-button',  # LIVE TEST
)
LIBBY_SEARCH_INPUT_SELECTORS = (
    'input[type="search"]',  # LIVE TEST
    'input[aria-label*="Search"]',  # LIVE TEST
    'input[placeholder*="Search"]',  # LIVE TEST
)
LIBBY_SEARCH_RESULT_ROOT_SELECTORS = (
    # Verified live 2026-12-10: Libby's search route renders result tiles in
    # div.chaining-group.title-list.title-list-tiles. Only used on /search/ URLs.
    '.chaining-group.title-list.title-list-tiles',
    '.chaining-group.title-list',
    '.title-list-tiles',
    '.search-results',  # LIVE TEST
    '.search-result-list',  # LIVE TEST
    '[data-test-id="search-results"]',  # LIVE TEST
)
LIBBY_AUDIOBOOK_FILTER_SELECTORS = (
    'button:has-text("Audiobooks")',  # LIVE TEST
    'button:has-text("Audiobook")',  # LIVE TEST
    'a:has-text("Audiobooks")',  # LIVE TEST
    '[role="tab"]:has-text("Audiobook")',  # LIVE TEST
)
LIBBY_PLACE_HOLD_SELECTORS = (
    'button:text-is("Place Hold")',  # search-result tile, verified live 2026-12-10
    'a[href*="/hold"]',  # LIVE TEST — parallel to the shelf a[href*="/borrow"]
    'button:has-text("Place Hold")',  # LIVE TEST
    'a:has-text("Place Hold")',  # LIVE TEST
)
LIBBY_TITLE_BORROW_SELECTORS = (
    'button:text-is("Borrow")',  # search-result tile, verified live 2026-12-10
    'a[href*="/borrow"]',  # same href shape as borrow_audiobook_hold; LIVE TEST on the title page
    'button.circ-option-action:has-text("Borrow")',  # LIVE TEST
    'a:has-text("Borrow")',  # LIVE TEST
)
LIBBY_ACTION_REGION_SELECTORS = (
    '.title-details-actions',  # LIVE TEST
    '.circ-options',  # LIVE TEST
    '.title-action-button-container',  # LIVE TEST
)


def _click_first_visible_selector(scope, selectors):
    """Click the first visible match. Returns the selector used, or None."""
    for selector in selectors:
        try:
            loc = scope.locator(selector)
            if loc.count() == 0:
                continue
            target = loc.first
            if not target.is_visible():
                continue
            target.scroll_into_view_if_needed()
            target.click(timeout=PLAYWRIGHT_TIMEOUT_MS)
            return selector
        except Exception:
            continue
    return None


# Partner libraries (CW MARS, MVLC): Libby first shows a "Checking" screen,
# "This title is at <partner>. You can borrow/request it with your <home> card!",
# with a Continue answer button. The usual circ-confirm-button comes after it.
PARTNER_CONTINUE_SELECTORS = (
    'ul.interview-answers button.interview-answer-action:has-text("Continue")',  # verified live 2026-12-10
    '.interview-answers button:has-text("Continue")',
)
# "Something didn't work." screen after a confirm, with Try Again / Keep Browsing / Go To Shelf.
CIRC_TRY_AGAIN_SELECTORS = (
    '.circ-exit-option button.circ-option-action:has-text("Try Again")',  # verified live 2026-12-10
    'button.circ-option-action:has-text("Try Again")',
)
CIRC_ERROR_PHRASES = (
    "something didn't work",
    'something didn\u2019t work',
    'unexpected problem while performing this task',
)
CIRC_CONFIRMED = 'confirmed'
CIRC_NO_CONFIRM = 'no_confirm'
CIRC_LOAN_CAP = 'loan_cap'
DEFAULT_LOAN_LIMIT = 10
_LOAN_COUNT_RE = re.compile(r'(\d+)\s+of\s+(\d+)\s+loans', re.IGNORECASE)
_HOLD_COUNT_RE = re.compile(r'(\d+)\s+of\s+(\d+)\s+holds', re.IGNORECASE)
DEFAULT_HOLD_LIMIT = 10
CIRC_HOLD_RESERVED = 'hold_reserved'
CIRC_HOLDS_LIMIT = 'holds_limit'


def parse_loan_counts(text):
    """(used, limit) from Libby's "3 of 10 loans" card text, or None.

    The circ sheet lists every card (the partner card shows "-- of --"); the
    highest used count among cards with real numbers is returned.
    """
    best = None
    for used, limit in _LOAN_COUNT_RE.findall(text or ''):
        pair = (int(used), int(limit))
        if best is None or pair[0] > best[0]:
            best = pair
    return best


def parse_hold_counts(text):
    """(used, limit) from Libby's "2 of 10 holds" card text, or None."""
    best = None
    for used, limit in _HOLD_COUNT_RE.findall(text or ''):
        pair = (int(used), int(limit))
        if best is None or pair[0] > best[0]:
            best = pair
    return best


def _reserve_from_config(name, cfg=None):
    cfg = config if cfg is None else cfg
    try:
        value = int((cfg or {}).get(name, 1))
    except (TypeError, ValueError, AttributeError):
        value = 1
    return max(0, value)


def reserve_holds_from_config(cfg=None):
    """Hold slots kept free (LIBBY_RESERVE_HOLDS, default 1)."""
    return _reserve_from_config('LIBBY_RESERVE_HOLDS', cfg)


def reserve_loans_from_config(cfg=None):
    """Loan slots kept free for instant borrows (LIBBY_RESERVE_LOANS, default 1)."""
    return _reserve_from_config('LIBBY_RESERVE_LOANS', cfg)


def hold_limit_from_config(cfg=None):
    cfg = config if cfg is None else cfg
    try:
        value = int((cfg or {}).get('LIBBY_HOLD_LIMIT') or DEFAULT_HOLD_LIMIT)
    except (TypeError, ValueError, AttributeError):
        value = DEFAULT_HOLD_LIMIT
    return value if value > 0 else DEFAULT_HOLD_LIMIT


def _shelf_nav_count(page, kind):
    try:
        loc = page.locator(f'.screen-shelf-collation-nav-{kind}-count')
        if loc.count() == 0:
            return None
        text = normalize_text(loc.first.text_content() or '')
        m = re.search(r'\d+', text)
        return int(m.group(0)) if m else None
    except Exception:
        return None


def shelf_hold_counts(page):
    """(holds, limit or None) from the open shelf, or None when unreadable.

    The shelf summary shows a Holds count (all formats). The limit comes from
    a "N of M holds" card text when the page shows one.
    """
    count = _shelf_nav_count(page, 'holds')
    if count is None:
        try:
            count = int(page.locator('.title-list-tiles .title-tile.data-tile-class_hold').count())
        except Exception:
            return None
    limit = None
    try:
        counts = parse_hold_counts(page.locator('body').inner_text(timeout=2000))
        if counts:
            limit = counts[1]
            count = max(count, counts[0])
    except Exception:
        pass
    return count, limit


# What earlier hold sheets in this process showed: the card's own hold limit and
# whether Libby refused a hold because the holds limit was reached.
HOLD_PASS_MEMORY = {'card_limit': None, 'limit_reached': False}

# Hold limits and counts read from Libby's own card data before the first hold
# of a pass (see read_card_hold_limits). 'cards' maps a card key to
# {'library', 'key', 'residency', 'holds', 'limit', 'titles'}; 'home' is the key
# of the signed-in library's own card. 'attempted' is reset by begin_hold_pass.
HOLD_CARD_STATE = {'attempted': False, 'read_ok': False, 'cards': {}, 'home': None, 'last_known': {}}


def begin_hold_pass(last_known=None):
    """Start a pass: forget this process's earlier card reads, keep the saved limits."""
    HOLD_PASS_MEMORY.update(card_limit=None, limit_reached=False)
    HOLD_CARD_STATE.update(attempted=False, read_ok=False, cards={}, home=None,
                           last_known=dict(last_known or {}))


def _card_key(library_name, library_key=None):
    return (library_key or library_name or '').strip().lower()


# Reads Libby's in-page patron data. Read-only: nothing is clicked or changed.
_CARD_DATA_JS = r'''() => {
  const out = {cards: [], holds: [], loans: [], library: null};
  try {
    const P = window.APP && APP.patron;
    if (!P || !P.cards) return {error: 'no patron data'};
    try { out.library = APP.library && APP.library.key(); } catch (e) {}
    const num = (v) => (typeof v === 'number' && isFinite(v)) ? v : null;
    const titleOf = (h) => {
      try {
        const t = h.title;
        if (typeof t === 'string') return t;
        if (t && typeof t.originalTitle === 'string') return t.originalTitle;
        const ct = h.collation && h.collation.title;
        if (ct && typeof ct.originalTitle === 'string') return ct.originalTitle;
        return null;
      } catch (e) { return null; }
    };
    for (const c of P.cards.all || []) {
      let residency = null, library = null, key = null, holds = [], loans = 0;
      try { residency = c.residency(); } catch (e) {}
      try { library = c.library.safeName(); key = c.library.key(); } catch (e) {}
      try { holds = c.holds().map(titleOf); } catch (e) { holds = null; }
      try { loans = c.loans().length; } catch (e) { loans = null; }
      out.cards.push({residency, library, key,
        count: num(c.counts && c.counts.hold), limit: num(c.limits && c.limits.hold),
        loan_count: num(c.counts && c.counts.loan), loan_limit: num(c.limits && c.limits.loan),
        titles: holds, loans: loans});
    }
    for (const h of (P.holds && P.holds.all) || []) {
      let library = null, residency = null;
      try { library = h.card.library.safeName(); residency = h.card.residency(); } catch (e) {}
      out.holds.push({title: titleOf(h), library, residency});
    }
  } catch (e) { out.error = String(e); }
  return out;
}'''


def read_card_hold_limits(page):
    """Read every card's hold count and limit from Libby's in-page data. Read-only.

    Returns {'cards': {card_key: {...}}, 'home': card_key} or None when the data
    is not available or has no usable home card.
    """
    try:
        data = page.evaluate(_CARD_DATA_JS)
    except Exception as exc:
        if is_closed_target_error(exc):
            raise
        return None
    if not isinstance(data, dict) or data.get('error') or not data.get('cards'):
        return None
    cards = {}
    home = None
    library_key = (data.get('library') or current_library_key() or '').strip().lower()
    for c in data['cards']:
        key = _card_key(c.get('library'), c.get('key'))
        if not key:
            continue
        titles = c.get('titles')
        count = c.get('count')
        if count is None and isinstance(titles, list):
            count = len(titles)
        cards[key] = {
            'library': c.get('library'), 'key': c.get('key'), 'residency': c.get('residency'),
            'holds': count, 'limit': c.get('limit'), 'titles': titles or [],
        }
        if c.get('residency') == 'home' and (not library_key or (c.get('key') or '').lower() == library_key):
            home = key
    if home is None:
        homes = [k for k, c in cards.items() if c['residency'] == 'home']
        if len(homes) == 1:
            home = homes[0]
    if home is None:
        return None
    return {'cards': cards, 'home': home}


def ensure_card_hold_limits(page, shelf_holds=None):
    """Before the first hold of a pass, learn the cards' hold limits and counts. Read-only.

    ``shelf_holds`` is the shelf nav hold count. Returns the learned card limits
    for saving ({card key: limit}), or None.
    """
    if HOLD_CARD_STATE['attempted']:
        return None
    HOLD_CARD_STATE['attempted'] = True
    result = read_card_hold_limits(page)
    if not result:
        print("  Card hold limits could not be read from Libby; using the last known limits.")
        return None
    cards, home = result['cards'], result['home']
    home_card = cards[home]
    if home_card['limit'] is None:
        print("  The card's hold limit could not be read from Libby; using the last known limits.")
        HOLD_CARD_STATE.update(cards=cards, home=home)
        return None
    HOLD_CARD_STATE.update(cards=cards, home=home, read_ok=True)
    HOLD_PASS_MEMORY['card_limit'] = home_card['limit']
    parts = [f"{c['library']}: {c['holds']} of {c['limit']} holds"
             for k, c in cards.items() if k == home or c['residency'] == 'visitor']
    print("  Card hold limits read from Libby: " + "; ".join(parts) + ".")
    if shelf_holds is not None and home_card['holds'] is not None and shelf_holds != home_card['holds']:
        print(f"  Shelf hold count {shelf_holds} differs from the card's own hold count {home_card['holds']}.")
    learned = {}
    for k, c in cards.items():
        if c['limit'] is not None and (k == home or c['residency'] == 'visitor'):
            learned[k] = {'library': c['library'], 'limit': c['limit'], 'holds': c['holds'],
                          'residency': 'home' if k == home else 'visitor'}
    return learned


def _norm_library(name):
    return re.sub(r'[^a-z0-9]+', ' ', (name or '').lower()).strip()


def hold_screen_partner(page):
    """(is_partner, partner library name or None) for the open hold screen."""
    try:
        text = normalize_text(page.locator('body').inner_text(timeout=2000))
    except Exception:
        return False, None
    m = re.search(r'This title is at (.+?)\s*\.\s*You can request it with',
                  text, re.I)
    if m:
        return True, m.group(1).strip()
    if re.search(r'provided in partnership with', text, re.I):
        m = re.search(r'Placing a hold\s+.*?\s+(?:Loading…\s+)?Back\s+(.+?)\s+Access to this title is provided in partnership',
                      text, re.I)
        return True, (m.group(1).strip() if m else None)
    try:
        if page.locator('.interview-path-partner-card').count():
            return True, None
    except Exception:
        pass
    return False, None


class HoldBudget:
    """Hold-slot budget for automatic holds.

    Before the first hold of a pass, Libby's card data is read (read-only) so the
    home card's hold limit and count, and each partner-library visitor card's own
    limit and count, are known. A hold on the home card is allowed only while its
    count is below limit - reserve. A partner-library hold is judged by that
    partner card's own count and limit, not by the home card's.

    When the card data could not be read, the last known limit (saved in the
    state file) is used, and no hold is placed once the count is at or above
    that limit - 1. An unknown count or limit never allows a hold.
    """

    def __init__(self, count, limit, reserve=1):
        self.shelf_count = count
        self.config_limit = limit
        self.reserve = reserve
        self.count = count
        self.limit = limit
        self.pending = None  # ('home', None) or ('partner', name) for the hold being placed
        self.already_held = False
        self.limit_reached = bool(HOLD_PASS_MEMORY['limit_reached'])
        card_limit = HOLD_PASS_MEMORY['card_limit']
        if card_limit:
            self.limit = card_limit if self.limit is None else min(self.limit, card_limit)

    def __call__(self):
        return self.allows()

    # -- card data -------------------------------------------------------
    def _home_card(self):
        if HOLD_CARD_STATE['read_ok'] and HOLD_CARD_STATE['home']:
            return HOLD_CARD_STATE['cards'].get(HOLD_CARD_STATE['home'])
        return None

    def _partner_card(self, name):
        cards = HOLD_CARD_STATE['cards'] if HOLD_CARD_STATE['read_ok'] else {}
        want = _norm_library(name)
        if not want:
            return None, None
        for key, c in cards.items():
            if c.get('residency') == 'visitor' and _norm_library(c.get('library')) == want:
                return key, c
        for key, c in cards.items():
            if c.get('residency') == 'visitor' and (want in _norm_library(c.get('library'))
                                                    or _norm_library(c.get('library')) in want):
                return key, c
        return None, None

    def _last_known(self, key):
        value = (HOLD_CARD_STATE['last_known'] or {}).get(key)
        if isinstance(value, dict):
            value = value.get('limit')
        try:
            value = int(value)
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None

    def _home_count(self):
        card = self._home_card()
        if card is not None and card.get('holds') is not None:
            # The card's own hold count. The shelf nav count has read high (16-17
            # while the card had 10) after partner-library holds.
            return card['holds']
        return self.shelf_count

    def allows(self):
        """Home-card decision (also used where the screen is not known yet)."""
        if self.limit_reached:
            print("  Libby reported the holds limit is reached earlier in this pass; not placing a hold.")
            return False
        card = self._home_card()
        count = self._home_count()
        if card is not None:
            limit = card['limit']
            if self.config_limit is not None:
                limit = min(limit, self.config_limit)
            if HOLD_PASS_MEMORY['card_limit']:
                limit = min(limit, HOLD_PASS_MEMORY['card_limit'])
            if count is None:
                print("  Hold count could not be read; not placing a hold.")
                return False
            if count >= limit - self.reserve:
                print(f"  Holds on the card: {count} of {limit} ({self.reserve} kept free); not placing a hold.")
                return False
            return True
        # Card data not read: fall back to the last known card limit.
        last = self._last_known(HOLD_CARD_STATE['home'] or _card_key(None, current_library_key()))
        if last is None:
            saved_home = [k for k, v in (HOLD_CARD_STATE['last_known'] or {}).items()
                          if isinstance(v, dict) and v.get('residency') == 'home']
            if len(saved_home) == 1:
                last = self._last_known(saved_home[0])
        if last is None and HOLD_PASS_MEMORY['card_limit']:
            last = HOLD_PASS_MEMORY['card_limit']
        if count is None or last is None:
            print("  Card hold limit is not known (not read from Libby, none saved); not placing a hold.")
            return False
        limit = min(last, self.config_limit) if self.config_limit is not None else last
        margin = max(self.reserve, 1)
        if count >= limit - margin:
            print(f"  Card hold limit not read this pass; holds {count}, last known limit {limit} "
                  f"({margin} kept free); not placing a hold.")
            return False
        return True

    def may_open_hold(self):
        """Whether Place Hold may be clicked to open the hold screen.

        Clicking Place Hold does not place a hold: the home card shows a confirm
        button, and a partner-library title shows the partner "Checking" screen
        or a partner hold sheet. Those are guarded before they are clicked
        (check_screen), each by its own card's count and limit. So the click is
        allowed, unless this title is already on the holds shelf.
        """
        if self.already_held:
            print("  Already on the holds shelf; not clicking Place Hold again.")
            return False
        return True

    def allows_quietly(self):
        import io as _io
        import contextlib as _ctx
        with _ctx.redirect_stdout(_io.StringIO()):
            return self.allows()

    def allows_partner(self, name):
        """Partner-library hold: judged by that partner card's own count and limit."""
        key, card = self._partner_card(name)
        if card is not None and card.get('limit') is not None and card.get('holds') is not None:
            limit = card['limit']
            if card['holds'] >= limit - self.reserve:
                print(f"  Holds at {card['library']}: {card['holds']} of {limit} ({self.reserve} kept free); "
                      "not placing a partner-library hold.")
                return False
            print(f"  Holds at {card['library']}: {card['holds']} of {limit} ({self.reserve} kept free).")
            return True
        label = name or 'the partner library'
        last = self._last_known(key) if key else None
        if last is None and name:
            for k, v in (HOLD_CARD_STATE['last_known'] or {}).items():
                lib = v.get('library') if isinstance(v, dict) else None
                if _norm_library(lib) == _norm_library(name) or _norm_library(k) == _norm_library(name):
                    last = self._last_known(k)
        if last is None:
            print(f"  Hold limit at {label} is not known; not placing a partner-library hold.")
            return False
        # Partner count unknown: count the partner holds seen on the shelf is not
        # possible, so use the partner card count only when it was read.
        if card is not None and card.get('holds') is not None and card['holds'] < last - max(self.reserve, 1):
            return True
        print(f"  Hold count at {label} is not known (last known limit {last}); not placing a partner-library hold.")
        return False

    def check_screen(self, page):
        """Guard for the open hold screen (confirm button or partner Continue)."""
        is_partner, name = hold_screen_partner(page)
        if is_partner:
            self.pending = ('partner', name)
            return self.allows_partner(name)
        self.pending = ('home', None)
        return self.allows()

    def note_placed(self, n=1):
        if self.pending and self.pending[0] == 'partner':
            key, card = self._partner_card(self.pending[1])
            if card is not None and card.get('holds') is not None:
                card['holds'] += n
            self.pending = None
            return
        if self.count is not None:
            self.count += n
        card = self._home_card()
        if card is not None and card.get('holds') is not None:
            card['holds'] += n
        self.pending = None

    def note_card_counts(self, counts):
        """Fold in the card's "N of M holds" from a hold sheet."""
        if not counts:
            return
        used, limit = counts
        if limit:
            HOLD_PASS_MEMORY['card_limit'] = limit
        if limit:
            self.limit = limit if self.limit is None else min(self.limit, limit)
        if self.count is None or used > self.count:
            self.count = used
        card = self._home_card()
        if card is not None and used is not None and (card.get('holds') is None or used > card['holds']):
            card['holds'] = used

    def note_limit_reached(self):
        if self.pending and self.pending[0] == 'partner':
            key, card = self._partner_card(self.pending[1])
            if card is not None and card.get('limit') is not None:
                card['holds'] = card['limit']
            self.pending = None
            return
        self.limit_reached = True
        HOLD_PASS_MEMORY['limit_reached'] = True


def circ_holds_limit_reached(page):

    """True when Libby says the card is at its holds limit."""
    try:
        text = normalize_text(page.locator('body').inner_text(timeout=2000)).lower()
    except Exception:
        return False
    return 'reached your holds limit' in text or 'holds limit for this card' in text


def circ_hold_counts(page):
    """Hold counts shown on the open hold sheet, or None when not readable."""
    try:
        spoken = page.locator('.library-card-spoken-counts')
        texts = []
        for i in range(min(spoken.count(), 6)):
            try:
                texts.append(spoken.nth(i).inner_text(timeout=1000))
            except Exception:
                continue
        counts = parse_hold_counts(' '.join(texts))
        if counts:
            return counts
        return parse_hold_counts(page.locator('body').inner_text(timeout=2000))
    except Exception:
        return None


def loan_limit_from_config(cfg=None):
    cfg = config if cfg is None else cfg
    try:
        value = int((cfg or {}).get('LIBBY_LOAN_LIMIT') or DEFAULT_LOAN_LIMIT)
    except (TypeError, ValueError, AttributeError):
        value = DEFAULT_LOAN_LIMIT
    return value if value > 0 else DEFAULT_LOAN_LIMIT


def circ_loan_counts(page):
    """Loan counts shown on the open borrow sheet, or None when not readable."""
    try:
        spoken = page.locator('.library-card-spoken-counts')
        texts = []
        for i in range(min(spoken.count(), 6)):
            try:
                texts.append(spoken.nth(i).inner_text(timeout=1000))
            except Exception:
                continue
        counts = parse_loan_counts(' '.join(texts))
        if counts:
            return counts
        return parse_loan_counts(page.locator('body').inner_text(timeout=2000))
    except Exception:
        return None


def count_shelf_loans(page):
    """Number of loans (any format) on the open shelf, or None when unreadable."""
    try:
        return int(page.locator('.title-list-tiles .title-tile.data-tile-class_loan').count())
    except Exception:
        return None


def circ_error_visible(page):
    try:
        text = normalize_text(page.locator('body').inner_text(timeout=2000)).lower()
    except Exception:
        return False
    return any(phrase in text for phrase in CIRC_ERROR_PHRASES)


def _first_visible(page, selectors):
    for selector in selectors:
        try:
            loc = page.locator(selector)
            if loc.count() and loc.first.is_visible():
                return loc.first
        except Exception:
            continue
    return None


def _settle(page):
    try:
        page.wait_for_load_state('networkidle', timeout=PLAYWRIGHT_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        pass
    except Exception as e:
        if is_closed_target_error(e):
            raise
    time.sleep(2)


def _confirm_circ_action(page, verb, loan_limit=None, max_continue=3, max_try_again=2,
                         max_setup_waits=240, hold_guard=None):
    """Finish Libby's borrow/hold sheet. Returns CIRC_CONFIRMED, CIRC_NO_CONFIRM or CIRC_LOAN_CAP.

    Clicks through the partner-library "Checking" screen (Continue) and
    Libby's "Something didn't work" screen (Try Again) on the way to
    button.circ-confirm-button. For a borrow, the card's loan count on the
    sheet is checked first; at the limit nothing is confirmed.
    """
    confirm = page.locator('button.circ-confirm-button')
    continues = 0
    retries = 0
    setup_waits = 0
    deadline = time.time() + PLAYWRIGHT_TIMEOUT_MS / 1000.0
    while time.time() < deadline:
        try:
            if confirm.count() and confirm.first.is_visible():
                if verb == 'borrow':
                    counts = circ_loan_counts(page)
                    limit = loan_limit or (counts[1] if counts else None) or loan_limit_from_config()
                    reserve = reserve_loans_from_config()
                    if counts:
                        print(f"  Loans on the card: {counts[0]} of {counts[1]}.")
                    if counts and counts[0] >= min(limit, counts[1]) - reserve:
                        print(f"  Loan limit reached for automatic borrows ({counts[0]} of {counts[1]}, "
                              f"{reserve} kept free); not borrowing.")
                        return CIRC_LOAN_CAP
                if verb == 'hold' and hold_guard is not None:
                    is_partner, _partner_name = hold_screen_partner(page) if isinstance(hold_guard, HoldBudget) else (False, None)
                    counts = None if is_partner else circ_hold_counts(page)
                    if counts:
                        print(f"  Holds on the card: {counts[0]} of {counts[1]}.")
                    if isinstance(hold_guard, HoldBudget):
                        hold_guard.note_card_counts(counts)
                        if not hold_guard.check_screen(page):
                            print("  Placing this hold would use the reserved hold slot; not placing it.")
                            return CIRC_HOLD_RESERVED
                    elif counts:
                        if counts[0] >= counts[1] - reserve_holds_from_config():
                            print("  Placing this hold would use the reserved hold slot; not placing it.")
                            return CIRC_HOLD_RESERVED
                print(f"Confirming {verb}...")
                confirm.first.scroll_into_view_if_needed()
                confirm.first.click(timeout=PLAYWRIGHT_TIMEOUT_MS)
                _settle(page)
                return CIRC_CONFIRMED
        except Exception as e:
            if is_closed_target_error(e):
                raise
        partner = _first_visible(page, PARTNER_CONTINUE_SELECTORS)
        if partner is not None and continues < max_continue:
            if verb == 'hold' and isinstance(hold_guard, HoldBudget):
                # Continue on the partner "Checking" screen is what places a
                # partner-library hold, so it gets the same guard, judged by
                # that partner card's own count and limit.
                if not hold_guard.check_screen(page):
                    print("  Not clicking Continue: the partner-library hold slot is reserved or unknown.")
                    return CIRC_HOLD_RESERVED
            continues += 1
            print(f"  Partner-library 'Checking' screen; clicking Continue ({continues}).")
            try:
                partner.click(timeout=PLAYWRIGHT_TIMEOUT_MS)
            except Exception as e:
                if is_closed_target_error(e):
                    raise
                print(f"  Continue click failed: {e}")
            _settle(page)
            deadline = time.time() + PLAYWRIGHT_TIMEOUT_MS / 1000.0
            continue
        if verb == 'hold' and isinstance(hold_guard, HoldBudget) and hold_guard.pending is None:
            hold_guard.pending = ('partner', hold_screen_partner(page)[1]) if hold_screen_partner(page)[0] else ('home', None)
        if verb == 'hold' and circ_holds_limit_reached(page):
            print("  Libby refused the hold: the card has reached its holds limit. Not retrying.")
            if isinstance(hold_guard, HoldBudget):
                hold_guard.note_limit_reached()
            return CIRC_HOLDS_LIMIT
        try_again = _first_visible(page, CIRC_TRY_AGAIN_SELECTORS)
        if try_again is not None and retries < max_try_again:
            retries += 1
            print(f"  Libby said something didn't work; clicking Try Again ({retries}/{max_try_again}).")
            try:
                try_again.click(timeout=PLAYWRIGHT_TIMEOUT_MS)
            except Exception as e:
                if is_closed_target_error(e):
                    raise
            _settle(page)
            deadline = time.time() + PLAYWRIGHT_TIMEOUT_MS / 1000.0
            continue
        if setup_waits < max_setup_waits and circ_setup_in_progress(page):
            # After Continue, Libby creates the partner card ("Setting up your
            # access at CW MARS…"); that takes longer than one timeout.
            setup_waits += 1
            if setup_waits == 1:
                print("  Libby is setting up access at the partner library; waiting...")
            deadline = max(deadline, time.time() + 5)
        time.sleep(0.5)
    print(f"  (No {verb} confirm button appeared.)")
    return CIRC_NO_CONFIRM


def circ_setup_in_progress(page):
    try:
        text = normalize_text(page.locator('body').inner_text(timeout=2000)).lower()
    except Exception:
        return False
    return 'setting up your access' in text


def retry_after_circ_error(page, verb, attempts_left, hold_guard=None):
    """On Libby's error screen, click Try Again and confirm again. True when retried."""
    if attempts_left <= 0 or not circ_error_visible(page):
        return False
    try_again = _first_visible(page, CIRC_TRY_AGAIN_SELECTORS)
    if try_again is None:
        return False
    print(f"  Libby said something didn't work after the {verb}; clicking Try Again.")
    try:
        try_again.click(timeout=PLAYWRIGHT_TIMEOUT_MS)
    except Exception as e:
        if is_closed_target_error(e):
            raise
        return False
    _settle(page)
    return _confirm_circ_action(page, verb, hold_guard=hold_guard)


# A search page is not readable until the spinner is gone and a results
# container (or Libby's own no-results copy) is up. Shelf/home tiles do not count.
SEARCH_LOADING_SELECTORS = (
    '.loading-spinner',  # LIVE TEST
    '.spinner',  # LIVE TEST
    '[class*="spinner"]',  # LIVE TEST
    '[aria-busy="true"]',  # LIVE TEST
    '.shibui-loading',  # LIVE TEST
)
SEARCH_NO_RESULTS_PHRASES = (
    'no results',
    'no titles',
    'no matches',
    "couldn't find",
    'could not find',
    '0 results',
    '0 titles',
)
_cached_library_key = ''


class LibraryKeyError(Exception):
    """Raised once when catalog search cannot start because the library slug is unknown."""


_LIBRARY_NAME_STOP = {
    'public', 'library', 'libraries', 'system', 'of', 'the', 'and', 'district',
}


def library_key_from_locations(url='', hrefs=()):
    """Pull a Libby library slug out of a URL or anchor hrefs.

    Matches ``/library/<key>``, ``/search/<key>/search/...``, and
    ``libbyapp.com/<key>/shelf``.
    """
    sources = [url or '']
    sources.extend(hrefs or [])
    for raw in sources:
        if not raw:
            continue
        match = re.search(r'/library/([A-Za-z0-9_-]+)(?:/|$|\?)', raw)
        if match and match.group(1) not in ('search', 'shelf'):
            return match.group(1)
        match = re.search(r'/search/([^/?#]+)/search/', raw)
        if match and not match.group(1).startswith('query-'):
            return match.group(1)
        match = re.search(
            r'libbyapp\.com/([A-Za-z0-9_-]+)/(?:shelf|loans|holds|search)(?:/|$|\?)',
            raw,
        )
        if match and match.group(1) not in ('search', 'shelf', 'login', 'user'):
            return match.group(1)
    return ''


def library_key_from_storage_dump(dump):
    """Read a library slug from a localStorage JSON object or string."""
    if dump is None:
        return ''
    if isinstance(dump, dict):
        for field in ('preferredKey', 'LIBBY_LIBRARY_KEY', 'libraryKey', 'activeKey', 'baseKey'):
            value = dump.get(field)
            if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_-]{2,40}', value.strip()):
                return value.strip()
        try:
            blob = json.dumps(dump)
        except TypeError:
            blob = str(dump)
    else:
        blob = str(dump)
    for pattern in (
        r'/library/([A-Za-z0-9_-]+)',
        r'"preferredKey"\s*:\s*"([A-Za-z0-9_-]+)"',
        r'"baseKey"\s*:\s*"([A-Za-z0-9_-]+)"',
        r'/search/([A-Za-z0-9_-]+)/search/',
    ):
        match = re.search(pattern, blob)
        if match and not match.group(1).startswith('query-'):
            return match.group(1)
    return ''


def library_key_candidates(name):
    """Slug guesses for a library display name. Initials (``bpl``) come first."""
    words = re.findall(r'[a-z0-9]+', (name or '').lower())
    found = []

    def add(value):
        value = re.sub(r'[^a-z0-9]', '', value or '')
        if len(value) >= 2 and value not in found:
            found.append(value)

    raw = (name or '').strip().lower()
    if re.fullmatch(r'[a-z0-9_-]{2,40}', raw):
        add(raw)
    if words:
        add(''.join(word[0] for word in words))
    core = [word for word in words if word not in _LIBRARY_NAME_STOP]
    if core:
        add(''.join(core))
        add(core[0])
        if len(core) >= 2:
            add(''.join(core[:2]))
    if words:
        add(''.join(words))
    return found


def library_names_match(requested, returned):
    """True when two library names refer to the same system."""
    def tokens(value):
        return [
            word for word in re.findall(r'[a-z0-9]+', (value or '').lower())
            if word not in _LIBRARY_NAME_STOP
        ]

    left, right = tokens(requested), tokens(returned)
    if not left or not right:
        return False

    def covered(source, dest):
        return all(any(item == other or item in other or other in item for other in dest) for item in source)

    return covered(left, right) or covered(right, left)


def build_libby_search_url(query, library_key='', audiobook_only=True):
    """Libby catalog URL: ``/search/<key>/search/query-<q>/format-audiobook/page-1``.

    Raises LibraryKeyError when ``library_key`` is missing. A keyless URL is
    what made Libby show "trouble fetching details about this library".
    LIVE TEST: the format-audiobook path segment.
    """
    key = (library_key or '').strip().strip('/')
    if not key:
        raise LibraryKeyError(
            'Refusing to open a Libby search URL without a library key. '
            'Set LIBBY_LIBRARY_KEY in libby_config.json '
            '(the slug in https://libbyapp.com/library/<key>).'
        )
    text = normalize_text(query) or str(query or '').strip()
    encoded = urllib.parse.quote(text, safe='')
    filt = ['format-audiobook'] if audiobook_only else []
    segments = ['search', urllib.parse.quote(key, safe=''), 'search', 'query-' + encoded, *filt, 'page-1']
    return 'https://libbyapp.com/' + '/'.join(segments)


def _thunder_get(url):
    response = http_get(
        url,
        headers={'Accept': 'application/json', 'User-Agent': 'libby-goodreads-sync'},
        timeout=(10, 20),
        deadline_s=60,
        retries=1,
    )
    try:
        body = response.json()
    except Exception:
        body = None
    return response.status_code, body


def lookup_library_key(library_name, get=None):
    """Resolve OverDrive ``preferredKey`` from a library display name.

    Tries ``GET /v2/libraries?query=<name>`` and then
    ``GET /v2/libraries/<candidate>`` (``boston`` resolves to preferredKey ``bpl``).
    ``get`` is ``callable(url) -> (status, json)`` for tests.
    """
    name = (library_name or '').strip()
    if not name:
        return ''
    getter = get or _thunder_get
    query_url = (
        'https://thunder.api.overdrive.com/v2/libraries?'
        + urllib.parse.urlencode({'query': name, 'perPage': 20})
    )
    try:
        status, payload = getter(query_url)
    except Exception:
        status, payload = 0, None
    if status == 200 and isinstance(payload, dict):
        for item in payload.get('items') or []:
            key = (item.get('preferredKey') or item.get('id') or '').strip()
            if key and library_names_match(name, item.get('name') or ''):
                return key
    slug = name.strip().lower()
    direct_candidates = []
    if re.fullmatch(r'[a-z0-9_-]{2,40}', slug):
        direct_candidates.append(slug)
    for candidate in direct_candidates + library_key_candidates(name):
        url = 'https://thunder.api.overdrive.com/v2/libraries/' + urllib.parse.quote(candidate, safe='')
        try:
            status, payload = getter(url)
        except Exception:
            continue
        if status != 200 or not isinstance(payload, dict):
            continue
        key = (payload.get('preferredKey') or payload.get('id') or '').strip()
        got_name = payload.get('name') or ''
        if not key:
            continue
        if key.lower() == candidate.lower() and slug == candidate:
            return key
        if library_names_match(name, got_name):
            return key
    return ''


def classify_thunder_media(items, title, author=''):
    """``available``, ``hold``, ``not_owned``, or ``unknown`` from thunder media items.

    Only an audiobook whose title and author match counts. A miss in the
    result list is ``unknown`` (search again in Libby), not proof the library
    lacks the title. ``isOwned`` false on the matching audiobook is not carried.
    """
    rows = []
    owned_items = []
    for index, item in enumerate(items or []):
        if not isinstance(item, dict):
            continue
        type_info = item.get('type') or {}
        type_id = type_info.get('id') if isinstance(type_info, dict) else str(type_info or '')
        if type_id and type_id != 'audiobook':
            continue
        creator = item.get('firstCreatorName') or ''
        if not creator:
            for person in item.get('creators') or []:
                if (person.get('role') or '').lower() in ('author', 'aut'):
                    creator = person.get('name') or ''
                    break
        rows.append({
            'title': item.get('title') or '',
            'author': creator,
            'format': 'audiobook',
            'index': index,
        })
        owned_items.append(item)
    chosen, status = pick_audiobook_search_result(rows, title, author)
    if status != 'match':
        return 'unknown'
    item = owned_items[chosen['index']]
    if item.get('isOwned') is False:
        return 'not_owned'
    copies = item.get('availableCopies') or 0
    if item.get('isAvailable') or copies:
        return 'available'
    if item.get('isOwned') or item.get('isHoldable'):
        return 'hold'
    return 'unknown'


def thunder_audiobook_verdict(library_key, title, author='', get=None):
    """Ask thunder whether this library owns the audiobook.

    Returns ``(available|hold|not_owned|unknown, detail)``. Network and HTTP
    failures are ``unknown`` so the Libby UI can still try.
    """
    key = (library_key or '').strip()
    if not key:
        return 'unknown', 'no library key'
    getter = get or _thunder_get
    query = normalize_text(f'{title} {author}') or (title or '')
    url = (
        'https://thunder.api.overdrive.com/v2/libraries/'
        + urllib.parse.quote(key, safe='')
        + '/media?'
        + urllib.parse.urlencode({
            'query': query,
            'format': 'audiobook-overdrive,audiobook-mp3',
            'perPage': 20,
        })
    )
    try:
        status, payload = getter(url)
    except Exception as exc:
        return 'unknown', f'thunder media lookup failed ({exc})'
    if status != 200 or not isinstance(payload, dict):
        return 'unknown', f'thunder media HTTP {status}'
    kind = classify_thunder_media(payload.get('items') or [], title, author)
    return kind, ''


def set_cached_library_key(key):
    global _cached_library_key
    _cached_library_key = (key or '').strip()


def current_library_key():
    return _cached_library_key


def detect_library_key_from_page(page):
    """Library slug from the signed-in URL, links, or localStorage. LIVE TEST."""
    hrefs = []
    try:
        anchors = page.locator('a[href*="/library/"], a[href*="/search/"]')
        count = min(anchors.count(), 40)
        for index in range(count):
            hrefs.append(anchors.nth(index).get_attribute('href') or '')
    except Exception:
        pass
    url = ''
    try:
        url = page.url or ''
    except Exception:
        url = ''
    key = library_key_from_locations(url, hrefs)
    if key:
        return key
    dump = None
    try:
        dump = page.evaluate(
            """() => {
                const out = {};
                try {
                    for (let i = 0; i < localStorage.length; i++) {
                        const k = localStorage.key(i);
                        const v = localStorage.getItem(k) || '';
                        if (v.length > 4000) continue;
                        if (/library|preferredKey|baseKey|activeKey/i.test(k)
                            || /\\/library\\//.test(v) || /preferredKey/.test(v)) {
                            out[k] = v;
                        }
                    }
                } catch (e) {}
                return out;
            }"""
        )
    except Exception:
        dump = None
    return library_key_from_storage_dump(dump)


def classify_search_readiness(spinner_visible=False, has_results_container=False,
                              result_tile_count=0, visible_text='', ready_marker=None):
    """``loading``, ``results``, ``no_results``, or ``not_ready``.

    ``loading`` and ``not_ready`` are not a confirmed miss. Tiles only count
    when they sit in the results container. The "Search Results" heading or a
    "Page N of M" marker means the page has rendered, so a hidden spinner left
    in the DOM does not hold it in ``loading``.
    """
    raw = str(visible_text or '')
    text = re.sub(r'\s+', ' ', raw).strip().lower()
    no_results = any(phrase in text for phrase in SEARCH_NO_RESULTS_PHRASES)
    if ready_marker is None:
        ready_marker = search_ready_marker_present(raw)
    has_tiles = has_results_container and int(result_tile_count or 0) > 0
    if spinner_visible and not (ready_marker and (has_tiles or no_results)):
        return 'loading'
    if has_tiles:
        return 'results'
    if no_results:
        return 'no_results'
    # An empty container with no explicit "no results" copy is still loading.
    # Timing out on that must be retried, not stored as not_found.
    return 'not_ready'


def _search_result_scope(page):
    """The search-results container only. Never the whole page (shelf/home tiles).

    The title-list containers are only accepted on a /search/ route, because the
    shelf uses the same classes.
    """
    on_search = _on_search_route(page)
    for selector in LIBBY_SEARCH_RESULT_ROOT_SELECTORS:
        if 'title-list' in selector and not on_search:
            continue
        loc = page.locator(selector).first
        try:
            if loc.count() and loc.is_visible():
                return loc
        except Exception:
            continue
    return None


# Runs in the page. A spinner only counts when it is rendered with a nonzero
# box, is not inside an aria-hidden subtree, and is not the mini-player's
# playback spinner. Libby keeps hidden zero-size spinners in the DOM at all times.
_VISIBLE_SPINNER_JS = """(selectors) => {
  const seen = new Set();
  for (const sel of selectors) {
    for (const el of document.querySelectorAll(sel)) {
      if (seen.has(el)) continue;
      seen.add(el);
      if (el.closest('[aria-hidden="true"]')) continue;
      if (el.closest('[class*="mini-player"]')) continue;
      const r = el.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) continue;
      const cs = getComputedStyle(el);
      if (cs.display === 'none' || cs.visibility === 'hidden' || Number(cs.opacity) === 0) continue;
      return true;
    }
  }
  return false;
}"""


def _search_spinner_visible(page):
    """True only for a spinner that is actually on screen in the main area."""
    try:
        return bool(page.evaluate(_VISIBLE_SPINNER_JS, list(SEARCH_LOADING_SELECTORS)))
    except Exception:
        return False


def _on_search_route(page):
    try:
        return '/search/' in (page.url or '')
    except Exception:
        return False


SEARCH_READY_MARKER_RE = re.compile(r'(^|\n)\s*search results\s*(\n|$)|\bpage \d+ of \d+\b', re.I)


def search_ready_marker_present(visible_text):
    """Libby's "Search Results" heading or a "Page N of M" marker is on screen."""
    return bool(SEARCH_READY_MARKER_RE.search(str(visible_text or '')))


def read_search_readiness(page):
    """Classify the open search page. Tiles outside the results container are ignored."""
    scope = _search_result_scope(page)
    spinner = _search_spinner_visible(page)
    tile_count = 0
    if scope is not None:
        try:
            tile_count = scope.locator('.title-tile').count()
        except Exception:
            tile_count = 0
    visible = ''
    try:
        visible = page.locator('body').inner_text(timeout=1000)
    except Exception:
        visible = ''
    return classify_search_readiness(
        spinner_visible=spinner,
        has_results_container=scope is not None,
        result_tile_count=tile_count,
        visible_text=visible,
    )


def wait_for_search_results(page, timeout_ms=None):
    """Wait until results or an explicit no-results state. Never a loading page.

    Returns ``results``, ``no_results``, or ``loading`` (timed out / still spinning).
    """
    timeout_ms = PLAYWRIGHT_TIMEOUT_MS if timeout_ms is None else timeout_ms
    deadline = time.time() + (timeout_ms / 1000.0)
    last = 'not_ready'
    while True:
        last = read_search_readiness(page)
        if last in ('results', 'no_results'):
            print(f"  Search page settled: {last}.")
            return last
        if time.time() >= deadline:
            print(f"  Search page did not settle ({last}). Will retry this title later.")
            save_snapshot(page, "search_still_loading")
            return 'loading'
        time.sleep(0.5)


def discover_library_key(page):
    """Library slug from the signed-in page, else the key resolved at startup."""
    key = ''
    try:
        key = detect_library_key_from_page(page) or ''
    except Exception:
        key = ''
    if key:
        set_cached_library_key(key)
    return current_library_key()


def _tile_format(tile):
    try:
        class_attr = tile.get_attribute('class') or ''
    except Exception:
        class_attr = ''
    if 'data-title-tile-format_audiobook' in class_attr:
        return 'audiobook'
    if 'data-title-tile-format_book' in class_attr or 'ebook' in class_attr:
        return 'ebook'
    try:
        text = normalize_text(tile.inner_text()).lower()
    except Exception:
        text = ''
    if 'audiobook' in text:
        return 'audiobook'
    if 'ebook' in text:
        return 'ebook'
    return 'unknown'


def author_from_tile_label(label):
    """Author from a tile link label like "Audiobook: Ringworld, by Larry Niven"."""
    match = re.search(r',\s+by\s+(.+?)\s*$', normalize_text(label or ''))
    return match.group(1).strip() if match else ''


def collect_libby_search_entries(page, audiobook_filter_applied=False):
    """Visible search-result tiles as {title, author, format, index}.

    LIVE TEST: result tiles are expected to reuse .title-tile.
    Tiles outside the search-results container are ignored.
    """
    scope = _search_result_scope(page)
    if scope is None:
        print("  No search-results container; not reading shelf or home tiles.")
        return []
    tiles = scope.locator('.title-tile')
    entries = []
    try:
        count = tiles.count()
    except Exception:
        count = 0
    print(f"  Search tiles visible: {count}")
    for i in range(count):
        tile = tiles.nth(i)
        try:
            if not tile.is_visible():
                continue
        except Exception:
            continue
        title_text = ''
        try:
            title_el = tile.locator('.title-tile-title').first
            if title_el.count():
                title_text = normalize_text(title_el.text_content())
        except Exception:
            pass
        author_text = ''
        # .title-tile-author is aria-hidden (data-access="visual"), so read its
        # text without a visibility check. The action link's aria-label
        # ("Audiobook: <title>, by <author>") is the fallback.
        for selector in ('.title-tile-author', '.title-tile-creator'):
            try:
                element = tile.locator(selector).first
                if element.count():
                    candidate = normalize_text(element.text_content())
                    if candidate:
                        author_text = candidate
                        break
            except Exception:
                continue
        if not author_text:
            try:
                link = tile.locator('a.title-tile-action').first
                if link.count():
                    author_text = author_from_tile_label(link.get_attribute('aria-label') or '')
            except Exception:
                pass
        fmt = _tile_format(tile)
        if fmt == 'unknown' and audiobook_filter_applied:
            fmt = 'audiobook'
        if not title_text:
            continue
        entries.append({
            'title': title_text,
            'author': author_text,
            'format': fmt,
            'index': i,
            'title_id': extract_title_id_from_tile(tile) or '',
        })
    return entries


def collect_title_action_labels(page):
    """Visible button/link labels and the action-region text. LIVE TEST selectors."""
    root = None
    for selector in LIBBY_ACTION_REGION_SELECTORS:
        loc = page.locator(selector).first
        try:
            if loc.count() and loc.is_visible():
                root = loc
                break
        except Exception:
            continue
    scope = root if root is not None else page.locator('body')
    labels = []
    try:
        controls = scope.locator('button, a')
        count = min(controls.count(), 40)
        for i in range(count):
            element = controls.nth(i)
            try:
                if not element.is_visible():
                    continue
                text = normalize_text(element.inner_text())
                if text and text not in labels:
                    labels.append(text)
            except Exception:
                continue
    except Exception as e:
        print(f"  Could not read title actions: {e}")
    body = ''
    try:
        body = normalize_text(scope.inner_text())
    except Exception:
        pass
    for selector, fallback in (
        ('a[href*="/hold"]', 'Place Hold'),  # LIVE TEST
        ('a[href*="/borrow"]', 'Borrow'),  # LIVE TEST
        ('a[href*="/return"]', 'Return Title'),  # LIVE TEST
    ):
        try:
            loc = scope.locator(selector)
            if loc.count() and loc.first.is_visible():
                text = normalize_text(loc.first.inner_text()) or fallback
                if text not in labels:
                    labels.append(text)
        except Exception:
            continue
    return labels, body


def collect_tile_action_labels(tile):
    """Visible button/link labels in one search-result tile, plus its status text.

    The status is the tile's .title-status aria-label, e.g. "Title Status:
    Available to borrow" or "Title Status: Wait list, ~2 weeks".
    """
    labels = []
    try:
        controls = tile.locator('button, a')
        for i in range(min(controls.count(), 40)):
            element = controls.nth(i)
            try:
                if not element.is_visible():
                    continue
                text = normalize_text(element.inner_text())
                if text and len(text) <= 40 and text not in labels:
                    labels.append(text)
            except Exception:
                continue
    except Exception as e:
        print(f"  Could not read tile actions: {e}")
    status = ''
    try:
        status_el = tile.locator('.title-status').first
        if status_el.count():
            status = normalize_text(status_el.get_attribute('aria-label') or '')
    except Exception:
        pass
    return labels, status


def wait_for_tile_actions(tile, timeout_s=20):
    """Tile labels once Libby has finished "Scanning for availability...".

    A fresh result tile shows that status with no Borrow / Place Hold /
    Notify Me button for a moment. Waits until the tile classifies as
    something other than unknown, or the timeout passes.
    """
    deadline = time.time() + timeout_s
    labels, status = collect_tile_action_labels(tile)
    while time.time() < deadline:
        scanning = 'scanning' in (status or '').lower()
        if not scanning and classify_libby_title_actions(labels, status) != HOLD_UNKNOWN:
            break
        time.sleep(0.5)
        labels, status = collect_tile_action_labels(tile)
    return labels, status


def open_libby_search(page, query=None, library_key=None):
    """Open catalog search, preferably by URL so a results page does not hide the box.

    LIVE TEST: search route ``/search/<library>/search/query-<q>/format-audiobook/page-1``.
    Falls back to the shelf, then the search field, when the URL does not settle.
    """
    key = library_key if library_key is not None else discover_library_key(page)
    key = (key or '').strip()
    if query and not key:
        print(
            'Libby library key is missing, so this search URL was not opened. '
            'Set LIBBY_LIBRARY_KEY to the slug in https://libbyapp.com/library/<key>.'
        )
        return False
    if query:
        url = build_libby_search_url(query, library_key=key, audiobook_only=True)
        print(f"Opening Libby search: {url}")
        try:
            page.goto(url, wait_until='domcontentloaded', timeout=PLAYWRIGHT_TIMEOUT_MS)
        except Exception as e:
            print(f"  Search URL did not load ({e}). Falling back to the shelf search field.")
        else:
            try:
                page.wait_for_load_state('networkidle', timeout=PLAYWRIGHT_TIMEOUT_MS)
            except PlaywrightTimeoutError:
                pass
            time.sleep(1)
            save_debug_screenshot(page, "search_opened.png")
            return True
    print("Opening Libby search from the shelf...")
    # A results page often has no search field. Go back to the shelf first.
    navigate_to_shelf(page)
    clicked = _click_first_visible_selector(page, LIBBY_SEARCH_OPEN_SELECTORS)
    if not clicked:
        print("  Search button not found, and there is no library key for a search URL.")
        return False
    try:
        page.wait_for_load_state('networkidle', timeout=PLAYWRIGHT_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        pass
    time.sleep(1)
    save_debug_screenshot(page, "search_opened.png")
    return True


def submit_libby_search(page, query):
    """Fill the catalog search box and submit. LIVE TEST: input selector.

    Used only when a search URL was not available. Does not decide that the
    library lacks the title.
    """
    print(f"Searching Libby for '{query}'...")
    for selector in LIBBY_SEARCH_INPUT_SELECTORS:
        loc = page.locator(selector)
        try:
            if loc.count() == 0 or not loc.first.is_visible():
                continue
            loc.first.fill(query, timeout=PLAYWRIGHT_TIMEOUT_MS)
            loc.first.press('Enter')
            try:
                page.wait_for_load_state('networkidle', timeout=PLAYWRIGHT_TIMEOUT_MS)
            except PlaywrightTimeoutError:
                pass
            time.sleep(1)
            save_debug_screenshot(page, "search_results.png")
            return True
        except Exception:
            continue
    print("  LIVE TEST: Libby search input was not found.")
    return False


def _apply_audiobook_filter(page):
    """Click an Audiobook format chip when one is visible. LIVE TEST."""
    clicked = _click_first_visible_selector(page, LIBBY_AUDIOBOOK_FILTER_SELECTORS)
    if not clicked:
        print("  No audiobook filter chip found. Filtering by tile format instead.")
        return False
    print(f"  Audiobook filter clicked ({clicked}).")
    try:
        page.wait_for_load_state('networkidle', timeout=PLAYWRIGHT_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        pass
    time.sleep(2)
    return True


def _open_search_result(page, index):
    """Open search result ``index``. LIVE TEST: a.title-tile-action inside the result."""
    scope = _search_result_scope(page)
    if scope is None:
        print("  No search-results container; not opening a shelf tile.")
        return False
    tile = scope.locator('.title-tile').nth(index)
    link = tile.locator('a.title-tile-action')
    try:
        if link.count() and link.first.is_visible():
            link.first.click(timeout=PLAYWRIGHT_TIMEOUT_MS)
        else:
            tile.click(timeout=PLAYWRIGHT_TIMEOUT_MS)
    except Exception as e:
        print(f"  Could not open search result {index}: {e}")
        return False
    try:
        page.wait_for_load_state('networkidle', timeout=PLAYWRIGHT_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        pass
    time.sleep(2)
    save_snapshot(page, "title_before_hold")
    return True


def borrow_audiobook_from_title_page(page, title, scope=None):
    """Borrow an audiobook that is available now on the open title page.

    LIVE TEST: the Borrow control on the title page (not the shelf hold tile).
    Uses the same circ-confirm-button as borrow_audiobook_hold. Returns True
    when Libby shows the post-borrow success page or a matching loan tile,
    CIRC_LOAN_CAP when the card is at its loan limit (nothing borrowed), and
    False otherwise.
    """
    print(f"Available now — borrowing '{title}' instead of placing a hold...")
    clicked = _click_first_visible_selector(scope if scope is not None else page, LIBBY_TITLE_BORROW_SELECTORS)
    if not clicked:
        print(f"  No Borrow control on the title page for '{title}'.")
        save_snapshot(page, "borrow_control_missing")
        return False
    try:
        page.wait_for_load_state('networkidle', timeout=PLAYWRIGHT_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        pass
    time.sleep(2)
    save_snapshot(page, "after_title_borrow_click")
    confirmed = _confirm_circ_action(page, 'borrow')
    if confirmed == CIRC_LOAN_CAP:
        save_snapshot(page, "borrow_loan_cap")
        return CIRC_LOAN_CAP

    print("Waiting for borrow to complete...")
    wait_sec = min(45, PLAYWRIGHT_TIMEOUT_MS / 1000.0)
    deadline = time.time() + wait_sec
    retries_left = 2
    while time.time() < deadline:
        if retry_after_circ_error(page, 'borrow', retries_left):
            retries_left -= 1
            deadline = time.time() + wait_sec
            continue
        if borrow_success_visible(page, title):
            print(f"Borrow succeeded: '{title}' (Open Audiobook on success page).")
            save_snapshot(page, "after_borrow_loan")
            return True
        loans = audiobook_loan_tiles(page).all()
        for loan_tile in loans:
            try:
                title_el = loan_tile.locator('.title-tile-title').first
                loan_title = normalize_text(title_el.text_content()) if title_el else ''
                if title_matches(title, loan_title):
                    print(f"Borrow succeeded: '{loan_title}' is on your loans shelf.")
                    save_snapshot(page, "after_borrow_loan")
                    return True
            except Exception:
                continue
        time.sleep(0.5)
    print(f"Timed out waiting for '{title}' borrow to complete.")
    save_snapshot(page, "borrow_timeout")
    return False


def _hold_placed_now(page, tile=None):
    if tile is not None:
        try:
            t_labels, t_status = collect_tile_action_labels(tile)
            if classify_libby_title_actions(t_labels, t_status) == HOLD_ALREADY_ON_HOLD:
                return True
        except Exception:
            pass
    labels, body = collect_title_action_labels(page)
    if classify_libby_title_actions(labels, body) == HOLD_ALREADY_ON_HOLD:
        return True
    try:
        body = normalize_text(page.locator('body').inner_text(timeout=2000))
    except Exception:
        pass
    text = body.lower()
    return any(phrase in text for phrase in (
        'hold placed',
        'on the wait list',
        'on the waiting list',
        "you're number",
        'you are number',
    ))


def _run_one_search(page, query):
    """Open one query and wait until the results page has actually settled.

    Returns ``(readiness, audiobook_filter_applied)``. ``readiness`` is
    ``results``, ``no_results``, or ``loading``. ``loading`` means retry
    later; it is not evidence the library does not own the title.
    The format chip is only clicked after the spinner is gone, so it cannot
    be confused with a still-loading results page.
    """
    key = discover_library_key(page)
    if not open_libby_search(page, query=query, library_key=key):
        return 'loading', False
    readiness = wait_for_search_results(page)
    if readiness != 'results':
        return readiness, False
    # The format chip is a toggle whose state is hard to read, so it is not
    # clicked. Result tiles carry data-title-tile-format_audiobook, which is
    # what pick_audiobook_search_result filters on.
    return readiness, False


def _search_and_open_audiobook(page, title, author):
    """Search, keep audiobook hits only, open the disambiguated result.

    Returns (entry, status). A page that is still loading is ``failed``
    (retry next run), not ``not_found``.
    """
    queries = []
    full = normalize_text(f"{title} {author}")
    if full:
        queries.append(full)
    title_only = normalize_text(title)
    if title_only and title_only not in queries:
        queries.append(title_only)

    last_status = HOLD_NOT_FOUND
    for query in queries:
        readiness, filtered = _run_one_search(page, query)
        if readiness == 'loading':
            print(f"  Search for '{query}' did not finish loading. Not recording not_found.")
            return None, HOLD_FAILED
        if readiness == 'no_results':
            print(f"  Libby reported no results for '{query}'.")
            last_status = HOLD_NOT_FOUND
            continue
        scope = _search_result_scope(page)
        if scope is None:
            print("  Results container missing after the page settled. Will retry.")
            return None, HOLD_FAILED
        entries = collect_libby_search_entries(page, audiobook_filter_applied=filtered)
        override, source = resolve_edition_override(title, author)
        forced = [e for e in entries if override and str(e.get('title_id') or '') == override
                  and (e.get('format') or '') == 'audiobook']
        if forced:
            chosen, status = forced[0], 'match'
            print(f"  Edition override ({source}): using OverDrive id {override}.")
        else:
            if override:
                print(f"  Edition override ({source}) {override} is not among these results. Matching normally.")
            chosen, status = pick_audiobook_search_result(entries, title, author)
        if status == HOLD_AMBIGUOUS and author:
            editions = matching_audiobook_editions(entries, title, author)
            print(f"  {len(editions)} audiobook editions matched '{query}'. Applying the edition policy.")
            return [
                dict(e, _tile=scope.locator('.title-tile').nth(e['index']), _query=query)
                for e in editions
            ], HOLD_MULTIPLE
        if status == HOLD_AMBIGUOUS:
            print(f"  More than one audiobook matched '{query}' and there is no author to check. Not guessing.")
            return None, HOLD_AMBIGUOUS
        if status != 'match':
            print(f"  No audiobook match for '{query}' ({status}).")
            last_status = status
            continue
        print(f"  Matched audiobook '{chosen.get('title')}' by {chosen.get('author') or '(unknown author)'}.")
        chosen = dict(chosen)
        chosen['_tile'] = scope.locator('.title-tile').nth(chosen['index'])
        return chosen, 'match'
    return None, last_status


@mutates_account('place a hold or borrow')
def place_audiobook_hold(page, title, author='', allow_borrow=True, hold_guard=None):
    """Search Libby for an audiobook and place a hold.

    ``author`` disambiguates. Only audiobook-format results are eligible.
    There is no operator prompt and no opt-in flag. Available now borrows
    immediately. A carried but unavailable audiobook gets Place Hold
    immediately. Libby's own circ-confirm-button is still clicked, because
    that is how the site finishes Borrow and Place Hold.

    Handled cases, returned in ``status``:
    * ``placed`` — Place Hold was confirmed.
    * ``already_on_hold`` / ``already_borrowed`` — nothing clicked.
    * ``not_owned`` — the library does not offer this audiobook.
    * ``borrowed`` — the copy was available now, so Borrow was confirmed
      instead of a hold. The success page is left open.
    * ``available_now`` — Borrow was the right action but did not complete.
    * ``deferred_loan_cap`` — available now, but the card is at its loan
      limit (or ``allow_borrow`` is False), so nothing was borrowed.
    * ``deferred_hold_reserved`` — placing the hold would use the hold slot
      kept free (``hold_guard``), so no hold was placed.

    ``hold_guard`` is a callable returning True when a new hold may be placed.
    It is checked just before Place Hold is clicked.
    * ``not_found`` / ``ambiguous`` / ``failed`` / ``unknown``.

    LIVE TEST: search, filter, and title-page selectors. See the
    LIBBY_*_SELECTORS constants above.
    """
    print(f"Placing an audiobook hold for '{title}'" + (f" by {author}" if author else "") + "...")
    library_key = current_library_key()
    if library_key:
        kind, _detail = thunder_audiobook_verdict(library_key, title, author)
        if kind == 'not_owned':
            print(f"  OverDrive says '{library_key}' does not own an audiobook of '{title}'.")
            return hold_result(
                HOLD_NOT_OWNED, title, author,
                'thunder: library does not own this audiobook',
            )
        if kind in ('available', 'hold'):
            print(f"  OverDrive catalog: audiobook is {kind}. Libby will borrow or place the hold.")
    chosen, status = _search_and_open_audiobook(page, title, author)
    if status == HOLD_MULTIPLE:
        return _handle_multiple_editions(
            page, title, author, chosen, allow_borrow=allow_borrow, hold_guard=hold_guard,
        )
    if status == HOLD_NOT_FOUND:
        # The search settled (results or Libby's own "No results") and no
        # audiobook tile matched. That is a confirmed "not carried", so the
        # 30-day recheck applies. A search that never settled is HOLD_FAILED.
        print(f"  No audiobook edition of '{title}' in this library's catalog.")
        return hold_result(
            HOLD_NOT_OWNED, title, author,
            'search settled with no matching audiobook',
        )
    if status != 'match':
        detail = {
            HOLD_NOT_FOUND: 'No audiobook edition matched that title and author.',
            HOLD_AMBIGUOUS: 'More than one audiobook matched; not placing a hold.',
            HOLD_FAILED: 'Libby search could not be driven.',
        }.get(status, '')
        return hold_result(status, title, author, detail)

    matched_title = chosen.get('title') or title
    matched_author = chosen.get('author') or author
    tile = chosen.get('_tile')
    if tile is not None:
        labels, body = wait_for_tile_actions(tile)
    else:
        labels, body = collect_title_action_labels(page)
    action = classify_libby_title_actions(labels, body)
    click_scope = tile if tile is not None else page
    print(f"  Title actions classified as {action}. Labels: {labels}")

    if action == HOLD_ALREADY_ON_HOLD:
        print(f"  '{matched_title}' is already on hold.")
        return hold_result(HOLD_ALREADY_ON_HOLD, matched_title, matched_author, body[:240])
    if action == HOLD_ALREADY_BORROWED:
        print(f"  '{matched_title}' is already borrowed.")
        return hold_result(HOLD_ALREADY_BORROWED, matched_title, matched_author, body[:240])
    if action == HOLD_NOT_OWNED:
        print(f"  '{matched_title}' is not available from this library.")
        return hold_result(HOLD_NOT_OWNED, matched_title, matched_author, body[:240])
    if action == HOLD_AVAILABLE_NOW:
        if not allow_borrow:
            print(f"  '{matched_title}' is available now, but the loan limit is reached; deferring the borrow.")
            return hold_result(
                HOLD_DEFERRED, matched_title, matched_author,
                'Available now; loan limit reached, borrow deferred.',
            )
        borrowed = borrow_audiobook_from_title_page(page, matched_title, scope=click_scope)
        if borrowed == CIRC_LOAN_CAP:
            return hold_result(
                HOLD_DEFERRED, matched_title, matched_author,
                'Available now; loan limit reached, borrow deferred.',
            )
        if borrowed:
            return hold_result(
                HOLD_BORROWED, matched_title, matched_author,
                'Available now — borrowed instead of placing a hold.',
            )
        return hold_result(
            HOLD_AVAILABLE_NOW, matched_title, matched_author,
            'Available now, but Borrow did not complete.',
        )
    if action != HOLD_CAN_PLACE:
        print(f"  Could not tell how to hold '{matched_title}' ({action}).")
        save_snapshot(page, "hold_action_unknown")
        return hold_result(HOLD_UNKNOWN, matched_title, matched_author, body[:240])

    return _place_hold_on_tile(page, click_scope, tile, matched_title, matched_author, hold_guard)


def tile_on_holds_shelf(tile):
    """True when the search tile says "On your holds shelf." (already held, e.g. at a partner library)."""
    if tile is None:
        return False
    try:
        return 'on your holds shelf' in normalize_text(tile.inner_text(timeout=2000) or '').lower()
    except Exception:
        return False


def _may_open_hold(hold_guard):
    check = getattr(hold_guard, 'may_open_hold', None)
    return check() if callable(check) else hold_guard()


def _place_hold_on_tile(page, click_scope, tile, matched_title, matched_author, hold_guard=None):
    """Click Place Hold in click_scope (a result tile or the title page) and confirm it.

    Checks hold_guard first and again on the hold sheet. Returns a hold_result
    with placed, deferred_hold_reserved, or failed.
    """
    if isinstance(hold_guard, HoldBudget):
        hold_guard.already_held = tile_on_holds_shelf(tile)
        hold_guard.pending = None
    if isinstance(hold_guard, HoldBudget) and hold_guard.already_held:
        _may_open_hold(hold_guard)
        return hold_result(HOLD_ALREADY_ON_HOLD, matched_title, matched_author, 'On your holds shelf.')
    if hold_guard is not None and not _may_open_hold(hold_guard):
        print(f"  Not placing a hold on '{matched_title}': deferred by the hold guard.")
        return hold_result(HOLD_DEFERRED_HOLDS, matched_title, matched_author, 'hold slot reserved')
    print(f"Clicking Place Hold for '{matched_title}'...")
    if not _click_first_visible_selector(click_scope, LIBBY_PLACE_HOLD_SELECTORS):
        print(f"  Place Hold control was not clickable for '{matched_title}'.")
        save_snapshot(page, "place_hold_missing")
        return hold_result(HOLD_FAILED, matched_title, matched_author, 'Place Hold control not found.')
    try:
        page.wait_for_load_state('networkidle', timeout=PLAYWRIGHT_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        pass
    time.sleep(2)
    save_snapshot(page, "after_place_hold_click")
    confirmed = _confirm_circ_action(page, 'hold', hold_guard=hold_guard)
    save_snapshot(page, "after_hold_confirm")
    if confirmed == CIRC_HOLD_RESERVED:
        return hold_result(HOLD_DEFERRED_HOLDS, matched_title, matched_author, 'hold slot reserved')
    if confirmed == CIRC_HOLDS_LIMIT:
        save_snapshot(page, "holds_limit_refused")
        return hold_result(HOLD_LIMIT_REFUSED, matched_title, matched_author,
                           "Libby refused the hold: the card has reached its holds limit.")

    wait_sec = min(30, PLAYWRIGHT_TIMEOUT_MS / 1000.0)
    deadline = time.time() + wait_sec
    retries_left = 2
    while time.time() < deadline:
        if circ_holds_limit_reached(page):
            print(f"  Libby refused the hold on '{matched_title}': the card has reached its holds limit.")
            if isinstance(hold_guard, HoldBudget):
                hold_guard.note_limit_reached()
            save_snapshot(page, "holds_limit_refused")
            return hold_result(HOLD_LIMIT_REFUSED, matched_title, matched_author,
                               "Libby refused the hold: the card has reached its holds limit.")
        retried = retry_after_circ_error(page, 'hold', retries_left, hold_guard=hold_guard)
        if retried:
            retries_left -= 1
            if retried == CIRC_HOLD_RESERVED:
                return hold_result(HOLD_DEFERRED_HOLDS, matched_title, matched_author, 'hold slot reserved')
            if retried == CIRC_HOLDS_LIMIT:
                save_snapshot(page, "holds_limit_refused")
                return hold_result(HOLD_LIMIT_REFUSED, matched_title, matched_author,
                                   "Libby refused the hold: the card has reached its holds limit.")
            deadline = time.time() + wait_sec
            continue
        if _hold_placed_now(page, tile):
            print(f"Hold placed: '{matched_title}'.")
            if isinstance(hold_guard, HoldBudget):
                hold_guard.note_placed()
            return hold_result(HOLD_PLACED, matched_title, matched_author)
        time.sleep(0.5)
    print(f"Timed out waiting for the hold on '{matched_title}' to confirm.")
    save_snapshot(page, "hold_timeout")
    return hold_result(HOLD_FAILED, matched_title, matched_author, 'Hold confirmation timed out.')


# LIVE TEST: Return on a loan tile or title page, and the overflow menu that
# sometimes hides it. Confirmation is button.circ-confirm-button, same as borrow.
LIBBY_RETURN_SELECTORS = (
    'a[href*="/return"]',  # LIVE TEST — parallel to /borrow and /hold
    'button:has-text("Return Title")',  # LIVE TEST
    'a:has-text("Return Title")',  # LIVE TEST
    'button:has-text("Return to Library")',  # LIVE TEST
    'a:has-text("Return to Library")',  # LIVE TEST
    'button:has-text("Return")',  # LIVE TEST
    'a:has-text("Return")',  # LIVE TEST
)
LIBBY_LOAN_MENU_SELECTORS = (
    'button[aria-label*="More"]',  # LIVE TEST
    'button[aria-label*="Options"]',  # LIVE TEST
    'button.title-tile-overflow',  # LIVE TEST
)


def _loan_entries(page):
    """Audiobook loans on the shelf as {title, author, index, title_id}."""
    titles, authors = collect_shelf_audiobook_loans(page)
    tiles = audiobook_loan_tiles(page)
    entries = []
    for index, (title, author) in enumerate(zip(titles, authors)):
        title_id = ''
        try:
            title_id = extract_title_id_from_tile(tiles.nth(index)) or ''
        except Exception:
            pass
        entries.append({'title': title, 'author': author, 'index': index, 'title_id': title_id})
    return entries


@mutates_account('return a loan')
def return_audiobook_loan(page, title, author='', media_id=None):
    """Return one checked-out audiobook from the shelf.

    Shelf, then the matching loan, then Return and the circ confirm button.
    Returns True when Libby says the title was returned or the loan tile is
    gone. More than one match is left untouched. With media_id only that
    OverDrive edition's loan is returned (used when several editions are on loan).

    LIVE TEST: Return link and the loan overflow menu. See LIBBY_RETURN_SELECTORS.
    """
    print(f"Returning audiobook loan '{title}'" + (f" by {author}" if author else "") + "...")
    if not navigate_to_shelf(page):
        return False
    matches = _matching_shelf_rows(_loan_entries(page), title, author, media_id)
    if not matches:
        print(f"  No borrowed audiobook matching '{title}' to return.")
        return False
    if len(matches) > 1:
        print(f"  {len(matches)} loans match '{title}'. Not returning one at random.")
        for row in matches:
            print(f"    - {row.get('title')} — {row.get('author')}")
        return False

    match = matches[0]
    tile = audiobook_loan_tiles(page).nth(match['index'])
    matched_title = match.get('title') or title
    matched_author = match.get('author') or author

    clicked = _click_first_visible_selector(tile, LIBBY_RETURN_SELECTORS)
    if not clicked and _click_first_visible_selector(tile, LIBBY_LOAN_MENU_SELECTORS):
        time.sleep(1)
        clicked = _click_first_visible_selector(page, LIBBY_RETURN_SELECTORS)
    if not clicked:
        print(f"  Opening '{matched_title}' to find Return...")
        try:
            link = tile.locator('a.title-tile-action')
            if link.count():
                link.first.click(timeout=PLAYWRIGHT_TIMEOUT_MS)
            else:
                tile.click(timeout=PLAYWRIGHT_TIMEOUT_MS)
        except Exception as e:
            print(f"  Could not open the loan tile: {e}")
            save_snapshot(page, "return_open_failed")
            return False
        try:
            page.wait_for_load_state('networkidle', timeout=PLAYWRIGHT_TIMEOUT_MS)
        except PlaywrightTimeoutError:
            pass
        time.sleep(2)
        save_snapshot(page, "loan_title_for_return")
        clicked = _click_first_visible_selector(page, LIBBY_RETURN_SELECTORS)
    if not clicked:
        print(f"  LIVE TEST: no Return control for '{matched_title}'.")
        save_snapshot(page, "return_control_missing")
        return False

    try:
        page.wait_for_load_state('networkidle', timeout=PLAYWRIGHT_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        pass
    time.sleep(2)
    save_snapshot(page, "after_return_click")
    _confirm_circ_action(page, 'return')
    save_snapshot(page, "after_return_confirm")

    wait_sec = min(30, PLAYWRIGHT_TIMEOUT_MS / 1000.0)
    deadline = time.time() + wait_sec
    while time.time() < deadline:
        labels, body = collect_title_action_labels(page)
        if return_success_text(labels, body):
            print(f"Returned '{matched_title}'.")
            return True
        time.sleep(0.5)

    if not navigate_to_shelf(page):
        print(f"  Could not re-open the shelf to confirm '{matched_title}' was returned.")
        return False
    still = _matching_shelf_rows(_loan_entries(page), matched_title, matched_author, media_id)
    if still:
        print(f"  '{matched_title}' is still on the loans shelf.")
        save_snapshot(page, "return_still_loaned")
        return False
    print(f"Returned '{matched_title}' (loan tile is gone).")
    return True


# LIVE TEST: cancelling a hold from its shelf tile. Libby's hold tile shows
# "Manage Hold" or an overflow menu; the hold's title page shows "Cancel Hold".
# These selectors mirror the Return flow and have not been run against a
# signed-in session.
LIBBY_CANCEL_HOLD_SELECTORS = (
    'a[href*="/cancel-hold"]',  # LIVE TEST
    'a[href*="cancelhold"]',  # LIVE TEST
    'button:has-text("Cancel Hold")',  # LIVE TEST
    'a:has-text("Cancel Hold")',  # LIVE TEST
    'button:has-text("Cancel hold")',  # LIVE TEST
    'button:has-text("Remove Hold")',  # LIVE TEST
    'a:has-text("Remove Hold")',  # LIVE TEST
)
LIBBY_HOLD_MENU_SELECTORS = (
    'button:has-text("Manage Hold")',  # LIVE TEST
    'a:has-text("Manage Hold")',  # LIVE TEST
) + LIBBY_LOAN_MENU_SELECTORS
LIBBY_CANCEL_HOLD_CONFIRM_SELECTORS = (
    'button.circ-confirm-button',  # LIVE TEST — same confirm button as borrow/return
    'button:has-text("Cancel Hold")',  # LIVE TEST — dialog button repeats the action
    'button:has-text("Yes")',  # LIVE TEST
)


def _hold_entries(page):
    """Audiobook hold tiles on the shelf as {title, author, index, title_id}."""
    titles, authors = collect_shelf_audiobook_holds(page)
    tiles = audiobook_hold_tiles(page)
    entries = []
    for index, (title, author) in enumerate(zip(titles, authors)):
        title_id = ''
        try:
            title_id = extract_title_id_from_tile(tiles.nth(index)) or ''
        except Exception:
            pass
        entries.append({'title': title, 'author': author, 'index': index, 'title_id': title_id})
    return entries


def _matching_shelf_rows(rows, title, author='', media_id=None):
    """Rows for one book; with media_id only that OverDrive edition."""
    if media_id:
        by_id = [row for row in rows if str(row.get('title_id') or '') == str(media_id)]
        if by_id:
            return by_id
        if any(row.get('title_id') for row in rows):
            return []  # ids are readable and none is this edition
    return matching_entries(rows, title, author)


@mutates_account('cancel a hold')
def cancel_audiobook_hold(page, title, author='', media_id=None):
    """Cancel one audiobook hold from the shelf.

    Shelf, then the matching hold tile (by OverDrive id when given), then
    Cancel Hold and its confirm button. Returns True when the hold is gone
    afterwards (or was already gone), False when it is still there or the
    control was not found. Without media_id, more than one matching hold
    is left untouched.

    LIVE TEST: see LIBBY_CANCEL_HOLD_SELECTORS / LIBBY_HOLD_MENU_SELECTORS.
    """
    label = f"'{title}'" + (f" (OverDrive {media_id})" if media_id else '')
    print(f"Cancelling audiobook hold {label}...")
    if not navigate_to_shelf(page):
        return False
    matches = _matching_shelf_rows(_hold_entries(page), title, author, media_id)
    if not matches:
        print(f"  No hold matching {label} on the shelf. Nothing to cancel.")
        return True
    if len(matches) > 1:
        print(f"  {len(matches)} holds match {label}. Not cancelling one at random.")
        return False

    tile = audiobook_hold_tiles(page).nth(matches[0]['index'])
    clicked = _click_first_visible_selector(tile, LIBBY_CANCEL_HOLD_SELECTORS)
    if not clicked and _click_first_visible_selector(tile, LIBBY_HOLD_MENU_SELECTORS):
        time.sleep(1)
        clicked = _click_first_visible_selector(page, LIBBY_CANCEL_HOLD_SELECTORS)
    if not clicked:
        print(f"  Opening {label} to find Cancel Hold...")
        try:
            link = tile.locator('a.title-tile-action')
            if link.count():
                link.first.click(timeout=PLAYWRIGHT_TIMEOUT_MS)
            else:
                tile.click(timeout=PLAYWRIGHT_TIMEOUT_MS)
        except Exception as e:
            print(f"  Could not open the hold tile: {e}")
            save_snapshot(page, "cancel_hold_open_failed")
            return False
        try:
            page.wait_for_load_state('networkidle', timeout=PLAYWRIGHT_TIMEOUT_MS)
        except PlaywrightTimeoutError:
            pass
        time.sleep(2)
        clicked = _click_first_visible_selector(page, LIBBY_CANCEL_HOLD_SELECTORS)
    if not clicked:
        print(f"  LIVE TEST: no Cancel Hold control for {label}.")
        save_snapshot(page, "cancel_hold_control_missing")
        return False

    time.sleep(1)
    deadline = time.time() + min(10, PLAYWRIGHT_TIMEOUT_MS / 1000.0)
    while time.time() < deadline:
        if _click_first_visible_selector(page, LIBBY_CANCEL_HOLD_CONFIRM_SELECTORS):
            break
        time.sleep(0.5)
    try:
        page.wait_for_load_state('networkidle', timeout=PLAYWRIGHT_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        pass
    time.sleep(2)
    save_snapshot(page, "after_cancel_hold")

    if not navigate_to_shelf(page):
        print(f"  Could not re-open the shelf to confirm {label} was cancelled.")
        return False
    if _matching_shelf_rows(_hold_entries(page), title, author, media_id):
        print(f"  {label} is still on the holds shelf.")
        save_snapshot(page, "cancel_hold_still_there")
        return False
    print(f"Cancelled hold {label}.")
    return True


def prompt_borrow_hold(page, preferred_title=''):
    """Text menu: borrow a hold from the shelf, or leave the browser open for a manual tap.

    Returns the borrowed title string on success, or None if the user cancels / borrows manually.
    """
    titles, _ = collect_shelf_audiobook_holds(page)
    if not titles:
        print("No audiobook holds found on the shelf.")
        return None

    tiles = audiobook_hold_tiles(page)
    print("\nAudiobook holds (must borrow before downloading):")
    preferred_index = None
    for i, title in enumerate(titles):
        status = ''
        try:
            status = hold_status_from_tile(tiles.nth(i))
        except Exception:
            pass
        marker = ''
        if preferred_title and title_matches(preferred_title, title):
            preferred_index = i
            marker = '  ← matched'
        extra = f" — {status}" if status else ''
        print(f"  {i + 1}. {title}{extra}{marker}")
    print("  M. Leave browser open so you can borrow manually")

    default_hint = ''
    if preferred_index is not None:
        default_hint = f" [{preferred_index + 1}]"
    elif len(titles) == 1:
        default_hint = " [1]"
        preferred_index = 0

    while True:
        try:
            choice = input(
                f"Enter hold number to borrow{default_hint}, or M for manual: "
            ).strip()
        except EOFError:
            print("(No interactive stdin; leaving browser open is not available.)")
            return None

        if not choice:
            if preferred_index is not None:
                choice = str(preferred_index + 1)
            else:
                pause_browser_for_manual_borrow()
                return None

        if choice.lower() == 'm':
            pause_browser_for_manual_borrow()
            return None

        try:
            idx = int(choice) - 1
        except ValueError:
            print("Invalid input. Enter a hold number or M.")
            continue

        if not (0 <= idx < len(titles)):
            print("Invalid choice. Enter a hold number from the list, or M.")
            continue

        title = titles[idx]
        tile = tiles.nth(idx)
        if borrow_audiobook_hold(page, tile, title):
            return title
        print("Borrow did not complete. Pick another hold, try again, or choose M.")


def explain_hold_not_borrowed(title, hold_status='', page=None):
    """Tell the user their audiobook hold must be borrowed before download.

    If page is provided, offer the in-script borrow menu; otherwise leave the
    browser open for a manual Borrow tap.
    """
    print(f"\nCannot download '{title}': it is on your holds shelf, not borrowed yet.")
    if hold_status:
        print(f"Libby status: {hold_status}")
    if page is not None:
        borrowed = prompt_borrow_hold(page, preferred_title=title)
        return borrowed  # title string on success, None if cancelled
    print("Borrow it in Libby first (tap 'Borrow' on the shelf or in title details),")
    print("then re-run this script once the tile shows 'Open Audiobook'.")
    pause_browser_for_manual_borrow()
    return None


def title_matches(requested, candidate):
    """Case-insensitive substring match between a requested title and a shelf title."""
    if not requested or not candidate:
        return False
    req = requested.lower()
    cand = candidate.lower()
    return req in cand or cand in req


# Outcomes from place_audiobook_hold / classify_libby_title_actions.
HOLD_PLACED = 'placed'
HOLD_ALREADY_ON_HOLD = 'already_on_hold'
HOLD_ALREADY_BORROWED = 'already_borrowed'
HOLD_NOT_OWNED = 'not_owned'
HOLD_AVAILABLE_NOW = 'available_now'
HOLD_BORROWED = 'borrowed'
HOLD_NOT_FOUND = 'not_found'
HOLD_AMBIGUOUS = 'ambiguous'
HOLD_FAILED = 'failed'
HOLD_UNKNOWN = 'unknown'
HOLD_CAN_PLACE = 'can_place'
HOLD_DEFERRED = 'deferred_loan_cap'
HOLD_DEFERRED_HOLDS = 'deferred_hold_reserved'
HOLD_LIMIT_REFUSED = 'holds_limit_refused'
HOLD_MULTIPLE = 'multiple_editions'  # several editions match; see _handle_multiple_editions


def hold_result(status, title='', author='', detail=''):
    """Structured result for place_audiobook_hold. No Playwright objects."""
    return {
        'status': status,
        'title': title or '',
        'author': author or '',
        'detail': detail or '',
    }


def _author_tokens(name):
    """Name tokens, lowercased, with a file-as comma flipped into the same set."""
    name = normalize_text(name).lower()
    if not name:
        return []
    if ',' in name:
        last, _, rest = name.partition(',')
        raw = rest.split() + last.split()
    else:
        raw = name.split()
    return [part.strip('.') for part in raw if part.strip('.')]


def author_last_name(name):
    """Last token of a display name, or the surname before a comma in file-as form."""
    name = normalize_text(name).lower()
    if not name:
        return ''
    if ',' in name:
        name = name.split(',', 1)[0].strip()
    parts = name.split()
    return parts[-1] if parts else ''


def author_matches(requested, candidate):
    """True when candidate is the requested author, or when no author was given.

    'Le Guin, Ursula K.' matches 'Ursula K. Le Guin'. A shared surname is not
    enough when the other name tokens differ ('Frank Herbert' vs 'Brian Herbert').
    A surname alone ('Herbert') matches a full name with that surname.
    An empty candidate does not satisfy a requested author.
    """
    if not requested:
        return True
    if not candidate:
        return False
    req = normalize_text(requested).lower()
    cand = normalize_text(candidate).lower()
    if req == cand or req in cand or cand in req:
        return True
    req_last = author_last_name(requested)
    cand_last = author_last_name(candidate)
    if not req_last or req_last != cand_last:
        return False
    req_tokens = set(_author_tokens(requested))
    cand_tokens = set(_author_tokens(candidate))
    if len(req_tokens) <= 1 or len(cand_tokens) <= 1:
        return True
    return bool((req_tokens & cand_tokens) - {req_last})


def titles_equivalent(requested, candidate):
    """True when two titles match after case and punctuation are stripped."""
    def _norm(value):
        return re.sub(r'[^a-z0-9]+', ' ', normalize_text(value).lower()).strip()
    left, right = _norm(requested), _norm(candidate)
    return bool(left) and left == right


def matching_entries(entries, title, author=''):
    """Shelf rows whose title matches. Prefer an author match when one was given.

    A row with a blank author stays eligible only when no row has a matching
    author. Shelf tiles sometimes omit the creator line.
    """
    title_hits = [entry for entry in entries if title_matches(title, entry.get('title', ''))]
    if not author or not title_hits:
        return title_hits
    authored = [
        entry for entry in title_hits
        if entry.get('author') and author_matches(author, entry.get('author', ''))
    ]
    if authored:
        return authored
    return [entry for entry in title_hits if not entry.get('author')]


# Per-book edition choices, shared with libby_sync's in-memory state["editions"]
# (the same dict object, set at the start of a sync pass). Keys are
# book_sync_key values such as "the unwanteds|mcmann"; values are
# {"media_id": "534859", "chosen_at": ..., "note": ...}.
BOOK_EDITIONS = {}


def set_book_editions(editions):
    """Point edition lookups at the sync state's editions dict (kept by reference)."""
    global BOOK_EDITIONS
    BOOK_EDITIONS = editions if isinstance(editions, dict) else {}


def resolve_edition_override(title, author='', cfg=None, editions=None):
    """OverDrive media id chosen for this Goodreads title, and where it came from.

    Returns ('534859', 'book record') or ('534859', 'config') or ('', '').
    Order: 1. the book's own record (the "editions" section of the sync state,
    keyed like "the unwanteds|mcmann"), 2. the LIBBY_EDITION_OVERRIDES map in
    the config file (a fallback for bulk or shared setups), 3. nothing, which
    leaves normal matching.
    """
    title_key = re.sub(r'[^a-z0-9]+', ' ', normalize_text(title).lower()).strip()
    last = author_last_name(author) if author else ''
    book_key = f'{title_key}|{last}'
    editions = BOOK_EDITIONS if editions is None else editions
    record = editions.get(book_key) if isinstance(editions, dict) else None
    if isinstance(record, dict):
        media_id = str(record.get('media_id') or '').strip()
    else:
        media_id = str(record or '').strip() if record else ''
    if media_id:
        return media_id, 'book record'
    cfg = config if cfg is None else cfg
    overrides = (cfg or {}).get('LIBBY_EDITION_OVERRIDES') if isinstance(cfg, dict) else None
    if not isinstance(overrides, dict):
        return '', ''
    wanted = {book_key, title_key, normalize_text(title).lower()}
    for key, value in overrides.items():
        k = normalize_text(str(key)).lower()
        k_norm = re.sub(r'[^a-z0-9|]+', ' ', k).strip()
        if k in wanted or k_norm in wanted or re.sub(r'\s*\|\s*', '|', k_norm) in wanted:
            media_id = str(value).strip()
            if media_id:
                return media_id, 'config'
    return '', ''


def edition_override_for(title, author='', cfg=None):
    """OverDrive media id chosen for this Goodreads title, or ''.

    See resolve_edition_override for the precedence (book record, then config).
    """
    return resolve_edition_override(title, author, cfg)[0]


EDITION_LOG_PREFIX = '[edition]'


def edition_log(message):
    """One auditable line about an edition choice, hold, grant, or cancellation."""
    print(f"{EDITION_LOG_PREFIX} {message}")


def matching_audiobook_editions(results, title, author=''):
    """Every audiobook row that matches the title and author equally well.

    Same rules as pick_audiobook_search_result (exact title first, then the
    looser contains match), but returns all of them instead of refusing.
    Rows with the same OverDrive id are listed once.
    """
    audiobooks = [row for row in results if (row.get('format') or '') == 'audiobook']

    def _author_ok(row):
        if not author:
            return True
        return author_matches(author, row.get('author', ''))

    rows = [
        row for row in audiobooks
        if titles_equivalent(title, row.get('title', '')) and _author_ok(row)
    ]
    if not rows:
        rows = [
            row for row in audiobooks
            if title_matches(title, row.get('title', '')) and _author_ok(row)
        ]
    seen = set()
    unique = []
    for row in rows:
        media_id = str(row.get('title_id') or '')
        if media_id and media_id in seen:
            continue
        if media_id:
            seen.add(media_id)
        unique.append(row)
    return unique


def _tile_action(page, tile):
    if tile is not None:
        labels, body = wait_for_tile_actions(tile)
    else:
        labels, body = collect_title_action_labels(page)
    return classify_libby_title_actions(labels, body), labels, body


def _fresh_edition_tile(page, query, media_id):
    """Run the search again and return the result tile for one OverDrive id, or None.

    Placing a hold can leave the results page, so later editions are found
    again by id instead of reusing a stale tile.
    """
    if not query or not media_id:
        return None
    readiness, filtered = _run_one_search(page, query)
    if readiness != 'results':
        return None
    scope = _search_result_scope(page)
    if scope is None:
        return None
    for entry in collect_libby_search_entries(page, audiobook_filter_applied=filtered):
        if str(entry.get('title_id') or '') == str(media_id):
            return scope.locator('.title-tile').nth(entry['index'])
    return None


def _handle_multiple_editions(page, title, author, editions, allow_borrow=True, hold_guard=None):
    """Automatic edition policy when several audiobook editions match.

    1. If any edition is available now, borrow the first one (unless the loan
       reserve or loan cap says no, which defers it as for a single edition).
    2. Otherwise place a hold on every edition that accepts one, checking the
       hold reserve (hold_guard) before each. Editions that do not fit are
       reported as deferred so a later pass can place them.
    An edition that is already borrowed is returned as already_borrowed.

    The result is a hold_result plus media_ids (all / held / placed /
    deferred / unholdable / failed) and, for a borrow, media_id.
    """
    ids = [str(e.get('title_id') or '') for e in editions]
    classified = []
    for entry in editions:
        action, _labels, _body = _tile_action(page, entry.get('_tile'))
        classified.append((entry, action))
    edition_log(
        f"'{title}': {len(editions)} matching audiobook editions: "
        + ', '.join(f"OverDrive {str(e.get('title_id') or '?')} ({a})" for e, a in classified)
    )
    summary = {'all': ids, 'held': [], 'placed': [], 'deferred': [], 'unholdable': [], 'failed': []}

    def _result(status, entry=None, detail=''):
        result = hold_result(
            status,
            (entry or {}).get('title') or title,
            (entry or {}).get('author') or author,
            detail,
        )
        result['media_ids'] = summary
        if entry is not None:
            result['media_id'] = str(entry.get('title_id') or '')
        return result

    for entry, action in classified:
        if action == HOLD_ALREADY_BORROWED:
            edition_log(f"'{title}': OverDrive {entry.get('title_id')} is already borrowed; using it.")
            return _result(HOLD_ALREADY_BORROWED, entry, 'An edition is already borrowed.')

    available = [entry for entry, action in classified if action == HOLD_AVAILABLE_NOW]
    if available:
        entry = available[0]
        media_id = str(entry.get('title_id') or '')
        if not allow_borrow:
            edition_log(
                f"'{title}': OverDrive {media_id} is available now, but the loan slot is reserved; "
                "deferring the borrow."
            )
            return _result(HOLD_DEFERRED, entry, 'Available now; loan limit reached, borrow deferred.')
        edition_log(f"choice: '{title}' -> OverDrive {media_id}, the first edition available now. Borrowing.")
        borrowed = borrow_audiobook_from_title_page(
            page, entry.get('title') or title, scope=entry.get('_tile'),
        )
        if borrowed == CIRC_LOAN_CAP:
            edition_log(f"'{title}': loan limit reached on the borrow sheet; OverDrive {media_id} deferred.")
            return _result(HOLD_DEFERRED, entry, 'Available now; loan limit reached, borrow deferred.')
        if borrowed:
            return _result(HOLD_BORROWED, entry, 'Available now — borrowed the first available edition.')
        return _result(HOLD_AVAILABLE_NOW, entry, 'Available now, but Borrow did not complete.')

    first_action_done = False
    query = (editions[0] if editions else {}).get('_query') or ''
    for entry, action in classified:
        media_id = str(entry.get('title_id') or '')
        matched_title = entry.get('title') or title
        matched_author = entry.get('author') or author
        tile = entry.get('_tile')
        if action == HOLD_ALREADY_ON_HOLD:
            summary['held'].append(media_id)
            continue
        if action != HOLD_CAN_PLACE:
            edition_log(f"'{title}': OverDrive {media_id} does not take a hold right now ({action}); skipping it.")
            summary['unholdable'].append(media_id)
            continue
        if hold_guard is not None and not _may_open_hold(hold_guard):
            edition_log(f"'{title}': hold on OverDrive {media_id} deferred; it would use the reserved hold slot.")
            summary['deferred'].append(media_id)
            continue
        if first_action_done and media_id:
            # The page may have moved on after the last hold; find this edition again.
            fresh = _fresh_edition_tile(page, query, media_id)
            if fresh is None:
                edition_log(f"'{title}': OverDrive {media_id} was not found again in the results; retrying next pass.")
                summary['failed'].append(media_id)
                continue
            tile = fresh
            action, _labels, _body = _tile_action(page, tile)
            if action == HOLD_ALREADY_ON_HOLD:
                summary['held'].append(media_id)
                continue
            if action != HOLD_CAN_PLACE:
                edition_log(f"'{title}': OverDrive {media_id} does not take a hold right now ({action}); skipping it.")
                summary['unholdable'].append(media_id)
                continue
        first_action_done = True
        result = _place_hold_on_tile(page, tile if tile is not None else page, tile,
                                     matched_title, matched_author, hold_guard)
        status = result.get('status')
        if status == HOLD_PLACED:
            edition_log(f"hold placed: '{title}' OverDrive {media_id}.")
            summary['placed'].append(media_id)
            summary['held'].append(media_id)
        elif status == HOLD_DEFERRED_HOLDS:
            edition_log(f"'{title}': hold on OverDrive {media_id} deferred; it would use the reserved hold slot.")
            summary['deferred'].append(media_id)
        else:
            edition_log(f"'{title}': hold on OverDrive {media_id} did not complete ({status}); retrying next pass.")
            summary['failed'].append(media_id)

    if summary['held']:
        detail = f"holds on {len(summary['held'])} of {len(ids)} editions"
        status = HOLD_PLACED if summary['placed'] else HOLD_ALREADY_ON_HOLD
        return _result(status, None, detail)
    if summary['deferred']:
        return _result(HOLD_DEFERRED_HOLDS, None, 'hold slot reserved')
    if summary['failed']:
        return _result(HOLD_FAILED, None, 'No edition hold could be placed.')
    return _result(HOLD_UNKNOWN, None, 'No edition accepts a hold.')


def pick_audiobook_search_result(results, title, author=''):
    """Choose one audiobook search row.

    ``results`` are dicts with title, author, format ('audiobook' or other),
    and index. Ebook rows are ignored. Returns ``(row_or_None, status)``
    where status is ``match``, ``not_found``, or ``ambiguous``.
    """
    audiobooks = [row for row in results if (row.get('format') or '') == 'audiobook']

    def _author_ok(row):
        if not author:
            return True
        return author_matches(author, row.get('author', ''))

    exact = [
        row for row in audiobooks
        if titles_equivalent(title, row.get('title', '')) and _author_ok(row)
    ]
    if len(exact) == 1:
        return exact[0], 'match'
    if len(exact) > 1:
        return None, HOLD_AMBIGUOUS
    fuzzy = [
        row for row in audiobooks
        if title_matches(title, row.get('title', '')) and _author_ok(row)
    ]
    if len(fuzzy) == 1:
        return fuzzy[0], 'match'
    if len(fuzzy) > 1:
        return None, HOLD_AMBIGUOUS
    return None, HOLD_NOT_FOUND


def _labels_have(labels, *needles):
    for label in labels or []:
        low = normalize_text(label).lower()
        for needle in needles:
            if needle.lower() in low:
                return True
    return False


def _borrow_action_labels(labels):
    """Visible labels that are a Borrow button, not a 'Ready to borrow!' status."""
    hits = []
    for label in labels or []:
        low = normalize_text(label).lower()
        if not low or 'place hold' in low or 'ready to borrow' in low:
            continue
        if low == 'borrow' or low.startswith('borrow '):
            hits.append(label)
    return hits


def classify_libby_title_actions(labels, body_text=''):
    """Classify the open Libby title page from visible button text.

    ``labels`` are visible button and link strings. ``body_text`` is the
    action region's visible text. Does not decide not_found (that is a
    search miss). Returns a HOLD_* status, or HOLD_CAN_PLACE when Place Hold
    is the control to click.

    'ready to borrow' alone is a hold-status whisper, not an available copy.
    A label whose text is 'Borrow' (or starts with 'Borrow ') is available now.
    """
    labels = list(labels or [])
    text = normalize_text(body_text).lower()
    combined = ' '.join([text] + [normalize_text(label).lower() for label in labels])
    has_place = _labels_have(labels, 'place hold')
    borrow_actions = _borrow_action_labels(labels)

    if borrow_actions:
        return HOLD_AVAILABLE_NOW
    if has_place:
        return HOLD_CAN_PLACE

    on_hold_phrases = (
        'on hold',
        'wait list',
        'waiting list',
        'cancel hold',
        'suspend hold',
        'manage hold',
        "you're number",
        'you are number',
    )
    if any(phrase in combined for phrase in on_hold_phrases):
        return HOLD_ALREADY_ON_HOLD
    if (
        _labels_have(labels, 'open audiobook', 'return title', 'return to library')
        or 'borrowed until' in combined
    ):
        return HOLD_ALREADY_BORROWED

    not_owned_phrases = (
        'not available from your library',
        "isn't available from your library",
        'is not available from your library',
        'not owned by your library',
        'unavailable at your library',
        'recommend to library',
        'recommend this title',
        'notify me',
        'request this title',
        'deep search',
    )
    if any(phrase in combined for phrase in not_owned_phrases) or _labels_have(
        labels, 'notify me', 'deep search'
    ):
        return HOLD_NOT_OWNED
    return HOLD_UNKNOWN


def hold_is_ready(status_text):
    """True when a shelf hold status means the copy can be borrowed now."""
    text = normalize_text(status_text).lower()
    if not text:
        return False
    if 'ready' in text and 'borrow' in text:
        return True
    if 'available now' in text:
        return True
    return False


def return_success_text(labels, body_text=''):
    """True when visible copy says the loan was returned.

    The word "Return" on the button itself does not count. "Returned" does.
    """
    combined = ' '.join(
        [normalize_text(body_text).lower()]
        + [normalize_text(label).lower() for label in (labels or [])]
    )
    if re.search(r'\breturned\b', combined):
        return True
    phrases = (
        'return complete',
        'thanks for returning',
    )
    return any(phrase in combined for phrase in phrases)


def normalize_text(text):
    """Collapse Libby's non-breaking spaces and HTML entities into normal spaces."""
    if not text:
        return ""
    return text.replace('\xa0', ' ').replace('&nbsp;', ' ').strip()


def sanitize_filename(name):
    """Remove characters unsafe for paths (colons break Android MTP transfers)."""
    if not name:
        return ""
    sanitized = name.replace(':', '')
    sanitized = re.sub(r'[<>"/\\|?*]', '_', sanitized)
    sanitized = sanitized.strip().strip('.')
    sanitized = re.sub(r'[_\s]+', ' ', sanitized)
    return sanitized.strip()


def extract_title_id_from_tile(tile):
    """Parse Libby title ID from a shelf tile's data-title_* class."""
    try:
        class_attr = tile.get_attribute('class') or ''
        match = re.search(r'data-title_(\d+)', class_attr)
        if match:
            return match.group(1)
    except Exception:
        pass
    return None


def _creator_is_author(role):
    return (role or '').lower() in ('author', 'aut')


def display_name_to_file_as(name):
    """Best-effort 'First Last' -> 'Last, First' when OverDrive fileAs is missing."""
    name = normalize_text(name)
    if not name:
        return ''
    if ',' in name:
        return name
    parts = name.split()
    if len(parts) < 2:
        return name
    return f"{parts[-1]}, {' '.join(parts[:-1])}"


def _best_cover_url_from_item(item):
    """Pick the largest available cover image URL from an OverDrive media object."""
    if not isinstance(item, dict):
        return ''
    covers = item.get('covers') or {}
    if not isinstance(covers, dict):
        return ''
    for key in ('cover510Wide', 'cover300Wide', 'cover150Wide', 'cover'):
        entry = covers.get(key)
        if isinstance(entry, dict):
            href = normalize_text(entry.get('href') or '')
            if href:
                return href
    return ''


def parse_file_as(file_as):
    """Split OverDrive fileAs into Last, Title, First, Middle name parts."""
    file_as = normalize_text(file_as)
    if not file_as:
        return {'last': '', 'title': '', 'first': '', 'middle': ''}
    if ',' not in file_as:
        parts = file_as.split()
        return {'last': parts[-1] if parts else '', 'title': '', 'first': ' '.join(parts[:-1]), 'middle': ''}
    last, _, rest = file_as.partition(',')
    rest = rest.strip()
    rest_parts = rest.split() if rest else []
    return {
        'last': last.strip(),
        'title': '',
        'first': rest_parts[0] if rest_parts else '',
        'middle': ' '.join(rest_parts[1:]) if len(rest_parts) > 1 else '',
    }


def _first_author_from_creators(creators):
    """Return (display_name, file_as) for the first author in a creators list."""
    if not creators:
        return '', ''
    for creator in creators:
        if not isinstance(creator, dict):
            continue
        if not _creator_is_author(creator.get('role')):
            continue
        display = normalize_text(creator.get('name') or '')
        file_as = normalize_text(
            creator.get('fileAs') or creator.get('file_as') or creator.get('sortName') or ''
        )
        if not file_as and display:
            file_as = display_name_to_file_as(display)
        return display, file_as
    return '', ''


def _media_records_from_payload(payload):
    """Yield media/title dicts from assorted OverDrive API response shapes."""
    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict):
                yield item
        return
    if not isinstance(payload, dict):
        return
    for key in ('titles', 'items', 'media', 'products'):
        value = payload.get(key)
        if isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    yield item
            return
    if any(k in payload for k in ('title', 'series', 'creators', 'creator', 'readingOrder', 'detailedSeries')):
        yield payload


def parse_overdrive_media_item(item, title_id=None):
    """Extract Libation-relevant metadata from one OverDrive media object."""
    if not isinstance(item, dict):
        return None

    if title_id is not None:
        item_ids = [
            str(item.get('id', '')),
            str(item.get('crossRefId', '')),
            str(item.get('titleId', '')),
        ]
        if str(title_id) not in item_ids and title_id not in item_ids:
            pass  # still try — bulk responses may use different id fields

    title = normalize_text(item.get('title') or '')
    if not title and isinstance(item.get('title'), dict):
        title_obj = item['title']
        title = normalize_text(title_obj.get('main') or title_obj.get('title') or '')

    series_name = normalize_text(item.get('series') or '')
    if not series_name and isinstance(item.get('series'), dict):
        series_name = normalize_text(item['series'].get('name') or item['series'].get('title') or '')

    series_index = item.get('readingOrder') or item.get('seriesIndex') or item.get('sequence')
    detailed_series = item.get('detailedSeries')
    if isinstance(detailed_series, dict):
        if not series_name:
            series_name = normalize_text(detailed_series.get('seriesName') or detailed_series.get('name') or '')
        if not series_index:
            series_index = detailed_series.get('readingOrder') or detailed_series.get('rank')
    if series_index is not None:
        series_index = normalize_text(str(series_index))

    creators = item.get('creators') or item.get('creator') or []
    if isinstance(creators, dict):
        creators = [creators]
    author_name, author_file_as = _first_author_from_creators(creators)

    if not author_name and isinstance(item.get('primaryCreator'), dict):
        pc = item['primaryCreator']
        if _creator_is_author(pc.get('role')):
            author_name = normalize_text(pc.get('name') or '')
            author_file_as = normalize_text(
                pc.get('fileAs') or pc.get('sortName') or ''
            ) or display_name_to_file_as(author_name)

    if not author_file_as:
        author_file_as = normalize_text(
            item.get('firstCreatorSortName') or ''
        ) or display_name_to_file_as(author_name)

    if not title and not author_name and not series_name:
        return None

    return {
        'title': title,
        'author_name': author_name,
        'author_file_as': author_file_as,
        'series_name': series_name,
        'series_index': series_index or '',
        'cover_url': _best_cover_url_from_item(item),
    }


def parse_overdrive_api_payload(payload, title_id=None):
    """Parse the best matching media record from an OverDrive JSON response."""
    best = None
    for item in _media_records_from_payload(payload):
        parsed = parse_overdrive_media_item(item, title_id=title_id)
        if not parsed:
            continue
        if title_id is not None:
            item_ids = {str(item.get('id', '')), str(item.get('crossRefId', '')), str(item.get('titleId', ''))}
            if str(title_id) in item_ids:
                return parsed
        best = best or parsed
    return best


def _parse_captured_overdrive_responses(captured, title_id=None):
    """Pick the richest metadata record from captured API responses."""
    bulk_parsed = None
    fallback_parsed = None
    for url, payload in captured:
        parsed = parse_overdrive_api_payload(payload, title_id=title_id)
        if not parsed:
            continue
        if '/media/bulk' in url:
            if title_id is None or parsed.get('title'):
                bulk_parsed = parsed
        elif not fallback_parsed:
            fallback_parsed = parsed
    return bulk_parsed or fallback_parsed


def scrape_cover_from_dom(page):
    """DOM fallback: find cover image URL on Libby title details."""
    selectors = (
        'img[src*="od-cdn.com"]',
        '.title-details-cover img',
        '.cover img',
        '[class*="cover"] img',
    )
    for selector in selectors:
        try:
            imgs = page.locator(selector)
            if imgs.count() > 0:
                src = normalize_text(imgs.first.get_attribute('src') or '')
                if src.startswith('http'):
                    return src
        except Exception:
            continue
    return ''


def download_cover_image(cover_url, dest_dir):
    """Download cover art into dest_dir as cover.jpg (or .png/.webp from content-type)."""
    if not cover_url:
        return None
    try:
        response = http_get(cover_url, deadline_s=120, retries=1)
        response.raise_for_status()
        content_type = (response.headers.get('content-type') or '').lower()
        if 'png' in content_type:
            ext = '.png'
        elif 'webp' in content_type:
            ext = '.webp'
        else:
            ext = '.jpg'
        cover_path = os.path.join(dest_dir, f'cover{ext}')
        with open(cover_path, 'wb') as f:
            f.write(response.content)
        print(f"Downloaded cover art to {cover_path}")
        return cover_path
    except Exception as e:
        print(f"Cover art download failed: {e}")
        return None


def scrape_series_from_dom(page):
    """DOM fallback: read series block on Libby title details if API data is missing."""
    series_name = ''
    series_index = ''
    try:
        series_heading = page.locator('h2, h3').filter(has_text=re.compile(r'^Series$', re.I))
        if series_heading.count() > 0:
            block = series_heading.first.locator('xpath=ancestor::div[contains(@class,"block") or contains(@class,"strap")][1]')
            if block.count() == 0:
                block = series_heading.first.locator('xpath=..')
            text = normalize_text(block.first.inner_text())
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            for line in lines:
                if line.lower() == 'series':
                    continue
                num_match = re.match(r'^#?(\d+(?:\.\d+)?)\s+(.+)$', line)
                if num_match and ('★' in line or '☆' in line or '*' in line):
                    series_index = num_match.group(1)
                    series_name = normalize_text(num_match.group(2).replace('★', '').replace('☆', '').replace('*', ''))
                    break
                if not series_name and line.lower() != 'series':
                    series_name = line
    except Exception as e:
        print(f"  [metadata] DOM series scrape failed: {e}")
    return series_name, series_index


def scrape_authors_from_dom(page):
    """DOM fallback: first linked author name on title details."""
    for selector in (
        '.title-details-author a',
        '.biblio-author a',
        '.title-tile-author a',
        '[class*="author"] a',
    ):
        try:
            links = page.locator(selector)
            if links.count() > 0:
                name = normalize_text(links.first.text_content())
                if name:
                    return name, display_name_to_file_as(name)
        except Exception:
            continue
    return '', ''


def build_book_download_dir(base_dir, metadata, fallback_title, fallback_author=''):
    """Libation-style path: {fileAs}/{series}/{n}_{title}/ or {fileAs}/{title}/."""
    title = sanitize_filename(metadata.get('title') or fallback_title)
    author_folder = sanitize_filename(
        metadata.get('author_file_as') or display_name_to_file_as(metadata.get('author_name') or '')
        or fallback_author
    )

    series_name = sanitize_filename(metadata.get('series_name') or '')
    series_index = sanitize_filename(metadata.get('series_index') or '')

    if series_name:
        if series_index:
            book_folder = (
                f"{sanitize_filename(series_index)}_"
                f"{sanitize_filename(metadata.get('title') or fallback_title)}"
            )
        else:
            book_folder = title
        parts = [base_dir]
        if author_folder:
            parts.append(author_folder)
        parts.extend([series_name, book_folder])
    else:
        parts = [base_dir]
        if author_folder:
            parts.append(author_folder)
        parts.append(title)

    return os.path.join(*parts)


def fetch_title_metadata(page, tile, fallback_title, fallback_author='', title_id=None):
    """Open title details, capture OverDrive API metadata, return to shelf."""
    if title_id is None:
        title_id = extract_title_id_from_tile(tile)

    captured = []

    def on_response(response):
        url = response.url
        if response.status != 200:
            return
        if 'overdrive.com' not in url:
            return
        if not any(token in url for token in ('media', 'titles', 'products', 'bulk')):
            return
        try:
            payload = response.json()
        except Exception:
            return
        captured.append((url, payload))
        log_only(f"  [metadata] captured API response: {url}")

    page.on('response', on_response)
    metadata = {
        'title': fallback_title,
        'author_name': fallback_author,
        'author_file_as': display_name_to_file_as(fallback_author),
        'series_name': '',
        'series_index': '',
        'cover_url': '',
    }

    try:
        title_link = tile.locator('a.title-tile-action').first
        print(f"Opening title details for metadata (title id={title_id})...")
        title_link.click(timeout=PLAYWRIGHT_TIMEOUT_MS)
        try:
            page.wait_for_load_state('networkidle', timeout=PLAYWRIGHT_TIMEOUT_MS)
        except PlaywrightTimeoutError:
            pass
        time.sleep(2)
        save_snapshot(page, 'title_details')

        parsed = _parse_captured_overdrive_responses(captured, title_id=title_id)
        if parsed:
            print("  [metadata] parsed from OverDrive API")
            metadata.update({k: v for k, v in parsed.items() if v})
        else:
            print("  [metadata] no OverDrive API metadata captured; trying DOM fallback.")
            dom_author, dom_file_as = scrape_authors_from_dom(page)
            dom_series, dom_index = scrape_series_from_dom(page)
            dom_cover = scrape_cover_from_dom(page)
            if dom_author:
                metadata['author_name'] = dom_author
                metadata['author_file_as'] = dom_file_as
            if dom_series:
                metadata['series_name'] = dom_series
            if dom_index:
                metadata['series_index'] = dom_index
            if dom_cover:
                metadata['cover_url'] = dom_cover

        print(
            f"  [metadata] author={metadata.get('author_file_as')!r} "
            f"series={metadata.get('series_name')!r} index={metadata.get('series_index')!r}"
        )
    except Exception as e:
        print(f"  [metadata] title details fetch failed ({e}); using shelf fallbacks.")
    finally:
        try:
            page.remove_listener('response', on_response)
        except Exception:
            pass
        try:
            page.go_back()
            try:
                page.wait_for_load_state('networkidle', timeout=PLAYWRIGHT_TIMEOUT_MS)
            except PlaywrightTimeoutError:
                pass
            time.sleep(2)
            if not wait_for_shelf_ready(page):
                raise PlaywrightTimeoutError('shelf was not ready after leaving title details')
        except Exception as e:
            print(f"  [metadata] warning: could not return to shelf cleanly: {e}")

    return metadata

# --- Network Request Handler ---
def handle_request(request):
    """
    Callback function to process intercepted network requests.
    Identifies and downloads audiobook MP3 parts directly using requests library.
    """
    global downloaded_parts, found_parts, max_part_number_found, active_downloads_count, _latest_libby_part_number_trigger, _libby_url_template, _last_seen_part, max_part_number_seen, _trigger_seq

    # Ignore all traffic until we've reached the rewind step. During the player's initial
    # auto-load, Libby fires manifest/resume requests whose part numbers don't reliably
    # match the audio it actually streams, which would mis-pair a CDN download onto the
    # wrong part (e.g. saving Part 5's audio as Part_01.mp3).
    if not downloads_enabled:
        # Still remember the signed URL of any part the player loads early
        # (often Part 1, buffered before the rewind). Nothing is downloaded or
        # accepted here; Step 4 can fetch that part by its own URL later.
        if "listen.libbyapp.com" in request.url:
            early = re.search(r"Part(\d+).mp3\?cmpt=", request.url, re.IGNORECASE)
            if early:
                with active_downloads_lock:
                    _signed_spine_urls.setdefault(int(early.group(1)), request.url)
        return

    # Case 1: Intercept initial Libby part request (contains PartXX.mp3)
    # This request triggers the playback and sets up the session for the CDN download.
    if "listen.libbyapp.com" in request.url:
        part_match = re.search(r"Part(\d+).mp3", request.url, re.IGNORECASE)
        if part_match:
            part_number = int(part_match.group(1))
            with active_downloads_lock:
                # Always note the most recent triggered part (for gap detection) and
                # cache its signed URL / URL template regardless of order.
                _last_seen_part = part_number
                max_part_number_seen = max(max_part_number_seen, part_number)
                _trigger_seq += 1
                if _libby_url_template is None:
                    _libby_url_template = re.sub(r'Part\d+\.mp3\?cmpt=.*', '', request.url)
                    debug_print(f"Captured Libby URL template: {redact_urls(_libby_url_template)}")
                _signed_spine_urls[part_number] = request.url

                # Only accept parts in strict ascending order. This means the player's
                # resume-position jump (e.g. starting mid-book at Part 6) and chapter
                # overshoots are NOT recorded, so they'll be captured "fresh" once we
                # actually reach them in sequence.
                expected = next_expected_part()
                accepted = (part_number == expected)
                if accepted:
                    found_parts.add(part_number)
                    _latest_libby_part_number_trigger = part_number
            if accepted:
                print(f"Detected in-order part trigger: Part {part_number} (accepted for download).")
            else:
                debug_print(f"Ignoring out-of-order Part {part_number} trigger (expected Part {expected}); will capture it when reached in order.")
            # Do NOT attempt to get response body here, as it's typically empty or a redirect trigger.
            # We are just capturing the part number for the subsequent CDN request.
            return # Exit early, this request is just a trigger

    # Case 2: Intercept actual CDN audio request (does NOT contain PartXX.mp3, relies on previous trigger)
    elif "audioclips.cdn.overdrive.com" in request.url:
        if _latest_libby_part_number_trigger is None:
            # Log-only: this fires constantly (every re-buffer of an already-handled
            # part) and would drown out the console output.
            log_only(f"Skipping CDN request {request.url}: No preceding Libby part trigger found. This might be an unrelated CDN asset.")
            return

        part_number = _latest_libby_part_number_trigger
        
        # Check if this part has already been downloaded (based on the latest trigger)
        if part_number in downloaded_parts:
            return
        
        # Get the final URL from the Playwright response object.
        # This ensures we have the correct, potentially redirected, CDN URL.
        response_pw = request.response() 
        if not response_pw:
            debug_print(f"No Playwright response object for CDN audio request (derived Part {part_number}).")
            return

        cdn_audio_url = response_pw.url # Use the final URL from Playwright's response

        # Basic check for media content type from Playwright's response headers
        content_type = response_pw.headers.get("content-type", "")
        if not content_type.startswith("audio/") and not content_type.startswith("video/"):
            debug_print(f"Skipping non-audio CDN request for derived Part {part_number} (content-type: {content_type}).")
            return

        # Proceed with download for the derived part_number using requests library
        file_name = f"Part_{part_number:02d}.mp3"
        file_path = os.path.join(config['_DOWNLOAD_DIR'], file_name)

        # Fast skip: if we already have this part on disk and it's the same size as
        # the remote part, don't re-download it (saves lots of time on reruns/debugging).
        # Probe the remote size cheaply with a 1-byte range request and read the total
        # from the Content-Range header instead of pulling the whole ~35 MB body.
        if os.path.exists(file_path):
            local_size = os.path.getsize(file_path)
            remote_size = None
            try:
                probe_headers = {k: v for k, v in request.headers.items() if k.lower() != "range"}
                probe_headers["Range"] = "bytes=0-0"
                probe = http_get(cdn_audio_url, headers=probe_headers, deadline_s=60, retries=1)
                content_range = probe.headers.get("content-range", "")
                if "/" in content_range:
                    remote_size = int(content_range.rsplit("/", 1)[-1])
                elif probe.headers.get("content-length"):
                    remote_size = int(probe.headers["content-length"])
            except Exception as e:
                print(f"  Size probe for Part {part_number} failed ({redact_urls(e)}); will download normally.")
            if remote_size is not None and local_size == remote_size:
                print(f"Skipping Part {part_number}: already on disk with matching size ({local_size} bytes).")
                with active_downloads_lock:
                    downloaded_parts.add(part_number)
                    max_part_number_found = max(max_part_number_found, part_number)
                    _latest_libby_part_number_trigger = None
                return

        with active_downloads_lock:
            active_downloads_count += 1

        try:
            # Use requests.get() to download the content directly.
            # Copy the original request headers (to carry over session/auth) but force a
            # full download: the browser's audio player often sends a Range header when it
            # seeks/re-buffers, which would make the CDN return a partial (206) fragment.
            # Requesting "bytes=0-" guarantees we always get the complete part from byte 0.
            download_headers = {k: v for k, v in request.headers.items() if k.lower() != "range"}
            download_headers["Range"] = "bytes=0-"
            # Set a timeout for the requests call to prevent indefinite hangs
            download_response = http_get(cdn_audio_url, headers=download_headers, deadline_s=300, retries=2)

            content_length = len(download_response.content)

            # Accept 200 OK or 206 Partial Content (range request) when we have body content
            if (download_response.status_code in (200, 206)) and content_length > 0:
                # Don't overwrite an existing full file with a smaller 206 partial (concurrent requests)
                if os.path.exists(file_path) and content_length < os.path.getsize(file_path):
                    print(f"Skipping {file_name}: already have larger file ({os.path.getsize(file_path)} bytes), this response is {content_length} bytes")
                else:
                    with open(file_path, "wb") as f:
                        f.write(download_response.content)

                    print(f"Part {part_number}: downloaded {content_length} bytes (HTTP {download_response.status_code}).")
                    downloaded_parts.add(part_number)
                    max_part_number_found = max(max_part_number_found, part_number)
                    
                    # Reset the trigger AFTER successfully downloading the corresponding CDN part
                    with active_downloads_lock:
                        _latest_libby_part_number_trigger = None
            else:
                print(f"Part {part_number}: download failed (HTTP {download_response.status_code}, {content_length} bytes).")
                if download_response.status_code == 403:
                    print("  (403 Forbidden: Access denied. This might indicate an issue with session or token.)")
                elif content_length == 0:
                    print("  (Empty response body received. This is unexpected for an actual audio part.)")
        except requests.exceptions.Timeout as e_timeout:
            print(f"Part {part_number}: download timed out: {redact_urls(e_timeout)}")
        except requests.exceptions.RequestException as e:
            print(f"Part {part_number}: download error: {redact_urls(e)}")
        except Exception as e:
            print(f"Part {part_number}: unexpected download error: {redact_urls(e)}")
        finally:
            with active_downloads_lock:
                active_downloads_count -= 1
            

# Global variable for configuration (will be loaded in run())
config = {}

# How the last download_playing_audiobook call ended. A book only counts as
# complete when the player loaded and the forward pass reached the last chapter.
last_download_status = {'player_ready': False, 'reached_end': False}

PLAYER_READY_TIMEOUT_MS = 30000
PLAYER_RELOADS = 2


def wait_for_player_ready(page, reloads=PLAYER_RELOADS, timeout_ms=PLAYER_READY_TIMEOUT_MS):
    """Wait for the player's Next Chapter control. Reload the page when it never shows."""
    for attempt in range(reloads + 1):
        try:
            frame = page.frame_locator('iframe[src*="listen.libbyapp.com"]')
            frame.locator('button[aria-label*="Next Chapter"]').first.wait_for(state='visible', timeout=timeout_ms)
            if attempt:
                print(f"  Player controls appeared after {attempt} reload(s).")
            return True
        except PlaywrightTimeoutError:
            if attempt >= reloads:
                break
            print(f"Player controls did not appear within {timeout_ms // 1000}s; reloading the player ({attempt + 1}/{reloads})...")
            try:
                page.reload(wait_until='domcontentloaded', timeout=PLAYWRIGHT_TIMEOUT_MS * 2)
            except Exception as e:
                if is_closed_target_error(e):
                    raise
                print(f"  Player reload failed: {e}")
            time.sleep(5)
    return False


def seek_search_for_part(page, player_frame, target, lo_px, hi_px, max_probes=20, trigger_timeout_s=12):
    """Binary-search the seekometer tape for ``target``. True when it was accepted.

    Uses the same order gate as the forward pass: only the expected part is
    accepted, so a probe inside ``target`` captures it.
    """
    if lo_px is None or hi_px is None or hi_px <= lo_px:
        return False
    s_lo, s_hi = float(lo_px), float(hi_px)
    probes = 0
    while probes < max_probes and next_expected_part() == target:
        if s_hi - s_lo < 30:
            break
        mid = (s_lo + s_hi) / 2.0
        seq_before = _trigger_seq
        landed_px = seek_tape_to_px(page, player_frame, mid)
        if landed_px is None:
            return False
        probes += 1
        deadline = time.time() + trigger_timeout_s
        while time.time() < deadline and _trigger_seq == seq_before:
            time.sleep(0.25)
        if _trigger_seq != seq_before:
            last_seq = _trigger_seq
            quiet_since = time.time()
            settle_deadline = time.time() + 8
            while time.time() < settle_deadline and (time.time() - quiet_since) < 2.0:
                time.sleep(0.25)
                if _trigger_seq != last_seq:
                    last_seq = _trigger_seq
                    quiet_since = time.time()
        cur = _last_seen_part
        settled = tape_position_px(player_frame)
        if settled is None:
            settled = landed_px
        debug_print(f"  [seek-search] probe {probes}/{max_probes}: tape_px={settled:.0f} -> part {cur} (target {target})")
        if cur < target:
            s_lo = max(s_lo, settled)
        elif cur > target:
            s_hi = min(s_hi, settled)
    return next_expected_part() != target

def download_playing_audiobook(page, book_download_dir, title_metadata, selected_title, selected_author=''):
    """Rewind and download parts for an audiobook whose Libby player is already open.

    config['_DOWNLOAD_DIR'] must already be the book folder. Returns how
    many mp3 files are in that folder. This is the same forward pass the
    interactive shelf flow uses.
    """
    print("Audiobook player opened. Rewinding to beginning...")
    time.sleep(5)
    save_snapshot(page, "player_opened")
    save_debug_screenshot(page, "16_after_audiobook_detail_load.png")

    # Navigate to the beginning of the book so the forward pass starts from Part 1.
    # Recording is gated to strict ascending order (see handle_request), so the
    # resume position that loaded above was ignored; Part 1 will be the first part
    # accepted once the rewind navigation triggers it.
    global downloads_enabled, _latest_libby_part_number_trigger
    last_download_status['player_ready'] = False
    last_download_status['reached_end'] = False
    # Wait for the player to be ready before rewinding, keyed on the Next Chapter
    # button. That button is present throughout the book, whereas Previous Chapter
    # is hidden at the very start. A player that never shows it is reloaded; if it
    # still never loads, stop here instead of mistaking it for the end of the book.
    if not wait_for_player_ready(page):
        print("Player controls never appeared, even after reloading. Not downloading this time.")
        save_snapshot(page, "player_not_ready")
        reset_download_state()
        return 0
    last_download_status['player_ready'] = True
    try:
        player_frame_init = page.frame_locator('iframe[src*="listen.libbyapp.com"]')

        # The initial auto-load (resume position + manifest traffic) is done. Enable
        # the handler now so the rewind navigation's Part 1 trigger is the first
        # thing captured - not the mid-book resume position that loaded above.
        downloads_enabled = True
        print("Rewind step reached: request handler enabled, capturing from Part 1 onward.")

        # If Libby shows a "Recent place" history-back button pointing near the
        # start of the book, click it to jump straight there instead of stepping
        # back one chapter at a time.
        try:
            back_btn = player_frame_init.locator('button.history-bar-back-button')
            if back_btn.count() > 0 and back_btn.first.is_visible():
                place_text = back_btn.first.locator('.place-phrase-visual').first.text_content().strip()
                total_sec = 0
                for segment in place_text.split(':'):
                    total_sec = total_sec * 60 + int(segment)
                if total_sec == 0:
                    print(f"History-back button offers recent place {place_text}; jumping straight to it.")
                    back_btn.first.click(timeout=3000)
                    time.sleep(3)
                else:
                    print(f"History-back button present but points to {place_text}; ignoring it.")
        except Exception as e:
            print(f"History-back shortcut not used: {e}")

        for rewind_i in range(300):
            try:
                click_prev_chapter(player_frame_init, timeout=2000)
                time.sleep(0.5)
            except (PlaywrightTimeoutError, Exception):
                print(f"Reached beginning of book after {rewind_i} Previous Chapter clicks.")
                break
        time.sleep(3)
    except Exception as e:
        print(f"Error rewinding to beginning: {e}")

    # --- Step 3: Player Control and Forward Part Discovery ---
    initial_parts_count = len(downloaded_parts)
    no_new_parts_count = 0
    # Parts are often longer than several chapters (Shades of Grey's Part 1 spans
    # 10+ chapters), so 10 clicks without a new part stopped books at 0 parts.
    MAX_NO_NEW_PARTS_ITERATIONS = 40 # Stop if no new parts found for this many clicks
    MAX_FORWARD_CLICKS = 500 # Safety limit for forward clicks

    MAX_SEEK_PROBES = 20          # Binary-search probes per missing part (resolution ~1/2^20 of the slider)
    SEEK_TRIGGER_TIMEOUT_SEC = 12  # Max wait for a fresh part trigger after a seek probe (the player defers loading after rapid scrubs)
    MAX_GAP_SKIP_CLICKS = 200     # Fallback 15s-skip budget floor when no seek slider is found
    GAP_SKIP_WAIT_SEC = 2         # Wait after each seek/skip for the part trigger to fire

    for i in range(MAX_FORWARD_CLICKS):
        current_parts_count = len(downloaded_parts)
        expected_next_part = next_expected_part()  # Next part we still need, in order
        print(f"Forward pass iteration {i+1}. Current parts downloaded: {current_parts_count} (expect next part {expected_next_part})")

        # Advance with the "Next Chapter" button only (aria-label match). This has
        # proven reliable; the old fallback selectors (chapter-bar-next-button,
        # 15s-skip, JS clicks) were removed because they stay present-but-hidden at
        # the end of the book and kept the loop "advancing" forever.
        player_frame = page.frame_locator('iframe[src*="listen.libbyapp.com"]')
        next_chapter_btn = player_frame.locator('button[aria-label*="Next Chapter"]')

        # Log the button's state every iteration so its behaviour (especially at the
        # end of the book, where it becomes present-but-hidden) is always visible.
        nc_count = -1
        nc_visible = False
        nc_aria = None
        nc_bbox = None
        try:
            nc_count = next_chapter_btn.count()
            if nc_count > 0:
                first_btn = next_chapter_btn.first
                nc_visible = first_btn.is_visible()
                nc_aria = first_btn.get_attribute('aria-label')
                nc_bbox = first_btn.bounding_box()
        except Exception as e:
            debug_print(f"  [next-chapter] error reading button metadata: {redact_urls(e)}")
        debug_print(f"  [next-chapter] count={nc_count} visible={nc_visible} aria-label={nc_aria!r} bbox={nc_bbox}")

        # End of book: the Next Chapter button is gone or no longer visible (it stays
        # in the DOM but hidden on the last chapter). Playback never reaches the true
        # audio end via chapter skips, so this - not the play button's "The End"
        # text - is our stop signal.
        if nc_count == 0 or not nc_visible:
            if nc_count < 0:
                print("Player is unreachable (browser or page closed). Stopping forward pass.")
                break
            print("End of book detected: 'Next Chapter' button is not present/visible. Stopping forward pass.")
            last_download_status['reached_end'] = True
            save_snapshot(page, "end_of_book")
            break

        button_found = False
        try:
            next_chapter_btn.first.click(timeout=2000)
            print("  Clicked Next Chapter.")
            button_found = True
            time.sleep(5)
        except (PlaywrightTimeoutError, Exception) as e:
            print(f"  Next Chapter click failed despite being visible: {e}")
            break # Treat an unclickable button as end of book

        # Gap recovery: chapters can span multiple audio parts, so a Next
        # Chapter jump can skip over the start of a part entirely (e.g. it lands
        # on Part 6 while Part 5 was never played). Because recording is gated to
        # ascending order, the skipped part simply never got accepted: the next
        # expected part is still missing even though we've now seen a higher part.
        # When that happens, step back chapter-by-chapter until the player is
        # positioned BEFORE the missing part, then advance in 15s steps; each
        # skipped part triggers in order and is accepted as we pass through it.
        if button_found:
            time.sleep(2)  # let the part trigger from the chapter jump arrive
            landed = _last_seen_part  # highest part the player has reached so far
            missing_part = expected_next_part
            if landed > missing_part:
                print(f"Gap detected: player reached Part {landed} but Part {missing_part} was skipped. Stepping back to before Part {missing_part}...")
                save_snapshot(page, f"gap_recovery_part{missing_part}")
                player_frame = page.frame_locator('iframe[src*="listen.libbyapp.com"]')
                # We're sitting at the overshoot chapter's start right now: the
                # missing part's boundary lies BEFORE this tape position. Record it
                # as the upper bound for the seek search below.
                gap_hi_px = tape_position_px(player_frame)

                # Step back one chapter at a time until the player lands on a part
                # earlier than the one we're missing (a single chapter back is often
                # not enough - the skipped part can start several chapters earlier).
                MAX_BACK_CHAPTERS = 15
                back_clicks = 0
                while back_clicks < MAX_BACK_CHAPTERS:
                    try:
                        click_prev_chapter(player_frame, timeout=3000)
                    except (PlaywrightTimeoutError, Exception) as e:
                        print(f"  Reached start of book while stepping back ({e}).")
                        break
                    back_clicks += 1
                    time.sleep(2)
                    if _last_seen_part and _last_seen_part < missing_part:
                        print(f"  Stepped back {back_clicks} chapter(s) to Part {_last_seen_part}; now scanning forward for Part {missing_part}.")
                        break
                else:
                    print(f"  Stepped back {back_clicks} chapters (cap reached); scanning forward from here.")

                # Binary-search the seekometer tape for the missing part(s).
                # The tape is time-linear over the whole book (2px/sec), so seeking
                # to a tape position triggers that position's part request, and
                # position -> part number is monotonic: each probe halves the
                # interval. The order gate reads out the result: overshoot probes
                # are ignored, and the probe that lands inside the target part is
                # the expected one, so it's accepted and downloads.
                # Search between here (known to be in a part < target after the
                # step-back) and the overshoot chapter's start captured above.
                lo = tape_position_px(player_frame)
                hi = gap_hi_px
                if hi is None:
                    try:
                        tape_w = player_frame.locator('.seekometer-tape').first.evaluate("el => el.getBoundingClientRect().width")
                        hi = float(tape_w)
                    except Exception as e:
                        print(f"  [tape-seek] could not read tape width ({e})")
                gap_px = (hi - lo) if (lo is not None and hi is not None and hi > lo) else None
                seek_ok = gap_px is not None
                if not seek_ok:
                    print(f"  [seek-search] no usable tape bounds (lo={lo}, hi={hi}); falling back to 15s skips.")
                elif gap_px < SMALL_GAP_PX:
                    # Tape-search snaps ~30s and will skip a part shorter than that
                    # (end-matter like Author/Notes/Closing is often only 1-2 min total).
                    print(f"  Gap is only {gap_px / TAPE_PX_PER_SEC:.0f}s of audio; walking 15s instead of tape-searching.")
                    seek_ok = False
                if seek_ok:
                    while next_expected_part() < landed and seek_ok:
                        target = next_expected_part()
                        s_lo, s_hi = lo, hi
                        probes = 0
                        while probes < MAX_SEEK_PROBES and next_expected_part() == target:
                            if s_hi - s_lo < 30:  # interval down to ~15s of audio; boundary pinned
                                print(f"  [seek-search] interval collapsed to {s_hi - s_lo:.0f}px without capturing Part {target}.")
                                break
                            mid = (s_lo + s_hi) / 2.0
                            seq_before = _trigger_seq
                            landed_px = seek_tape_to_px(page, player_frame, mid)
                            if landed_px is None:
                                print("  [seek-search] tape drag failed; falling back to 15s skips.")
                                seek_ok = False
                                break
                            probes += 1
                            # Wait for a FRESH trigger from this seek before classifying
                            # the probe - a fixed short sleep can read a stale part number
                            # and misclassify. Seeks within the already-loaded part fire
                            # no new trigger, so on timeout the stale value IS correct.
                            probe_deadline = time.time() + SEEK_TRIGGER_TIMEOUT_SEC
                            while time.time() < probe_deadline and _trigger_seq == seq_before:
                                time.sleep(0.25)
                            fresh = _trigger_seq != seq_before
                            if fresh:
                                # Scrubbing fires triggers for parts merely passed over.
                                # Wait for the stream to go quiet (2s) so we read the
                                # trigger belonging to the tape's resting position.
                                last_seq = _trigger_seq
                                quiet_since = time.time()
                                settle_deadline = time.time() + 8
                                while time.time() < settle_deadline and (time.time() - quiet_since) < 2.0:
                                    time.sleep(0.25)
                                    if _trigger_seq != last_seq:
                                        last_seq = _trigger_seq
                                        quiet_since = time.time()
                            cur = _last_seen_part
                            # Classify against where the tape actually SETTLED, not the
                            # requested midpoint - drags aren't pixel-accurate and the
                            # tape can drift after release; narrowing by the wrong
                            # coordinate corrupts the interval.
                            settled_px = tape_position_px(player_frame)
                            if settled_px is None:
                                settled_px = landed_px
                            debug_print(f"  [seek-search] probe {probes}/{MAX_SEEK_PROBES}: tape_px={settled_px:.0f} (~{settled_px / TAPE_PX_PER_SEC / 60:.1f} min) -> part {cur} ({'fresh trigger' if fresh else 'no new trigger'}, target {target})")
                            if cur < target:
                                s_lo = max(s_lo, settled_px)
                            elif cur > target:
                                s_hi = min(s_hi, settled_px)
                        if not seek_ok:
                            break
                        if next_expected_part() == target:
                            print(f"  Seek search could not trigger Part {target} in {probes} probes; falling back to 15s skips.")
                            break
                        print(f"  Seek search captured Part {target} in {probes} probes.")
                        lo = tape_position_px(player_frame) or lo  # continue from here for the next missing part

                # Fallback when no slider was found, the gap is tiny, or the search
                # stalled: walk 15s through the gap. Rewind first if the playhead
                # is already past the missing part (advancing from 100% is a no-op).
                if next_expected_part() < landed:
                    skip_budget = MAX_GAP_SKIP_CLICKS
                    try:
                        nc = player_frame.locator('button[aria-label*="Next Chapter"]').first
                        label = ""
                        if nc.count() > 0 and nc.is_visible():
                            label = nc.get_attribute('aria-label') or ""
                        hours_m = re.search(r'(\d+)\s*hour', label)
                        minutes_m = re.search(r'(\d+)\s*minute', label)
                        total_min = (int(hours_m.group(1)) * 60 if hours_m else 0) + (int(minutes_m.group(1)) if minutes_m else 0)
                        if total_min:
                            skip_budget = max(skip_budget, (total_min * 60) // 15 + 20)
                            print(f"  Chapter ahead is ~{total_min} min of audio; skip budget set to {skip_budget}.")
                    except Exception:
                        pass
                    if gap_px:
                        skip_budget = max(skip_budget, int(gap_px / TAPE_PX_PER_SEC / 15) + 40)
                    fill_gap_with_15s_skips(
                        page, player_frame, landed,
                        lo_px=lo, skip_budget=skip_budget, wait_sec=GAP_SKIP_WAIT_SEC,
                    )

                if next_expected_part() < landed:
                    print(f"  Gap recovery gave up; Part {next_expected_part()} still missing (Step 4 will retry).")
                else:
                    print(f"  Gap recovery done; parts up to {landed - 1} captured. Resuming chapter skips to reach Part {landed}.")

                # An accepted trigger only marks the part; the browser's CDN audio
                # fetch is still in flight. Clicking Next Chapter now can abort that
                # fetch ("No Playwright response object"), losing the part until the
                # Step 4 retry. Let pending downloads settle before navigating away.
                pending = []
                wait_deadline = time.time() + 20
                while time.time() < wait_deadline:
                    with active_downloads_lock:
                        pending = sorted(p for p in found_parts if p not in downloaded_parts)
                    if not pending:
                        break
                    time.sleep(1)
                if pending:
                    print(f"  Warning: recovered part(s) {pending} still not downloaded after 20s; Step 4 will retry them.")

        if len(downloaded_parts) == current_parts_count:
            no_new_parts_count += 1
            print(f"No new parts detected in this iteration ({no_new_parts_count}/{MAX_NO_NEW_PARTS_ITERATIONS}).")
            if no_new_parts_count >= MAX_NO_NEW_PARTS_ITERATIONS:
                print("Stopping forward pass: No new parts found for several iterations.")
                break
        else:
            no_new_parts_count = 0 # Reset counter if new parts were found

    print(f"Forward pass complete. Total unique parts found: {len(downloaded_parts)}")
    print(f"Highest part number downloaded: {max_part_number_found}; highest part number seen in any trigger: {max_part_number_seen}")

    # --- Wait for all active downloads to complete before proceeding ---
    print("Waiting for all active downloads to complete...")
    while True:
        with active_downloads_lock:
            current_active = active_downloads_count
        if current_active == 0:
            print("All downloads appear to be complete.")
            break
        print(f"Still {current_active} downloads active. Waiting...")
        time.sleep(5) # Wait a bit before checking again

    # --- Step 4: Retrieve Missing Parts via Signed URL Extraction ---
    print("Checking for any missing parts and attempting to retrieve them...")
    # Range over the highest part SEEN, not just downloaded: parts skipped by
    # chapter jumps were never accepted, so max_part_number_found alone would
    # undercount and silently declare success with parts missing (e.g. a run
    # that downloaded 1-8 but saw triggers for 11 is missing 9-11, not "done").
    highest_known_part = max(max_part_number_found, max_part_number_seen)
    with active_downloads_lock:
        sniffed = dict(_sniffed_spine_urls)
    if sniffed:
        manifest_max = max(sniffed)
        print(f"  Player manifest lists signed URLs for {len(sniffed)} part(s), up to Part {manifest_max}.")
        highest_known_part = max(highest_known_part, manifest_max)
        for part_num, signed in sniffed.items():
            _signed_spine_urls.setdefault(part_num, signed)
    missing_parts = []
    for i in range(1, highest_known_part + 1):
        if i not in downloaded_parts:
            missing_parts.append(i)

    if not missing_parts:
        print("No missing parts detected. All parts downloaded successfully!")
    else:
        print(f"Missing parts identified: {sorted(missing_parts)}")

        # These parts' triggers were accepted during the forward pass, but the
        # audio download never completed. The order gate in handle_request keys
        # on found_parts, so unless we evict them it would reject every re-trigger
        # as out-of-order (expecting a part past the end of the book) and the
        # retries below could never succeed.
        with active_downloads_lock:
            for p in missing_parts:
                found_parts.discard(p)
            _latest_libby_part_number_trigger = None

        player_frame_obj = None
        for frame in page.frames:
            if 'listen.libbyapp.com' in frame.url:
                player_frame_obj = frame
                break

        # Try to extract all signed spine URLs from the player's JavaScript
        if player_frame_obj and len(_signed_spine_urls) < highest_known_part:
            print("Extracting signed spine URLs from player...")
            try:
                spine_data = player_frame_obj.evaluate(r"""
                    () => {
                        try {
                            var results = {};
                            var scripts = document.querySelectorAll('script');
                            for (var s of scripts) {
                                var text = s.textContent || '';
                                var matches = text.matchAll(/Part(\d+)\.mp3\?cmpt=([A-Za-z0-9+\/=%]+--[a-f0-9]+)/g);
                                for (var m of matches) {
                                    results[parseInt(m[1])] = m[2];
                                }
                            }
                            function searchObj(obj, depth) {
                                if (depth > 3 || !obj) return;
                                try {
                                    if (typeof obj === 'string' && obj.includes('cmpt=') && obj.includes('Part')) {
                                        var m = obj.match(/Part(\d+)\.mp3\?cmpt=([A-Za-z0-9+\/=%]+--[a-f0-9]+)/);
                                        if (m) results[parseInt(m[1])] = m[2];
                                    }
                                    if (typeof obj === 'object') {
                                        for (var k in obj) {
                                            try { searchObj(obj[k], depth + 1); } catch(e) {}
                                        }
                                    }
                                } catch(e) {}
                            }
                            try { searchObj(window.__NEXT_DATA__, 0); } catch(e) {}
                            try { searchObj(window.__STATE__, 0); } catch(e) {}
                            try { searchObj(window.roster, 0); } catch(e) {}
                            return {found: Object.keys(results).length, urls: results};
                        } catch(e) {
                            return {error: e.message, found: 0, urls: {}};
                        }
                    }
                """)
                print(f"  Spine URL extraction: found {spine_data.get('found', 0)} signed URLs")
                if spine_data.get('urls'):
                    for part_str, cmpt in spine_data['urls'].items():
                        part_num = int(part_str)
                        if part_num not in _signed_spine_urls and _libby_url_template:
                            full_url = f"{_libby_url_template}Part{part_num:02d}.mp3?cmpt={cmpt}"
                            _signed_spine_urls[part_num] = full_url
            except Exception as e:
                print(f"  Spine URL extraction failed: {e}")

        for missing_part in sorted(missing_parts):
            if missing_part in downloaded_parts:
                continue
            print(f"Attempting to retrieve missing Part {missing_part} (spine {missing_part - 1})...")

            # Method 1: Fetch the signed URL directly. Audio().load() is a no-op
            # when the player already buffered this part (typical at The End),
            # and the order gate would reject an out-of-order re-trigger.
            if missing_part in _signed_spine_urls and missing_part not in downloaded_parts:
                signed_url = _signed_spine_urls[missing_part]
                print(f"  Using signed URL for Part {missing_part}...")
                download_part_from_signed_url(page, missing_part, signed_url)

            if missing_part in downloaded_parts:
                print(f"  Successfully retrieved Part {missing_part}!")
            else:
                print(f"  Failed to retrieve Part {missing_part}.")

        # Method 2: 15s rewind/advance from the current playhead. Missing parts
        # at the end of the book sit just behind The End; chapter-scanning from
        # the start fails because Previous/Next Chapter are relabelled there.
        still_missing = [p for p in missing_parts if p not in downloaded_parts]
        if still_missing and page_is_alive(page):
            # Method 1b: binary-search the whole tape for each missing part. A
            # chapter that spans several parts (Protector's 205-minute chapter
            # over Parts 5-7) is too long for the 15s walk below.
            player_fl = page.frame_locator('iframe[src*="listen.libbyapp.com"]')
            tape_w = None
            try:
                tape_w = float(player_fl.locator('.seekometer-tape').first.evaluate("el => el.getBoundingClientRect().width"))
            except Exception as e:
                print(f"  [seek-search] could not read tape width ({e})")
            if tape_w:
                for target in list(still_missing):
                    if target in downloaded_parts or next_expected_part() != target:
                        continue
                    print(f"  Tape search for missing Part {target}...")
                    if seek_search_for_part(page, player_fl, target, 0, tape_w):
                        wait_deadline = time.time() + 30
                        while time.time() < wait_deadline and target not in downloaded_parts:
                            time.sleep(1)
                        if target in downloaded_parts:
                            print(f"  Successfully retrieved Part {target} by tape search.")
                        else:
                            # Accepted but the audio fetch did not land; try its signed URL.
                            if target in _signed_spine_urls:
                                download_part_from_signed_url(page, target, _signed_spine_urls[target])
                    with active_downloads_lock:
                        # Do not let a captured-but-undownloaded part block the next target.
                        if target not in downloaded_parts:
                            found_parts.discard(target)
                            break
            still_missing = [p for p in missing_parts if p not in downloaded_parts]
        if still_missing and page_is_alive(page):
            print(f"\n15s walk for {len(still_missing)} remaining missing parts: {still_missing}")
            player_fl = page.frame_locator('iframe[src*="listen.libbyapp.com"]')
            landed = max(max_part_number_seen, max(still_missing)) + 1
            fill_gap_with_15s_skips(
                page, player_fl, landed,
                lo_px=None, skip_budget=MAX_GAP_SKIP_CLICKS, wait_sec=GAP_SKIP_WAIT_SEC,
            )
            final_missing = [p for p in missing_parts if p not in downloaded_parts]
            if final_missing:
                print(f"  Parts still missing after 15s walk: {final_missing}")
            else:
                print(f"  All parts successfully retrieved!")
        elif still_missing:
            print(f"  Player is gone; parts still missing: {still_missing}")

    print("All download attempts complete.")

    downloaded_files = sorted(
        f for f in os.listdir(book_download_dir)
        if f.lower().endswith('.mp3')
    )
    title_display = title_metadata.get('title') or selected_title
    author_display = title_metadata.get('author_name') or selected_author
    print(f"\nDownloaded \"{title_display}\" by {author_display} ({len(downloaded_files)} parts) to: {book_download_dir}")

    part_count = len(downloaded_files)
    reset_download_state()
    return part_count


CARD_USAGE_PICKER_SELECTOR = '.auth-ils-list button'
CARD_NUMBER_FIELD_SELECTOR = '#shibui-form-input-control-0002'
PIN_FIELD_SELECTOR = '#shibui-form-input-control-0003'
SHELF_NAV_SELECTOR = '#footer-nav-shelf'
CARD_USAGE_DETECT_TIMEOUT_MS = 15000


def _visible_now(page, selector):
    """True when at least one element matching selector is visible right now."""
    try:
        loc = page.locator(selector)
        count = loc.count()
    except Exception:
        return False
    for i in range(min(count, 10)):
        try:
            if loc.nth(i).is_visible():
                return True
        except Exception:
            continue
    return False


def _editable_now(page, selector):
    """True when an element matching selector is visible and enabled/editable right now."""
    try:
        loc = page.locator(selector)
        count = loc.count()
    except Exception:
        return False
    for i in range(min(count, 10)):
        try:
            item = loc.nth(i)
            if item.is_visible() and item.is_enabled() and item.is_editable():
                return True
        except Exception:
            continue
    return False


def _pin_form_ready(page):
    """True when Libby is waiting for the PIN: the PIN field can be typed into.

    On the card-number form Libby also shows the PIN field, but disabled, so a
    merely visible PIN field does not mean the card step is done. If the card
    field is gone and a PIN field shows, treat that as the PIN form too.
    """
    if _editable_now(page, PIN_FIELD_SELECTOR):
        return True
    return (_visible_now(page, PIN_FIELD_SELECTOR)
            and not _visible_now(page, CARD_NUMBER_FIELD_SELECTOR))


def _signed_in_shelf_showing(page):
    """True only when Libby is signed in and the shelf content is showing.

    The footer Shelf tab is also visible on the sign-in screens, so it is not
    enough on its own. Require the tab, no sign-in form (picker, card number or
    PIN field), and shelf content (tiles, the tile list, or Loans/Holds counts).
    """
    if not _visible_now(page, SHELF_NAV_SELECTOR):
        return False
    for selector in (CARD_USAGE_PICKER_SELECTOR, CARD_NUMBER_FIELD_SELECTOR, PIN_FIELD_SELECTOR):
        if _visible_now(page, selector):
            return False
    try:
        return bool(read_shelf_signals(page))
    except Exception:
        return False


def detect_card_usage_stage(page, timeout_ms=None, poll_s=0.5):
    """Wait (up to timeout_ms) to see what Libby shows after "Sign In With My Card".

    Returns:
      'picker' - the "Where do you use your library card?" choices are showing;
      'card'   - the card number form is showing (Libby skipped the picker);
      'pin'    - the PIN form is showing and the PIN field can be typed into;
      'shelf'  - Libby is already signed in (Shelf tab, no sign-in form, shelf content);
      'unknown'- none of these appeared before the timeout.
    The caller continues with card sign-in for 'card', 'pin' and 'unknown'.
    """
    if timeout_ms is None:
        timeout_ms = min(PLAYWRIGHT_TIMEOUT_MS, CARD_USAGE_DETECT_TIMEOUT_MS)
    deadline = time.monotonic() + max(timeout_ms, 0) / 1000.0
    while True:
        if _visible_now(page, CARD_USAGE_PICKER_SELECTOR):
            return 'picker'
        if _visible_now(page, CARD_NUMBER_FIELD_SELECTOR):
            return 'card'
        if _pin_form_ready(page):
            return 'pin'
        if _signed_in_shelf_showing(page):
            return 'shelf'
        if time.monotonic() >= deadline:
            return 'unknown'
        time.sleep(poll_s)


def choose_card_usage_option(page):
    """Pick the saved (or interactively chosen) "Where do you use your library
    card?" option. Returns False when the step fails."""
    try:
        # Get all library choice buttons
        library_choice_buttons = page.locator(CARD_USAGE_PICKER_SELECTOR).all()
        options_text = []
        option_buttons = []
        for i, button in enumerate(library_choice_buttons):
            # inner_text() keeps line breaks between child elements (e.g. the
            # option name and a "Recommended choice." badge); join them visibly.
            text = button.inner_text().strip()
            if text: # Only add non-empty text
                text = ' — '.join(line.strip() for line in text.splitlines() if line.strip())
                options_text.append(text)
                option_buttons.append(button)

        if not options_text:
            print("No library card usage options found on the page.")
            return False

        # If the option index is not in config or invalid, list the options and prompt the user
        if 'LIBRARY_CARD_USAGE_OPTION_INDEX' not in config or \
           not (0 <= config['LIBRARY_CARD_USAGE_OPTION_INDEX'] < len(options_text)):
            print("Where do you use your library card?")
            for i, option in enumerate(options_text):
                print(f"{i+1}. {option}")
            while True:
                try:
                    choice = input("Enter the number of your choice: ")
                    choice_index = int(choice) - 1
                    if 0 <= choice_index < len(options_text):
                        config['LIBRARY_CARD_USAGE_OPTION_INDEX'] = choice_index
                        save_config(config) # Save the selected index
                        break
                    else:
                        print("Invalid choice. Please enter a number from the list.")
                except ValueError:
                    print("Invalid input. Please enter a number.")
        else:
            print(f"Using saved library card usage option: {options_text[config['LIBRARY_CARD_USAGE_OPTION_INDEX']]}")

        # Click the corresponding button based on the stored/selected index
        option_buttons[config['LIBRARY_CARD_USAGE_OPTION_INDEX']].click(timeout=PLAYWRIGHT_TIMEOUT_MS)
        try:
            page.wait_for_load_state('networkidle', timeout=PLAYWRIGHT_TIMEOUT_MS)
        except PlaywrightTimeoutError:
            print("Note: network did not go idle after selecting card usage option; continuing anyway.")
        time.sleep(3)
        # Fix: Separated f-string for filename from os.path.join
        filename = f"07_after_select_card_usage_{config['LIBRARY_CARD_USAGE_OPTION_INDEX']+1}.png"
        save_debug_screenshot(page, filename)
        return True

    except PlaywrightTimeoutError as e:
        print(f"Error: timed out during library card usage option step: {redact_urls(e)}")
        return False
    except Exception as e:
        print(f"An error occurred while handling library card usage options: {redact_urls(e)}")
        return False


def _finish_sign_in_on_shelf(page):
    """Open the Shelf tab when Libby is already signed in. Returns True when the shelf was reached."""
    print("Navigating to audiobook section...")
    print("Clicking 'Shelf' button in footer navigation...")
    try:
        page.click(SHELF_NAV_SELECTOR)
        page.wait_for_load_state('networkidle')
        time.sleep(2)
        save_debug_screenshot(page, "14_on_shelf_page.png")
    except PlaywrightTimeoutError:
        print("Error: Could not find or click the 'Shelf' button. "
              "The footer navigation might have changed or not loaded.")
        return False
    return True


def sign_in_to_libby(page, sync=False):
    """Walk Libby's card sign-in on a fresh page and open the shelf.

    Returns True when the shelf tab was reached, False when a step failed.
    The interactive prompts only run when the saved config lacks an index.
    """
    # --- Step 1: Login to Libby ---
    print("Navigating to Libby login page...")
    page.goto("https://libbyapp.com/")
    page.wait_for_load_state('networkidle') # Wait for initial page load
    save_debug_screenshot(page, "01_initial_load.png")

    # Click "Yes, I Have A Library Card" button
    print("Clicking 'Yes, I Have A Library Card' button...")
    try:
        # Using triple double quotes for robustness
        page.click("""button[role="button"]:has-text("Yes, I Have A Library Card")""")
        page.wait_for_load_state('networkidle')
        time.sleep(2) # Give a moment for the next page to load
        save_debug_screenshot(page, "02_after_yes_card.png")
    except PlaywrightTimeoutError:
        print("Error: Could not find or click the 'Yes, I Have A Library Card' button. "
              "The page might have changed or loaded unexpectedly.")
        return False

    # Click "Search For A Library" button
    print("Clicking 'Search For A Library' button...")
    try:
        # Using triple double quotes for robustness
        page.click("""button[role="button"]:has-text("Search For A Library")""")
        page.wait_for_load_state('networkidle')
        time.sleep(2) # Give a moment for the next page to load
        save_debug_screenshot(page, "03_after_search_library.png")
    except PlaywrightTimeoutError:
        print("Error: Could not find or click the 'Search For A Library' button. "
              "The page might have changed or loaded unexpectedly.")
        return False

    # Enter library name into search field
    print(f"Entering library name: '{config['LIBRARY']}' into search field...")
    try:
        # Using the provided HTML, the input has id="shibui-form-input-control-0001"
        # and placeholder="Search…". The ID is the most reliable selector.
        page.fill('#shibui-form-input-control-0001', config['LIBRARY'])
        page.wait_for_load_state('networkidle')
        time.sleep(3) # Give time for search results to load
        save_debug_screenshot(page, "04_after_library_search_input.png")
    except PlaywrightTimeoutError:
        print("Error: Could not find or fill the library search input field. "
              "Please inspect the selector.")
        return False

    # --- Poll user for library selection from search results ---
    print("\nSearching for your library...")
    try:
        # Wait for search results to appear.
        # The HTML shows button.library-autocomplete-result elements.
        page.wait_for_selector('button.library-autocomplete-result', timeout=PLAYWRIGHT_TIMEOUT_MS)

        library_result_elements = page.locator('button.library-autocomplete-result').all()
        library_names = []
        for i, element in enumerate(library_result_elements):
            # Extract the text from h2 (system name) and h3 (branch name)
            system_name_element = element.locator('h2.library-branch-details-system-name').first
            branch_name_element = element.locator('h3.library-branch-details-branch-name').first

            full_name = ""
            if system_name_element:
                full_name += system_name_element.text_content().strip()
            if branch_name_element:
                branch_text = branch_name_element.text_content().strip()
                if full_name and branch_text: # If both exist, combine with a separator
                    full_name += f" ({branch_text})"
                elif branch_text: # If only branch name exists
                    full_name += branch_text

            if full_name:
                library_names.append(full_name)

        if not library_names:
            print("No libraries found matching your search term.")
            return False

        print("Found the following libraries:")
        for i, name in enumerate(library_names):
            print(f"{i+1}. {name}")

        # If the option index is not in config or invalid, prompt the user
        if 'LIBRARY_SEARCH_RESULT_INDEX' not in config or \
           not (0 <= config['LIBRARY_SEARCH_RESULT_INDEX'] < len(library_names)):
            while True:
                try:
                    choice = input("Enter the number of your library from the list: ")
                    choice_index = int(choice) - 1
                    if 0 <= choice_index < len(library_names):
                        config['LIBRARY_SEARCH_RESULT_INDEX'] = choice_index
                        save_config(config) # Save the selected index
                        break
                    else:
                        print("Invalid choice. Please enter a number from the list.")
                except ValueError:
                    print("Invalid input. Please enter a number.")
        else:
            print(f"Using saved library search result option: {library_names[config['LIBRARY_SEARCH_RESULT_INDEX']]}")

        # Click the corresponding library result
        # We use the locator directly with nth() to click the specific element
        library_result_elements[config['LIBRARY_SEARCH_RESULT_INDEX']].click()
        page.wait_for_load_state('networkidle')
        time.sleep(3)
        screenshot_filename = f"05_after_select_library_from_results_{config['LIBRARY_SEARCH_RESULT_INDEX']+1}.png"
        save_debug_screenshot(page, screenshot_filename)

    except PlaywrightTimeoutError:
        print("Error: Library search results did not appear in time or selector is incorrect.")
        return False
    except Exception as e:
        print(f"An error occurred while selecting library from search results: {e}")
        return False

    # Click "Sign In With My Card" button
    print("Clicking 'Sign In With My Card' button...")
    try:
        # Using triple double quotes for robustness
        page.click("""button[role="button"]:has-text("Sign In With My Card")""")
        page.wait_for_load_state('networkidle')
        time.sleep(2) # Give a moment for the next page to load
        save_debug_screenshot(page, "06_after_sign_in_with_card.png")
    except PlaywrightTimeoutError:
        print("Error: Could not find or click the 'Sign In With My Card' button. "
              "The page might have changed or loaded unexpectedly.")
        return False

    # --- Handle library card usage option (issue #5) ---
    # Some libraries and sessions skip the "Where do you use your library card?"
    # page and go straight to the card number form, or are already signed in.
    stage = detect_card_usage_stage(page)
    if stage == 'picker':
        print("\nHandling 'Where do you use your library card?' option...")
        if not choose_card_usage_option(page):
            return False
    elif stage == 'shelf':
        print("\nNo 'Where do you use your library card?' page: already signed in to Libby. "
              "Skipping the card sign-in.")
        return _finish_sign_in_on_shelf(page)
    elif stage == 'pin':
        print("\nNo 'Where do you use your library card?' page: Libby is asking for the PIN. Continuing.")
    elif stage == 'card':
        print("\nNo 'Where do you use your library card?' page: Libby went straight to the card number form. "
              "Continuing.")
    else:
        print("\nNo 'Where do you use your library card?' page appeared. Continuing with card sign-in.")
    # Enter library card number, then "Next" (skipped when Libby already shows the PIN form)
    if stage != 'pin' and not _pin_form_ready(page):
        print(format_card_entry_log(config['LIBRARY_CARD_NUMBER']))
        try:
            # Using the provided HTML, the input has id="shibui-form-input-control-0002"
            # and placeholder="Search…". The ID is the most reliable selector.
            page.fill(CARD_NUMBER_FIELD_SELECTOR, config['LIBRARY_CARD_NUMBER'])
            page.wait_for_load_state('networkidle')
            time.sleep(3) # Give time for search results to load (search happens automatically)
            save_debug_screenshot(page, "08_after_card_number_input.png")
        except PlaywrightTimeoutError:
            if _signed_in_shelf_showing(page):
                print("The card number form did not appear, but Libby is already signed in. "
                      "Skipping the card sign-in.")
                return _finish_sign_in_on_shelf(page)
            print("Error: Could not find or fill the library card number field. "
                  "Please inspect the selector.")
            return False

        # Click "Next" button
        print("Clicking 'Next' button...")
        try:
            # Using triple double quotes for robustness
            page.click("""button[role="button"]:has-text("Next")""")
            page.wait_for_load_state('networkidle')
            time.sleep(2) # Give a moment for the next page to load
            save_debug_screenshot(page, "09_after_card_number_next.png")
        except PlaywrightTimeoutError:
            if _pin_form_ready(page):
                print("No 'Next' button after the card number, but the PIN form is showing. Continuing.")
            else:
                print("Error: Could not find or click the 'Next' button. "
                      "The page might have changed or loaded unexpectedly.")
                return False

    # Enter PIN
    print(format_pin_entry_log())
    try:
        # Using the provided HTML, the input has id="shibui-form-input-control-0003"
        # and placeholder="Search…". The ID is the most reliable selector.
        page.fill(PIN_FIELD_SELECTOR, config['LIBBY_PASSWORD'])
        page.wait_for_load_state('networkidle')
        time.sleep(3) # Give time for search results to load (search happens automatically)
        save_debug_screenshot(page, "10_after_pin_input.png")
    except PlaywrightTimeoutError:
        print("Error: Could not find or fill the PIN field. "
              "Please inspect the selector.")
        return False

    # Click Sign In button
    print("Attempting to log in...")
    try:
        # Using triple double quotes for robustness
        page.click("""button[role="button"]:has-text("Sign In")""")
        page.wait_for_load_state('networkidle')
        time.sleep(2) # Give a moment for the next page to load
        save_debug_screenshot(page, "11_after_final_sign_in.png")
    except PlaywrightTimeoutError:
        print("Error: Could not find or click the 'Sign In' button. "
              "The page might have changed or loaded unexpectedly.")
        return False

    # Click "Next" button (This might be a final confirmation after successful login)
    print("Clicking 'Next' button (post-login confirmation)...")
    try:
        # Using triple double quotes for robustness
        page.click("""button[role="button"]:has-text("Next")""", timeout=5000) # Shorter timeout for optional button
        page.wait_for_load_state('networkidle')
        time.sleep(2)
        save_debug_screenshot(page, "12_after_post_login_next.png")
    except PlaywrightTimeoutError:
        print("No 'Next' button found after login, proceeding.")
    except Exception as e:
        print(f"An unexpected error occurred clicking post-login 'Next': {e}")


    page.wait_for_load_state('networkidle', timeout=PLAYWRIGHT_TIMEOUT_MS)
    print("Login attempt complete. Checking if logged in...")
    save_debug_screenshot(page, "13_after_login_complete.png")

    # --- Step 2: Navigate to Audiobook ---
    print("Navigating to audiobook section...")

    # First, navigate to the "Shelf" or "Loans" section.
    print("Clicking 'Shelf' button in footer navigation...")
    try:
        page.click('#footer-nav-shelf')
        page.wait_for_load_state('networkidle')
        time.sleep(2) # Short pause for UI to settle
        save_debug_screenshot(page, "14_on_shelf_page.png")
    except PlaywrightTimeoutError:
        print("Error: Could not find or click the 'Shelf' button. "
              "The footer navigation might have changed or not loaded.")
        return False
    return True


def run(sync=False, audiobooks_root=None, recheck_days=30, limit=None, headless=False, extra_launch_args=(),
        dry_run=False):
    """Run automatic mode (sync=True) or the interactive shelf menu. See _run.

    Automatic mode needs a screen: with no usable DISPLAY it starts a private Xvfb for the pass.
    dry_run=True (automatic mode only) reads Libby and Goodreads and reports; it changes nothing.
    """
    handle = None
    if sync and not headless:
        try:
            handle = prepare_sync_display()
        except FileNotFoundError:
            print("Xvfb is not installed, and no DISPLAY is set. Install the xvfb package "
                  "(sudo apt install xvfb), or set DISPLAY to a screen you control.")
            return EXIT_BROWSER_FAILED
        except (ValueError, RuntimeError, OSError) as exc:
            print(f"Could not start a private screen for the browser: {exc}")
            return EXIT_BROWSER_FAILED
    try:
        with led.read_only_mode(bool(dry_run) and sync):
            return _run(sync=sync, audiobooks_root=audiobooks_root, recheck_days=recheck_days, limit=limit,
                        headless=headless, extra_launch_args=extra_launch_args)
    finally:
        if handle is not None:
            handle.close()


def _run(sync=False, audiobooks_root=None, recheck_days=30, limit=None, headless=False, extra_launch_args=()):
    """Main function to execute the automation script.

    sync=True polls Goodreads and does not prompt. Interactive mode (the shelf
    menu) runs when sync is false (headless and extra_launch_args are its screen
    choices; see choose_display). Interactive mode takes a per-book claim while it
    downloads, and skips a book the sync loop is working on. audiobooks_root overrides the output folder
    for this process (see resolve_audiobooks_root). recheck_days is how long
    to wait before searching again for a title the library does not carry.
    """
    global config # Declare that we are using the global config variable

    # Load configuration at the start
    config = load_config(interactive=not sync, cli_audiobooks_root=audiobooks_root)
    if sync:
        from libby_sync import sync_config_problems
        problems = sync_config_problems(config)
        if problems:
            print("Sync mode needs a saved config. Nothing was prompted.")
            for problem in problems:
                print(f"  - {problem}")
            return 2

    download_dir = config.get('_DOWNLOAD_DIR')
    if download_dir and not os.path.exists(download_dir) and not led.is_read_only():
        os.makedirs(download_dir)
        print(f"Created download directory: {download_dir}")

    # Playwright Browser Settings: headless only with --headless; otherwise the browser is shown on the chosen screen
    HEADLESS_MODE = bool(headless)

    # Initialize Playwright with the stealth plugin
    with Stealth().use_sync(sync_playwright()) as p:
        browser = None # Initialize browser to None for proper cleanup in finally block
        launch_args = {"headless": HEADLESS_MODE, "extra_args": list(extra_launch_args or ())}

        def _open_signed_in_page():
            """Launch Chrome, attach the capture handlers, sign in. Returns (browser, page)."""
            print("Launching browser...")
            new_browser = launch_browser(p, **launch_args)
            try:
                new_page = new_browser.new_page()
                new_page.set_default_timeout(PLAYWRIGHT_TIMEOUT_MS)
                new_page.set_default_navigation_timeout(PLAYWRIGHT_TIMEOUT_MS)
                # Attach the request handler
                new_page.on("request", handle_request)
                new_page.on("response", capture_spine_urls_from_response)
                if not sign_in_to_libby(new_page, sync=sync):
                    raise LibbySignInError('Libby sign-in did not reach the shelf')
                return new_browser, new_page
            except Exception:
                try:
                    new_browser.close()
                except Exception:
                    pass
                raise

        if sync:
            session = BrowserSession(_open_signed_in_page)
            try:
                session.start()
            except Exception as e:
                print(f"Could not start a signed-in Libby session: {e}")
                session.close()
                return EXIT_BROWSER_FAILED
            from libby_sync import sync_goodreads_to_libby
            try:
                return sync_goodreads_to_libby(
                    session.page, recheck_days=recheck_days, config=config, limit=limit,
                    session=session,
                )
            finally:
                session.close()
                print("Script finished.")

        try:
            try:
                browser, page = _open_signed_in_page()
            except LibbySignInError as e:
                print(f"{e}.")
                return None

            base_download_dir = config['_DOWNLOAD_DIR']
            downloaded_this_session = []
            menu_claim = None

            while True:
                # --- Prompt user for audiobook selection on the shelf ---
                print("\nAudiobooks on your Shelf:")
                save_snapshot(page, "shelf")
                try:
                    # Only audiobook tiles can be opened in the Libby player. Ebook loans use
                    # "Read With..." and are listed separately so users know why a title is missing.
                    if not wait_for_shelf_ready(page):
                        raise PlaywrightTimeoutError('shelf was not ready')
    
                    audiobook_titles, audiobook_authors, tile_indices = collect_available_audiobook_loans(
                        page, downloaded_this_session
                    )
                    hold_titles, _ = collect_shelf_audiobook_holds(page)
                    ebook_titles, _ = collect_shelf_titles(page, 'data-title-tile-format_book')
    
                    debug_print(f"DEBUG: Parsed Audiobook Titles: {audiobook_titles}")
                    debug_print(f"DEBUG: Parsed Audiobook Authors: {audiobook_authors}")
                    if hold_titles:
                        debug_print(f"DEBUG: Audiobook holds on shelf (borrow first, not downloadable yet): {hold_titles}")
                    if ebook_titles:
                        debug_print(f"DEBUG: Ebook-only loans on shelf (not downloadable here): {ebook_titles}")
    
                    force_select_title = None
                    opened_from_borrow_success = False
                    first_book = not downloaded_this_session
                    if not audiobook_titles:
                        if downloaded_this_session:
                            break
                        print("No borrowed audiobooks found on your shelf.")
                        if hold_titles:
                            borrowed = prompt_borrow_hold(page)
                            if not borrowed:
                                return
                            force_select_title = borrowed
                        elif ebook_titles:
                            print("\nYou do have ebook loans on your shelf, but this script only downloads audiobooks:")
                            for title in ebook_titles:
                                print(f"  - {title} (ebook)")
                            return
                        else:
                            return
    
                        audiobook_titles, audiobook_authors, tile_indices = collect_available_audiobook_loans(
                            page, downloaded_this_session
                        )
                        hold_titles, _ = collect_shelf_audiobook_holds(page)
                        if borrow_success_visible(page, force_select_title):
                            opened_from_borrow_success = True
                            print("Borrow complete — Open Audiobook is on Libby's success page (shelf may not have refreshed yet).")
                        elif not audiobook_titles:
                            print("Borrow finished but no audiobook loan appeared on the shelf.")
                            pause_browser_for_manual_borrow()
                            return
                        else:
                            debug_print(f"DEBUG: Loans after borrow: {audiobook_titles}")
    
                    selected_title = None
                    selected_author = ''
                    selected_tile = None
                    choice_index = None
    
                    if opened_from_borrow_success:
                        selected_title, selected_author = scrape_borrow_success_biblio(page)
                        if not selected_title:
                            selected_title = force_select_title
                        print(f"Continuing with newly borrowed audiobook: '{selected_title}'")
                    else:
                        # Prompt user for which audiobook on their shelf they want to download.
                        if downloaded_this_session:
                            print("0. Quit")
                        for i, title in enumerate(audiobook_titles):
                            print(f"{i+1}. {title}")
                        if hold_titles:
                            print("\nAudiobook holds on your shelf (borrow in Libby before downloading):")
                            for title in hold_titles:
                                print(f"  - {title}")
                        if ebook_titles:
                            print("\nEbook loans on your shelf (not supported by this script):")
                            for title in ebook_titles:
                                print(f"  - {title}")
    
                        if force_select_title:
                            matches = [
                                i for i, t in enumerate(audiobook_titles)
                                if title_matches(force_select_title, t)
                            ]
                            choice_index = matches[0] if matches else 0
                            selected_title = audiobook_titles[choice_index]
                            print(f"Continuing with newly borrowed audiobook: '{selected_title}'")
                        elif len(audiobook_titles) == 1 and first_book:
                            choice_index = 0
                            selected_title = audiobook_titles[choice_index]
                            print(f"Auto-selected the only audiobook on the shelf: '{selected_title}'")
                        else:
                            quit_requested = False
                            while selected_title is None:
                                try:
                                    if downloaded_this_session:
                                        prompt = "Enter the number of the audiobook to open (0 to quit): "
                                    else:
                                        prompt = "Enter the number of the audiobook to open: "
                                    choice = input(prompt)
                                    if downloaded_this_session and choice.strip().lower() in ('0', 'q', 'quit'):
                                        quit_requested = True
                                        break
                                    choice_index = int(choice) - 1
                                    if 0 <= choice_index < len(audiobook_titles):
                                        selected_title = audiobook_titles[choice_index]
                                        print(f"You selected: '{selected_title}'")
                                    else:
                                        print("Invalid choice. Please enter a number from the list.")
                                except ValueError:
                                    print("Invalid input. Please enter a number.")
                                except EOFError:
                                    print("(No interactive stdin; finishing.)")
                                    quit_requested = True
                                    break
                            if quit_requested:
                                break
    
                        if not opened_from_borrow_success:
                            selected_tile = audiobook_loan_tiles(page).nth(tile_indices[choice_index])
                            selected_author = (
                                audiobook_authors[choice_index]
                                if choice_index < len(audiobook_authors) else ''
                            )
                            if tile_is_hold(selected_tile):
                                borrowed = explain_hold_not_borrowed(
                                    selected_title, hold_status_from_tile(selected_tile), page=page
                                )
                                if not borrowed:
                                    return
                                if borrow_success_visible(page, borrowed):
                                    opened_from_borrow_success = True
                                    selected_title, selected_author = scrape_borrow_success_biblio(page)
                                    if not selected_title:
                                        selected_title = borrowed
                                    selected_tile = None
                                else:
                                    audiobook_titles, audiobook_authors, tile_indices = collect_available_audiobook_loans(
                                        page, downloaded_this_session
                                    )
                                    matches = [
                                        i for i, t in enumerate(audiobook_titles)
                                        if title_matches(borrowed, t)
                                    ]
                                    if not matches:
                                        print("Borrow finished but the title did not appear as a loan.")
                                        pause_browser_for_manual_borrow()
                                        return
                                    choice_index = matches[0]
                                    selected_title = audiobook_titles[choice_index]
                                    selected_author = (
                                        audiobook_authors[choice_index]
                                        if choice_index < len(audiobook_authors) else ''
                                    )
                                    selected_tile = audiobook_loan_tiles(page).nth(tile_indices[choice_index])
    
                    menu_ids = []
                    if selected_tile is not None:
                        try:
                            menu_ids = [extract_title_id_from_tile(selected_tile)]
                        except Exception:
                            menu_ids = []
                    menu_claim, busy_message = claim_book_for_hands_on(
                        'interactive', selected_title, selected_author, media_ids=menu_ids,
                    )
                    if menu_claim is None:
                        print(busy_message)
                        downloaded_this_session.append(selected_title)
                        navigate_to_shelf(page, base_download_dir)
                        continue
                    claim_log(f"interactive mode claimed '{selected_title}'.")
                    warn_if_known('interactive mode', selected_title, selected_author,
                                  media_ids=[m for m in menu_ids if m])

                    if opened_from_borrow_success:
                        title_metadata = {
                            'title': selected_title,
                            'author_name': selected_author,
                            'author_file_as': display_name_to_file_as(selected_author),
                            'series_name': '',
                            'series_index': '',
                            'cover_url': '',
                        }
                    else:
                        title_metadata = fetch_title_metadata(
                            page,
                            selected_tile,
                            fallback_title=selected_title,
                            fallback_author=selected_author,
                        )
    
                    book_download_dir = build_book_download_dir(
                        config['_DOWNLOAD_DIR'],
                        title_metadata,
                        fallback_title=selected_title,
                        fallback_author=selected_author,
                    )
                    print(f"Download directory for this book: {book_download_dir}")
                    os.makedirs(book_download_dir, exist_ok=True)
                    led.mark_download_started(book_download_dir)
                    download_cover_image(title_metadata.get('cover_url'), book_download_dir)
                    config['_DOWNLOAD_DIR'] = book_download_dir
                    book_folder_name = os.path.basename(book_download_dir)
    
                    if not click_open_audiobook(page, tile=selected_tile):
                        borrowed = explain_hold_not_borrowed(
                            selected_title, '', page=page
                        )
                        if not borrowed:
                            pause_browser_for_manual_borrow()
                            return
                        if borrow_success_visible(page, borrowed):
                            opened_from_borrow_success = True
                            selected_title = borrowed
                            selected_tile = None
                        else:
                            audiobook_titles, _ = collect_shelf_audiobook_loans(page)
                            matches = [
                                i for i, t in enumerate(audiobook_titles)
                                if title_matches(borrowed, t)
                            ]
                            if not matches:
                                print("Still no 'Open Audiobook' button after borrowing.")
                                pause_browser_for_manual_borrow()
                                return
                            selected_tile = audiobook_loan_tiles(page).nth(matches[0])
                        if not click_open_audiobook(page, tile=selected_tile):
                            print("Still no 'Open Audiobook' button after borrowing.")
                            pause_browser_for_manual_borrow()
                            return
                    try:
                        page.wait_for_load_state('networkidle', timeout=PLAYWRIGHT_TIMEOUT_MS)
                    except PlaywrightTimeoutError:
                        pass  # Libby's SPA often never reaches networkidle; the player still loads
                    time.sleep(3)
                    filename = f"15_after_open_audiobook_button_{book_folder_name.replace(' ', '_')}.png"
                    save_debug_screenshot(page, filename)
    
                except PlaywrightTimeoutError as e:
                    print(f"Error: Timed out while opening the selected audiobook on the shelf: {e}")
                    return
                except Exception as e:
                    print(f"An error occurred while listing/selecting audiobooks: {e}")
                    return
    
                title_display = title_metadata.get('title') or selected_title
                parts_downloaded = download_playing_audiobook(
                    page, book_download_dir, title_metadata, selected_title, selected_author,
                )
                record_interactive_download(
                    selected_title, selected_author, book_download_dir, parts_downloaded,
                    media_ids=[m for m in menu_ids if m],
                )
                downloaded_this_session.append(title_display)
                if menu_claim is not None:
                    menu_claim.release()
                    menu_claim = None
                reset_download_state()
                config['_DOWNLOAD_DIR'] = base_download_dir

                if not navigate_to_shelf(page, base_download_dir):
                    break


        except PlaywrightTimeoutError as e:
            print(f"Playwright operation timed out: {e}. This often means a selector was not found or a page took too long to load.")
            print("Please review your selectors and internet connection.")
        except Exception as e:
            print(f"An unexpected error occurred: {e}")
        finally:
            if menu_claim is not None:
                menu_claim.release()
            if browser:
                print("Closing browser...")
                browser.close()
            print("Script finished.")

def _read_config_file_quiet():
    """Return the raw config dict without prompting.

    Missing file -> None. Unreadable JSON -> False.
    """
    if not os.path.exists(CONFIG_FILE):
        return None
    try:
        with open(CONFIG_FILE, 'r') as handle:
            data = json.load(handle)
    except json.JSONDecodeError as exc:
        print(f"Error reading {CONFIG_FILE}: {exc}")
        return False
    if not isinstance(data, dict):
        print(f"Error reading {CONFIG_FILE}: expected a JSON object.")
        return False
    return data


# --- Hands-on safety: per-book claims, display choice, logs, artifact folders ---
# The sync loop and the two hands-on modes (interactive mode and CLI mode, --title) can
# run at the same time. They never work on the same book at once: each takes a
# claim file under ./locks for the book it is working on.
CLAIMS_DIR = 'locks'
CLAIM_MAX_AGE_S = 24 * 3600  # a claim older than this is ignored even if its pid is alive (pid reuse)
CLAIM_BUSY_EXIT = 5
CLAIM_LOG_PREFIX = '[claim]'


def claim_log(message):
    print(f"{CLAIM_LOG_PREFIX} {message}")


class BookClaimBusy(Exception):
    """Another live process holds a claim that overlaps this book."""

    def __init__(self, holder):
        self.holder = holder or {}
        super().__init__(describe_claim_holder(self.holder))


def describe_claim_holder(holder):
    owner = {'sync': 'the sync loop', 'cli': 'CLI mode', 'interactive': 'interactive mode'}.get(
        holder.get('owner'), holder.get('owner') or 'another process')
    names = holder.get('names') or []
    book = (names[0].get('title') if names else '') or holder.get('key') or 'this book'
    started = holder.get('started') or 'unknown time'
    return f"{owner} (pid {holder.get('pid')}, since {started}) is working on '{book}'"


def _claim_book_key(title, author=''):
    """Same key as libby_sync.book_sync_key (title words, then the author's last name)."""
    title_key = re.sub(r'[^a-z0-9]+', ' ', normalize_text(title).lower()).strip()
    return f"{title_key}|{author_last_name(author) if author else ''}"


def _pid_alive(pid):
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OverflowError, ValueError, TypeError, OSError):
        return False
    return True


@contextlib.contextmanager
def _claims_lock(directory):
    os.makedirs(directory, exist_ok=True)
    handle = open(os.path.join(directory, '.lock'), 'w')
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(handle, fcntl.LOCK_UN)
        finally:
            handle.close()


def _claim_is_stale(data, now=None):
    if not _pid_alive(data.get('pid')):
        return True
    started = data.get('started_ts')
    if isinstance(started, (int, float)):
        return ((now if now is not None else time.time()) - started) > CLAIM_MAX_AGE_S
    return False


def live_claims(directory=None, now=None):
    """[(path, data)] for every live claim. Stale or unreadable claim files are removed."""
    directory = directory or CLAIMS_DIR
    found = []
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return found
    for name in names:
        if not name.endswith('.claim'):
            continue
        path = os.path.join(directory, name)
        try:
            with open(path, 'r') as handle:
                data = json.load(handle)
            if not isinstance(data, dict):
                raise ValueError('not an object')
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            data = None
        if data is None or _claim_is_stale(data, now):
            try:
                os.remove(path)
            except OSError:
                pass
            continue
        found.append((path, data))
    return found


def _authors_agree(left, right):
    return bool(left) and bool(right) and (author_matches(left, right) or author_matches(right, left))


def _claim_names(data):
    names = [n for n in (data.get('names') or []) if isinstance(n, dict) and n.get('title')]
    return names


def claims_overlap(left, right):
    """True when two claims could be about the same book.

    Same book key, a shared OverDrive id, or a title that matches (equal, or
    one contains the other) with an author that agrees. When either side has
    no author, only an equal title counts. The loose match errs on the side of
    leaving a book alone.
    """
    if set(left.get('keys') or []) & set(right.get('keys') or []):
        return True
    if {str(m) for m in left.get('media_ids') or [] if m} & {str(m) for m in right.get('media_ids') or [] if m}:
        return True
    for a in _claim_names(left):
        for b in _claim_names(right):
            if titles_equivalent(a['title'], b['title']) and (
                    not (a.get('author') and b.get('author')) or _authors_agree(a['author'], b['author'])):
                return True
            if (title_matches(a['title'], b['title']) and _authors_agree(a.get('author'), b.get('author'))):
                return True
    return False


def _build_claim(owner, title, author='', media_ids=(), names=()):
    all_names = [{'title': title, 'author': author or ''}]
    all_names += [{'title': n.get('title') or '', 'author': n.get('author') or ''} for n in names if n.get('title')]
    keys = []
    for n in all_names:
        key = _claim_book_key(n['title'], n['author'])
        if key not in keys:
            keys.append(key)
    now = time.time()
    return {
        'owner': owner,
        'pid': os.getpid(),
        'started': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now)),
        'started_ts': now,
        'key': keys[0],
        'keys': keys,
        'names': all_names,
        'media_ids': [str(m) for m in media_ids if m],
    }


class BookClaim:
    """A per-book claim file. release() removes it; also a context manager."""

    def __init__(self, path, data, directory):
        self.path = path
        self.data = data
        self.directory = directory
        self.released = False
        atexit.register(self.release)

    def check_others(self, title='', author='', media_ids=(), names=()):
        """Raise BookClaimBusy when another live claim overlaps these names or ids."""
        probe = _build_claim('probe', title or (names[0]['title'] if names else ''), author, media_ids, names)
        with _claims_lock(self.directory):
            for path, other in live_claims(self.directory):
                if path != self.path and claims_overlap(probe, other):
                    raise BookClaimBusy(other)

    def update(self, names=(), media_ids=()):
        """Add shelf titles and OverDrive ids to this claim so the other modes see them."""
        fresh = _build_claim(self.data['owner'], self.data['names'][0]['title'],
                             self.data['names'][0].get('author', ''),
                             list(self.data.get('media_ids') or []) + list(media_ids), names)
        merged_names = list(self.data['names'])
        for n in fresh['names'][1:]:
            if n not in merged_names:
                merged_names.append(n)
        self.data.update({'names': merged_names, 'keys': sorted(set(self.data.get('keys') or []) | set(fresh['keys'])),
                          'media_ids': fresh['media_ids']})
        with _claims_lock(self.directory):
            if not self.released:
                _write_claim(self.path, self.data)

    def release(self):
        if self.released:
            return
        self.released = True
        try:
            os.remove(self.path)
        except OSError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()


def _write_claim(path, data):
    temporary = f'{path}.{os.getpid()}.tmp'
    with open(temporary, 'w') as handle:
        json.dump(data, handle)
    os.replace(temporary, path)


def acquire_book_claim(owner, title, author='', media_ids=(), names=()):
    """Take the claim for one book, or raise BookClaimBusy.

    owner is 'sync', 'cli', or 'interactive'. The overlap check and the
    file write happen under one lock, so two processes cannot both win.
    """
    directory = CLAIMS_DIR
    claim = _build_claim(owner, title, author, media_ids, names)
    with _claims_lock(directory):
        for _path, other in live_claims(directory):
            if claims_overlap(claim, other):
                raise BookClaimBusy(other)
        slug = re.sub(r'[^a-z0-9]+', '-', claim['key']).strip('-')[:60] or 'book'
        path = os.path.join(directory, f"{owner}-{os.getpid()}-{slug}.claim")
        _write_claim(path, claim)
    return BookClaim(path, claim, directory)


def claim_book_for_hands_on(owner, title, author='', media_ids=(), names=()):
    """(claim, None) or (None, message). The message tells the user why the book is busy."""
    try:
        return acquire_book_claim(owner, title, author, media_ids, names), None
    except BookClaimBusy as busy:
        return None, (
            f"Not touching '{title}': {busy}. Wait until it finishes, then run this again. "
            "Nothing was downloaded, returned, or changed."
        )


# --- Which screen a hands-on mode uses ---
LOOP_DISPLAY = ':66'  # the sync loop's private Xvfb (run_live.sh). Hands-on modes never use it.
PRIVATE_DISPLAY_RANGE = range(67, 100)


def _display_number(display):
    """The local X display number in ':6' / ':6.0', or None for anything else."""
    match = re.fullmatch(r':(\d+)(?:\.\d+)?', str(display or '').strip())
    return int(match.group(1)) if match else None


def _same_display(left, right):
    a, b = _display_number(left), _display_number(right)
    return a is not None and a == b


def is_loop_display(display, environ=None):
    environ = os.environ if environ is None else environ
    return _same_display(display, LOOP_DISPLAY) or _same_display(display, environ.get('LIBBY_LOOP_DISPLAY'))


def _socket_reachable(path, timeout=1.0):
    import socket
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(path)
        return True
    except OSError:
        return False
    finally:
        sock.close()


def x_display_reachable(display):
    """True when a local X server answers on this display's socket."""
    number = _display_number(display)
    return number is not None and _socket_reachable(f'/tmp/.X11-unix/X{number}')


def wayland_reachable(environ=None):
    environ = os.environ if environ is None else environ
    name = environ.get('WAYLAND_DISPLAY') or ''
    if not name:
        return False
    path = name if os.path.isabs(name) else os.path.join(environ.get('XDG_RUNTIME_DIR') or '', name)
    return bool(environ.get('XDG_RUNTIME_DIR') or os.path.isabs(name)) and _socket_reachable(path)


def free_private_display(exists=os.path.exists, environ=None):
    """The first free X display number from :67 up (never :66).

    LIBBY_PRIVATE_DISPLAY_START moves the start higher (for example 70) to keep out of numbers another
    tool on the machine uses. A value below 67 is ignored.
    """
    environ = os.environ if environ is None else environ
    try:
        start = max(int(str(environ.get('LIBBY_PRIVATE_DISPLAY_START', '')).strip() or 67), 67)
    except ValueError:
        start = 67
    for number in range(start, PRIVATE_DISPLAY_RANGE.stop):
        if not exists(f'/tmp/.X11-unix/X{number}') and not exists(f'/tmp/.X{number}-lock'):
            return f':{number}'
    raise RuntimeError(f'No free private X display between :{start} and :{PRIVATE_DISPLAY_RANGE.stop - 1}.')


class DisplayPlan:
    """Which screen a hands-on mode uses. visible is False for private and headless."""

    def __init__(self, kind, display='', reason='', wayland=False):
        self.kind = kind  # 'real', 'private', or 'headless'
        self.display = display
        self.reason = reason
        self.wayland = wayland

    @property
    def headless(self):
        return self.kind == 'headless'

    @property
    def visible(self):
        return self.kind == 'real'

    @property
    def launch_args(self):
        return ['--ozone-platform-hint=auto'] if self.wayland else []

    def describe(self):
        if self.kind == 'headless':
            return f"Browser: headless ({self.reason})."
        if self.kind == 'private':
            return f"Browser screen: private Xvfb {self.display} ({self.reason}). You will not see the window."
        if self.wayland:
            return f"Browser screen: your Wayland desktop ({self.reason})."
        return f"Browser screen: {self.display} ({self.reason})."


def choose_display(display=None, private=False, headless=False, environ=None,
                   x_reachable=None, wl_reachable=None, free=None):
    """Pick the screen for --title or interactive mode.

    Flags force a choice (only one at a time): --display X uses that screen,
    --private-display starts a private Xvfb, --headless uses no screen.
    Otherwise a real screen is used when DISPLAY (or WAYLAND_DISPLAY) is set
    and reachable, and a private Xvfb when there is none. The loop's display
    is never used. Raises ValueError for a bad combination or display.
    """
    environ = os.environ if environ is None else environ
    x_reachable = x_reachable or x_display_reachable
    wl_reachable = wl_reachable or (lambda: wayland_reachable(environ))
    free = free or free_private_display
    if sum(bool(flag) for flag in (display, private, headless)) > 1:
        raise ValueError('Use only one of --display, --private-display, and --headless.')
    if headless:
        return DisplayPlan('headless', reason='--headless')
    if display:
        if _display_number(display) is None:
            raise ValueError(f'{display!r} is not an X display like :0 or :6.')
        if is_loop_display(display, environ):
            raise ValueError(f"{display} is the sync loop's display. Pick another, or use --private-display.")
        if not x_reachable(display):
            raise ValueError(f'X display {display} is not reachable.')
        return DisplayPlan('real', display, reason='--display')
    if private:
        return DisplayPlan('private', free(), reason='--private-display')
    shown = environ.get('DISPLAY') or ''
    if shown:
        if is_loop_display(shown, environ):
            loop_note = f"DISPLAY={shown} is the sync loop's screen"
        elif x_reachable(shown):
            return DisplayPlan('real', shown, reason=f'DISPLAY={shown}')
        else:
            loop_note = f'DISPLAY={shown} is not reachable'
    else:
        loop_note = 'no DISPLAY'
    if wl_reachable():
        return DisplayPlan('real', environ.get('WAYLAND_DISPLAY') or '', reason='WAYLAND_DISPLAY', wayland=True)
    return DisplayPlan('private', free(), reason=f'{loop_note}, so a private screen is used')


class DisplayHandle:
    def __init__(self, plan, process=None, previous=None):
        self.plan = plan
        self.process = process
        self._previous = previous

    def close(self):
        if self.process is not None:
            try:
                self.process.terminate()
                self.process.wait(timeout=5)
            except Exception:
                pass
            self.process = None
        if self._previous is not None:
            if self._previous[1] is None:
                os.environ.pop('DISPLAY', None)
            else:
                os.environ['DISPLAY'] = self._previous[1]
            self._previous = None


def start_private_display(display):
    """Start a new Xvfb on display. Refuses the loop's display and any display already in use."""
    import subprocess
    number = _display_number(display)
    if number is None:
        raise ValueError(f'{display!r} is not an X display like :67')
    if is_loop_display(display):
        raise ValueError(f"{display} is the sync loop's display.")
    if os.path.exists(f'/tmp/.X11-unix/X{number}') or os.path.exists(f'/tmp/.X{number}-lock'):
        raise ValueError(f'X display {display} is already in use.')
    proc = subprocess.Popen(
        ['Xvfb', f':{number}', '-screen', '0', '1920x1200x24', '-nolisten', 'tcp'],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    for _ in range(40):
        if os.path.exists(f'/tmp/.X11-unix/X{number}'):
            return proc
        if proc.poll() is not None:
            break
        time.sleep(0.25)
    try:
        proc.terminate()
    except Exception:
        pass
    raise RuntimeError(f'Xvfb did not start on {display}.')


def apply_display_plan(plan):
    """Make the plan true for this process (set DISPLAY, start Xvfb). Returns a DisplayHandle."""
    previous = ('DISPLAY', os.environ.get('DISPLAY'))
    process = None
    if plan.kind == 'private':
        process = start_private_display(plan.display)
        os.environ['DISPLAY'] = plan.display
    elif plan.kind == 'real' and not plan.wayland:
        os.environ['DISPLAY'] = plan.display
    return DisplayHandle(plan, process, previous)


_SCREEN_VISIBLE = True


def set_screen_visible(visible):
    global _SCREEN_VISIBLE
    _SCREEN_VISIBLE = bool(visible)


# --- Diagnostic folders and logs for the hands-on modes ---
INTERACTIVE_LOG_FILE = 'libby_interactive.log'


@contextlib.contextmanager
def artifact_subdir(name):
    """Send debug screenshots and snapshots to debug/<name> and snapshots/<name> for a while.

    The sync loop keeps writing to ./debug and ./snapshots.
    """
    global DEBUG_SCREENSHOT_DIR, SNAPSHOT_DIR
    previous = (DEBUG_SCREENSHOT_DIR, SNAPSHOT_DIR)
    DEBUG_SCREENSHOT_DIR = os.path.join(previous[0], name)
    SNAPSHOT_DIR = os.path.join(previous[1], name)
    try:
        yield
    finally:
        DEBUG_SCREENSHOT_DIR, SNAPSHOT_DIR = previous


def log_target_for_argv(argv):
    """(path, mode) of the log a command line writes, or None for no log.

    --sync keeps libby_run.log (rewritten each run). The edition commands only
    edit the state file. --title and interactive mode each append to
    their own log, so neither truncates libby_run.log.
    """
    flags = {a.split('=')[0] for a in argv}
    if flags & {'--set-edition', '--clear-edition', '--forget-book', '--list-goodreads', '-h', '--help'}:
        return None
    if '--title' in flags:
        return CLI_LOG_FILE, 'a'
    if '--sync' in flags and '--dry-run' in flags:
        return DRY_RUN_LOG_FILE, 'w'  # a dry run must not overwrite the real pass's log
    if '--sync' in flags:
        return RUN_LOG_FILE, 'w'
    return INTERACTIVE_LOG_FILE, 'a'


def run_with_log(log_path, mode, entry):
    """Run entry() with stdout and stderr copied to log_path, card and PIN masked."""
    global _log_file
    with open(log_path, mode) as log:
        _log_file = masked_stream(log)
        sys.stdout = masked_stream(_Tee(sys.__stdout__, log))
        sys.stderr = masked_stream(_Tee(sys.__stderr__, log))
        code = 1
        try:
            code = entry()
        finally:
            sys.stdout = sys.__stdout__
            sys.stderr = sys.__stderr__
            _log_file = None
    return code


def cmd_interactive(args):
    """The original interactive mode, on the screen choose_display picks."""
    try:
        plan = choose_display(args.display, args.private_display, args.headless)
        handle = apply_display_plan(plan)
    except (ValueError, RuntimeError) as exc:
        print(exc)
        return 2
    print(plan.describe())
    if os.environ.get('LIBBY_BOOK_TITLE'):
        print('LIBBY_BOOK_TITLE is no longer used. To download a book you already borrowed without a menu, '
              'run: python libby_download.py --title "TITLE"')
    if not plan.visible:
        print("Warning: option M (leave the browser open so you can borrow by hand) will not be visible "
              "on this screen. Use --display :N on a desktop, or run where a screen exists.")
    set_screen_visible(plan.visible)
    try:
        with artifact_subdir('interactive'):
            run(audiobooks_root=args.audiobooks_root, headless=plan.headless,
                extra_launch_args=plan.launch_args)
    finally:
        set_screen_visible(True)
        handle.close()
    return 0


# --- CLI mode: the user borrowed the book in Libby and picks the edition ---
CLI_LOG_FILE = 'libby_cli.log'


def parse_edition_details(item):
    """Narrators, publisher, and availability from one thunder media object."""
    if not isinstance(item, dict):
        return {}
    narrators = []
    for person in item.get('creators') or []:
        if not isinstance(person, dict):
            continue
        if (person.get('role') or '').lower() in ('narrator', 'nar', 'reader', 'performer'):
            name = normalize_text(person.get('name') or '')
            if name and name not in narrators:
                narrators.append(name)
    publisher = item.get('publisher')
    if isinstance(publisher, dict):
        publisher = publisher.get('name') or ''
    imprint = item.get('imprint')
    if isinstance(imprint, dict):
        imprint = imprint.get('name') or ''
    details = {
        'narrators': narrators,
        'publisher': normalize_text(publisher or imprint or ''),
        'edition': normalize_text(item.get('edition') or ''),
        'title': normalize_text(item.get('title') or ''),
        'author': normalize_text(item.get('firstCreatorName') or ''),
    }
    if 'isAvailable' in item:
        details['available'] = bool(item.get('isAvailable'))
    return details


def fetch_edition_details(library_key, media_id, get=None):
    """Thunder media details for one OverDrive id. {} when it cannot be read."""
    key = (library_key or '').strip()
    media_id = str(media_id or '').strip()
    if not key or not media_id:
        return {}
    url = (
        'https://thunder.api.overdrive.com/v2/libraries/'
        + urllib.parse.quote(key, safe='') + '/media/' + urllib.parse.quote(media_id, safe='')
    )
    try:
        status, payload = (get or _thunder_get)(url)
    except Exception:
        return {}
    if status != 200 or not isinstance(payload, dict):
        return {}
    return parse_edition_details(payload)


def format_edition_line(number, entry):
    """'1. Title — Author — audiobook — narrated by X — Publisher — OverDrive 123'."""
    parts = [entry.get('title') or '(untitled)', entry.get('author') or '(unknown author)',
             entry.get('format') or 'unknown format']
    narrators = entry.get('narrators') or []
    if narrators:
        parts.append('narrated by ' + ', '.join(narrators))
    if entry.get('publisher'):
        parts.append(entry['publisher'])
    if entry.get('edition'):
        parts.append(entry['edition'])
    parts.append(f"OverDrive {entry.get('title_id') or '?'}")
    return f"{number}. " + ' — '.join(parts)


def list_audiobook_editions(page, title, author=''):
    """Search Libby and return (editions, query): matching audiobook rows with details."""
    queries = []
    full = normalize_text(f"{title} {author}")
    if full:
        queries.append(full)
    title_only = normalize_text(title)
    if title_only and title_only not in queries:
        queries.append(title_only)
    for query in queries:
        readiness, filtered = _run_one_search(page, query)
        if readiness != 'results':
            print(f"  Search for '{query}': {readiness}.")
            continue
        entries = collect_libby_search_entries(page, audiobook_filter_applied=filtered)
        editions = matching_audiobook_editions(entries, title, author)
        if not editions:
            continue
        key = current_library_key()
        enriched = []
        for entry in editions:
            row = {k: v for k, v in entry.items() if not k.startswith('_')}
            details = fetch_edition_details(key, row.get('title_id'))
            for field in ('narrators', 'publisher', 'edition', 'available'):
                if field in details and details[field] not in ('', [], None):
                    row[field] = details[field]
            enriched.append(row)
        return enriched, query
    return [], None


def choose_edition(editions, pick=None, media_id=None, input_fn=input):
    """The chosen edition row. Raises ValueError with a message for the user."""
    if not editions:
        raise ValueError('No matching audiobook editions to choose from.')
    if media_id:
        for row in editions:
            if str(row.get('title_id') or '') == str(media_id).strip():
                return row
        raise ValueError(f'OverDrive {media_id} is not one of the listed editions.')
    if pick is None:
        if len(editions) == 1:
            return editions[0]
        try:
            answer = input_fn(f"Edition number to download (1-{len(editions)}): ")
        except EOFError:
            raise ValueError('No edition chosen (no interactive input). Pass --pick N or --media-id ID.')
        pick = answer
    try:
        number = int(str(pick).strip())
    except (TypeError, ValueError):
        raise ValueError(f'{pick!r} is not an edition number.')
    if not 1 <= number <= len(editions):
        raise ValueError(f'Edition {number} is out of range (1-{len(editions)}).')
    return editions[number - 1]


def find_loan_for_edition(loans, media_id, title, author=''):
    """The loans-shelf row for this edition, or None.

    Matches by OverDrive id when the shelf tiles carry ids. Only when no loan
    tile shows an id does it fall back to a single title/author match.
    """
    media_id = str(media_id or '')
    if media_id:
        for row in loans:
            if str(row.get('title_id') or '') == media_id:
                return row
        if any(row.get('title_id') for row in loans):
            return None
    hits = matching_entries(loans, title, author)
    return hits[0] if len(hits) == 1 else None


def cli_config_problems(cfg):
    problems = []
    for field in ('LIBRARY_CARD_NUMBER', 'LIBBY_PASSWORD', 'LIBRARY'):
        if not (cfg or {}).get(field):
            problems.append(f'{field} is missing from {CONFIG_FILE}.')
    for field in ('LIBRARY_SEARCH_RESULT_INDEX', 'LIBRARY_CARD_USAGE_OPTION_INDEX'):
        if field not in (cfg or {}):
            problems.append(f'{field} is missing. Run python libby_download.py once interactively first.')
    return problems


class _SecretMaskStream:
    """Stream wrapper that hides the card number and the PIN in everything written."""

    def __init__(self, stream, card='', pin=''):
        self._stream = stream
        self._card = str(card or '')
        self._pin = str(pin or '')

    def _mask(self, text):
        if self._card and len(self._card) >= 4:
            text = text.replace(self._card, mask_card_number(self._card))
        if self._pin:
            text = re.sub(r'(?<![0-9A-Za-z])' + re.escape(self._pin) + r'(?![0-9A-Za-z])', '****', text)
        return text

    def write(self, data):
        return self._stream.write(self._mask(data))

    def flush(self):
        self._stream.flush()

    def __getattr__(self, name):
        return getattr(self._stream, name)


def masked_stream(stream):
    """Wrap stream so the saved card number and PIN never reach it."""
    saved = _read_config_file_quiet() or {}
    return _SecretMaskStream(stream, saved.get('LIBRARY_CARD_NUMBER'), saved.get('LIBBY_PASSWORD'))


def run_cli(title, author='', pick=None, media_id=None, list_only=False, audiobooks_root=None,
               headless=False, display=None, private_display=False, state_path=None, input_fn=input,
               browser_factory=None):
    """CLI mode. Returns an exit code.

    0 done (or listed), 1 download/verify/return problem (loan left as is),
    2 bad input or config, 3 the chosen edition is not on the loans shelf,
    4 the browser or sign-in failed, 5 the sync loop (or another hands-on
    mode) is working on this book. Never borrows or places a hold.

    The screen follows choose_display: a real desktop when there is one,
    else a private Xvfb. Debug screenshots go to debug/cli and
    snapshots/cli. browser_factory (tests) returns (page, close_fn).
    """
    global config
    config = load_config(interactive=False, cli_audiobooks_root=audiobooks_root)
    problems = cli_config_problems(config)
    if problems:
        print("CLI mode needs a saved config. Nothing was done.")
        for problem in problems:
            print(f"  - {problem}")
        return 2
    print(f"CLI mode for '{title}'" + (f" by {author}" if author else '')
          + (" (list only)." if list_only else '.'))

    handle = None
    close_fn = lambda: None
    plan = None
    if browser_factory is None:
        try:
            plan = choose_display(display, private_display, headless)
            handle = apply_display_plan(plan)
        except (ValueError, RuntimeError) as exc:
            print(exc)
            return 4 if isinstance(exc, RuntimeError) else 2
        print(plan.describe())

        def browser_factory():
            manager = Stealth().use_sync(sync_playwright())
            p = manager.__enter__()
            browser = launch_browser(p, headless=plan.headless, extra_args=plan.launch_args)
            new_page = browser.new_page()  # a fresh context: no profile shared with the sync loop
            new_page.set_default_timeout(PLAYWRIGHT_TIMEOUT_MS)
            new_page.set_default_navigation_timeout(PLAYWRIGHT_TIMEOUT_MS)
            new_page.on("request", handle_request)
            new_page.on("response", capture_spine_urls_from_response)

            def _close():
                try:
                    browser.close()
                finally:
                    manager.__exit__(None, None, None)

            if not sign_in_to_libby(new_page, sync=True):
                _close()
                raise LibbySignInError('Libby sign-in did not reach the shelf')
            return new_page, _close

    claim = None
    try:
        with artifact_subdir('cli'):
            try:
                page, close_fn = browser_factory()
            except Exception as exc:
                print(f"Could not start a signed-in Libby session: {mask_secrets_in_text(str(exc))}")
                return 4

            editions, query = list_audiobook_editions(page, title, author)
            if not editions:
                print(f"No audiobook edition of '{title}' matched in this library's search.")
                return 0 if list_only else 1
            print(f"\nAudiobook editions matching '{title}' (search: {query}):")
            for number, row in enumerate(editions, 1):
                print('  ' + format_edition_line(number, row))
            if list_only:
                print("\n--list-only: nothing borrowed, downloaded, returned, or recorded.")
                return 0

            try:
                chosen = choose_edition(editions, pick=pick, media_id=media_id, input_fn=input_fn)
            except ValueError as exc:
                print(exc)
                return 2
            chosen_id = str(chosen.get('title_id') or '')
            print(f"Chosen edition: {format_edition_line(editions.index(chosen) + 1, chosen)}")
            warn_if_known('CLI mode', title, author, page=page, check_history=True,
                          media_ids=[chosen_id] if chosen_id else [], state_path=state_path)

            if not navigate_to_shelf(page):
                print("Could not open the Libby shelf. Nothing was downloaded.")
                return 4
            loan = find_loan_for_edition(_loan_entries(page), chosen_id, title, author)
            if loan is None:
                print(
                    f"OverDrive {chosen_id} ('{chosen.get('title') or title}') is not on your loans shelf. "
                    "Borrow that edition in Libby first, then run this again. Nothing was borrowed."
                )
                return 3

            claim, busy = claim_book_for_hands_on(
                'cli', title, author, media_ids=[chosen_id],
                names=[{'title': loan.get('title') or title, 'author': loan.get('author') or author}],
            )
            if claim is None:
                print(busy)
                return CLAIM_BUSY_EXIT
            claim_log(f"CLI mode claimed '{title}' (OverDrive {chosen_id}).")

            from libby_sync import download_loan_for_sync, record_cli_download
            download = download_loan_for_sync(
                page, loan.get('title') or title, loan.get('author') or author, media_id=chosen_id or None,
            )
            if not download.get('ok'):
                print(
                    f"Parts not verified ({download.get('detail')}). The loan stays checked out; "
                    "run CLI mode again to fill the gaps."
                )
                return 1
            returned = return_audiobook_loan(
                page, download.get('title') or title, download.get('author') or author,
                media_id=chosen_id or None,
            )
            key = record_cli_download(
                title, author, download, chosen_id, returned, state_path=state_path,
            )
            edition_log(f"CLI choice: '{title}' -> OverDrive {chosen_id}; recorded under {key!r}.")
            print(
                f"Verified {download.get('parts') or 0} part(s) in {download.get('path')}"
                + (" and returned the loan." if returned else ". The return did not complete; return it in Libby.")
            )
            return 0 if returned else 1
    finally:
        if claim is not None:
            claim.release()
        try:
            close_fn()
        except Exception:
            pass
        if handle is not None:
            handle.close()


def cmd_cli(args):
    if args.pick is not None and args.media_id:
        print('Pass either --pick or --media-id, not both.')
        return 2
    return run_cli(
        args.title, author=args.author, pick=args.pick, media_id=args.media_id,
        list_only=args.list_only, audiobooks_root=args.audiobooks_root,
        headless=args.headless, display=args.display, private_display=args.private_display,
    )


def cmd_list_goodreads():
    """Print the configured public Goodreads shelf and return an exit code.

    Does not launch a browser and does not read the library card or PIN.
    """
    from goodreads_shelf import cmd_list_goodreads as _list_shelf

    config = _read_config_file_quiet()
    if config is False:
        return 2
    if config is None:
        print(
            f"{CONFIG_FILE} not found. Add GOODREADS_USER_ID (the numeric id from "
            "your public profile URL). No Goodreads password is stored."
        )
        return 2
    text, code = _list_shelf(config)
    print(text)
    return code


def warn_if_known(mode, title, author='', page=None, check_history=False, media_ids=(), state_path=None):
    """Warn when a human-driven mode is about to download a book that is already recorded.

    Looks at the state file's completed bucket, the ledger and the book folders;
    with a page (CLI mode) it also reads Libby's Timeline. It only warns: CLI and
    interactive mode are driven by a person and go ahead. Automatic mode would
    skip this book. Returns True when anything was found.
    """
    found = []
    try:
        import libby_sync
        state = libby_sync.load_sync_state(state_path or libby_sync.SYNC_STATE_FILE)
        record = libby_sync._finished_in_state(state, title, author)
        if record:
            rec = record.get('record') or {}
            found.append(f"the state file has it as completed ({rec.get('source') or 'automatic'}"
                         + (f", {rec['path']}" if rec.get('path') else '') + ")")
        cfg = config if isinstance(config, dict) else {}
        root = cfg.get('_DOWNLOAD_DIR') or resolve_audiobooks_root(cfg)[0]
        ledger = led.load_ledger(led.resolve_ledger_path(root, cfg))
        hit = led.find_entry(ledger, title, author, media_ids=media_ids)
        if hit:
            entry = hit[1]
            found.append(f"the ledger has it ({entry.get('source') or 'ledger'}"
                         + (f", {entry['path']}" if entry.get('path') else '') + ")")
        folder = led.find_folder(led.scan_book_folders(led.existing_book_roots(root, cfg)), title, author)
        if folder:
            found.append(f"a book folder already exists at {folder['path']}")
        if check_history and page is not None and led.history_check_enabled(cfg):
            entries = libby_sync.fetch_libby_history(page)
            event = led.find_history(entries, title, author) if entries else None
            if event:
                found.append(f"Libby's Timeline shows it was borrowed on {event.get('date') or 'an earlier date'}")
    except Exception as exc:
        print(f"[ledger] could not check whether '{title}' was downloaded before: {mask_secrets_in_text(str(exc))}")
        return False
    for line in found:
        print(f"[ledger] Warning: '{title}': {line}.")
    if found:
        print(f"[ledger] Continuing because {mode} is driven by you; automatic mode would skip this book. "
              "If it should be fetched again automatically later, run --forget-book afterwards.")
    return bool(found)


def record_interactive_download(title, author, book_dir, parts, media_ids=()):
    """Ledger entry for a book downloaded from the interactive menu (no state record, the loan stays open)."""
    try:
        from libby_sync import verify_book_parts
        ok, _detail = verify_book_parts(book_dir)
        reached_end = bool((last_download_status or {}).get('reached_end'))
        if not (ok and reached_end):
            print("[ledger] not recording this download: its parts did not verify to the last chapter.")
            return None
        led.mark_download_complete(book_dir)
        cfg = config if isinstance(config, dict) else {}
        root = cfg.get('_DOWNLOAD_DIR') or resolve_audiobooks_root(cfg)[0]
        key = led.record_book(led.resolve_ledger_path(root, cfg), title, author, led.SOURCE_INTERACTIVE,
                              media_ids=media_ids, book_path=book_dir, parts=parts or 0)
        print(f"[ledger] recorded '{title}' in the ledger.")
        return key
    except Exception as exc:
        print(f"[ledger] could not record '{title}': {mask_secrets_in_text(str(exc))}")
        return None


def cmd_forget(args):
    """--forget-book: let automatic mode fetch a book again (clears the ledger, state record and history skip)."""
    from libby_sync import book_sync_key, forget_book_everywhere
    cfg = _read_config_file_quiet() or {}
    root = resolve_audiobooks_root(cfg, cli_override=args.audiobooks_root)[0]
    ledger_path = led.resolve_ledger_path(root, cfg)
    key, cleared = forget_book_everywhere(args.forget_book, args.author, ledger_path=ledger_path)
    print(f"Forgot {args.forget_book!r} ({key}). Cleared: {', '.join(cleared) or 'nothing was recorded'}.")
    print("Automatic mode may borrow and download it again, even though a copy, a folder or a Libby Timeline "
          "entry exists. Nothing was deleted from disk or from Libby.")
    return 0


def cmd_edition(args):
    """--set-edition / --clear-edition: edit the editions section of the sync state."""
    from libby_sync import SYNC_STATE_FILE, book_sync_key, clear_book_edition, set_book_edition
    if args.set_edition is not None and args.clear_edition is not None:
        print('Pass either --set-edition or --clear-edition, not both.')
        return 2
    try:
        if args.set_edition is not None:
            if not args.media_id:
                print('--set-edition needs --media-id.')
                return 2
            key = set_book_edition(
                args.set_edition, args.author, args.media_id, note=args.edition_note,
            )
            print(f"Recorded edition {args.media_id} for '{args.set_edition}' under "
                  f"{key!r} in {SYNC_STATE_FILE}.")
            return 0
        key = book_sync_key(args.clear_edition, args.author)
        if clear_book_edition(args.clear_edition, args.author):
            print(f"Cleared the recorded edition for {key!r}.")
        else:
            print(f"No recorded edition for {key!r}. Nothing changed.")
        return 0
    except ValueError as exc:
        print(exc)
        return 2


def _read_config_quietly():
    """The saved libby_config.json as a dict, or {} when it is missing or unreadable. Prints nothing."""
    try:
        with open(CONFIG_FILE, 'r') as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def main(argv=None):
    """CLI entry. No flags keeps the interactive Libby download flow."""
    parser = argparse.ArgumentParser(description='Download Libby audiobooks.', allow_abbrev=False)
    parser.add_argument(
        '--list-goodreads',
        action='store_true',
        help=(
            'Print title and author from the public Goodreads shelf in '
            'libby_config.json (GOODREADS_USER_ID / GOODREADS_SHELF) and exit. '
            'Does not sign in to Libby.'
        ),
    )
    parser.add_argument(
        '--sync',
        action='store_true',
        help=(
            'Poll the configured Goodreads shelf, place Libby audiobook holds, '
            'download titles that are available or already borrowed, verify the '
            'part files, and return the loans. Borrows and holds with no prompt. '
            'Does not ask before borrowing. Safe to rerun.'
        ),
    )
    parser.add_argument(
        '--recheck-days',
        type=int,
        default=None,
        help=(
            'Days to wait before searching again for a Want to Read title the '
            'library does not carry. Default 30. When this flag is omitted, the '
            'LIBBY_RECHECK_DAYS environment variable or config key is used. Titles '
            'already held or borrowed are not delayed.'
        ),
    )
    parser.add_argument(
        '--limit',
        type=int,
        default=None,
        help='With --sync, process only the first N Want to Read titles (for a test pass). Must be 1 or more.',
    )
    parser.add_argument(
        '--dry-run',
        action='store_true',
        help=('With --sync: read Libby and Goodreads and report what a real pass would do (borrow, hold, '
              'download, return, skip and why, edition picks). Borrows, holds, cancels, returns and '
              'downloads nothing and writes no state or ledger.'),
    )
    parser.add_argument(
        '--audiobooks-root',
        default=None,
        help=(
            'Folder where downloaded audiobooks are saved, for this run only. Overrides the '
            'LIBBY_AUDIOBOOKS_ROOT environment variable and AUDIOBOOKS_ROOT in libby_config.json. '
            'Without any of them, ./Libby_Audiobook_Downloads is used.'
        ),
    )
    parser.add_argument(
        '--set-edition',
        metavar='TITLE',
        default=None,
        help=(
            'Record the audiobook edition to use for TITLE in that book\'s own '
            'sync-state record. Needs --media-id; --author is strongly advised. '
            'Does not sign in to Libby. A running pass picks it up before its next book.'
        ),
    )
    parser.add_argument(
        '--clear-edition',
        metavar='TITLE',
        default=None,
        help='Remove the edition recorded for TITLE (use --author as with --set-edition).',
    )
    parser.add_argument(
        '--author',
        default='',
        help='Goodreads author for --set-edition / --clear-edition (only the last name is keyed).',
    )
    parser.add_argument(
        '--media-id',
        default=None,
        help='OverDrive media id of the chosen audiobook edition, for --set-edition or --title.',
    )
    parser.add_argument(
        '--title',
        metavar='TITLE',
        default=None,
        help=(
            'CLI mode for a book you already borrowed in Libby: list the matching '
            'audiobook editions, pick one (prompt, --pick N, or --media-id ID), check it is '
            'on your loans shelf, download and verify it, return it, and record the pick. '
            'Never borrows. Uses its own browser, display (:67) and log (libby_cli.log).'
        ),
    )
    parser.add_argument('--pick', type=int, default=None,
                        help='With --title, the edition number from the list.')
    parser.add_argument('--list-only', action='store_true',
                        help='With --title, only list the editions; touch nothing else.')
    parser.add_argument('--headless', action='store_true',
                        help='Hands-on modes (CLI mode, --title, and interactive mode): run Chrome headless, with no screen.')
    parser.add_argument('--display', default=None, metavar='X',
                        help='Hands-on modes: use this X display (for example :0). Never the sync loop\'s :66. '
                             'Without a flag the real screen (DISPLAY or WAYLAND_DISPLAY) is used when reachable, '
                             'else a private Xvfb.')
    parser.add_argument('--private-display', action='store_true',
                        help='Hands-on modes: start a private Xvfb (the first free display from :67) '
                             'even when a real screen exists.')
    parser.add_argument(
        '--edition-note',
        default='',
        help='Optional note stored with --set-edition (for example the narrator).',
    )
    parser.add_argument(
        '--forget-book',
        metavar='TITLE',
        default=None,
        help=(
            'Let automatic mode borrow and download TITLE again: clears its ledger entry, completed record, '
            'history skip and failed-download count (use --author as with --set-edition). Deletes no files.'
        ),
    )
    parser.add_argument(
        '--ledger',
        metavar='PATH',
        default=None,
        help=(
            'Ledger file of finished books (default: .libby-downloaded.json in the audiobooks root; '
            'also LIBBY_LEDGER_FILE).'
        ),
    )
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        print(f"--limit must be 1 or more (got {args.limit}). Leave it out to process the whole shelf.")
        return 2
    if args.dry_run and not args.sync:
        print('--dry-run only works with --sync.')
        return 2
    led.set_cli_override(args.ledger)
    if args.forget_book is not None:
        if args.sync or args.list_goodreads or args.title is not None or args.set_edition is not None \
                or args.clear_edition is not None:
            print('--forget-book cannot be combined with --sync, --list-goodreads, --title, or the edition commands.')
            return 2
        return cmd_forget(args)
    screen_flags = bool(args.display or args.private_display or args.headless)
    if screen_flags and (args.sync or args.list_goodreads):
        print('--display, --private-display, and --headless are for the hands-on modes '
              '(--title, CLI mode, and interactive mode). Automatic mode stays on its own display.')
        return 2
    if args.title is not None:
        if args.set_edition is not None or args.clear_edition is not None or args.sync or args.list_goodreads:
            print('--title cannot be combined with --sync, --list-goodreads, or the edition commands.')
            return 2
        return cmd_cli(args)
    if args.set_edition is not None or args.clear_edition is not None:
        return cmd_edition(args)
    if args.list_goodreads and args.sync:
        print('Pass either --list-goodreads or --sync, not both.')
        return 2
    if args.list_goodreads:
        return cmd_list_goodreads()
    if args.sync:
        from libby_sync import resolve_recheck_days
        try:
            recheck_days = resolve_recheck_days(args.recheck_days, config=_read_config_quietly())
        except ValueError as exc:
            print(exc)
            return 2
        code = run(
            sync=True, audiobooks_root=args.audiobooks_root,
            recheck_days=recheck_days, limit=args.limit, dry_run=args.dry_run,
        )
        return code if isinstance(code, int) else 1
    return cmd_interactive(args)


# --- How to Run ---
if __name__ == "__main__":
    install_termination_handlers()
    _target = log_target_for_argv(sys.argv[1:])
    if _target is None:
        # Edition bookkeeping only edits the state file. No log.
        sys.exit(main())
    sys.exit(run_with_log(_target[0], _target[1], main))
