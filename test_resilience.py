"""Browser relaunch, partner-library screens, loan limit, card-safe snapshots.

No real browser: fake pages and locators stand in for Playwright.
"""
import json
import os
import tempfile
import unittest
import unittest.mock
from unittest.mock import patch

import libby_download as ld
import test_support

test_support.isolate_claims()

import libby_sync
from libby_sync import _sync_one_book, book_sync_key, sync_goodreads_to_libby

CARD = '29999012345678'  # fake 14-digit card for tests
CFG = {'LIBRARY_CARD_NUMBER': CARD, 'LIBBY_PASSWORD': '0000'}
CLOSED = 'Page.goto: Target page, context or browser has been closed'


class FakeLocator:
    def __init__(self, page, selector):
        self.page = page
        self.selector = selector

    def _el(self):
        return self.page.element_for(self.selector)

    def count(self):
        return 1 if self._el() else 0

    @property
    def first(self):
        return self

    def nth(self, _i):
        return self

    def is_visible(self):
        return bool(self._el())

    def click(self, timeout=None):
        self.page.clicks.append(self.selector)
        self.page.on_click(self.selector)

    def scroll_into_view_if_needed(self):
        pass

    def inner_text(self, timeout=None):
        el = self._el()
        return el if isinstance(el, str) else self.page.body_text()


class CircPage:
    """Screens: checking -> confirm -> success, or error -> confirm."""

    def __init__(self, screen='checking', loans='3 of 10 loans'):
        self.screen = screen
        self.loans = loans
        self.clicks = []

    def element_for(self, selector):
        if 'interview-answer' in selector or 'interview-answers' in selector:
            return self.screen == 'checking'
        if 'Try Again' in selector:
            return self.screen == 'error'
        if 'circ-confirm-button' in selector:
            return self.screen == 'confirm'
        if 'library-card-spoken-counts' in selector:
            return f'{self.loans} 1 of 10 holds' if self.screen in ('confirm', 'checking') else None
        if selector == 'body':
            return self.body_text()
        return None

    def body_text(self):
        return {
            'error': "Something didn't work. Try Again Keep Browsing Go To Shelf",
            'checking': f'Checking This title is at Merrimack Valley Library Consortium. {self.loans}',
            'confirm': f'Borrowing {self.loans} Borrow',
            'success': 'Borrowed until',
        }.get(self.screen, '')

    def on_click(self, selector):
        if 'interview-answer' in selector or 'interview-answers' in selector:
            self.screen = 'confirm'
        elif 'Try Again' in selector:
            self.screen = 'confirm'
        elif 'circ-confirm-button' in selector:
            self.screen = 'success'

    def locator(self, selector):
        return FakeLocator(self, selector)

    def wait_for_load_state(self, *a, **k):
        pass


def _no_sleep(*_a, **_k):
    return None


class TestClosedBrowserDetection(unittest.TestCase):
    def test_closed_target_messages(self):
        self.assertTrue(ld.is_closed_target_error(Exception(CLOSED)))
        self.assertTrue(ld.is_closed_target_error('Browser has been closed'))
        self.assertFalse(ld.is_closed_target_error(Exception('Timeout 15000ms exceeded')))

    def test_page_is_alive(self):
        class Browser:
            def __init__(self, up):
                self.up = up

            def is_connected(self):
                return self.up

        class Ctx:
            def __init__(self, up):
                self.browser = Browser(up)

        class Page:
            def __init__(self, closed=False, up=True, eval_error=None):
                self.closed = closed
                self.context = Ctx(up)
                self.eval_error = eval_error

            def is_closed(self):
                return self.closed

            def evaluate(self, _js):
                if self.eval_error:
                    raise Exception(self.eval_error)
                return 1

        self.assertTrue(ld.page_is_alive(Page()))
        self.assertFalse(ld.page_is_alive(Page(closed=True)))
        self.assertFalse(ld.page_is_alive(Page(up=False)))
        self.assertFalse(ld.page_is_alive(Page(eval_error=CLOSED)))
        # A navigation in flight is not a dead browser.
        self.assertTrue(ld.page_is_alive(Page(eval_error='Execution context was destroyed')))
        self.assertFalse(ld.page_is_alive(None))


class FakeSession:
    """BrowserSession stand-in: page objects are strings; ``kill`` marks the current one dead."""

    def __init__(self, relaunch_ok=True):
        self.page = 'page-1'
        self.dead = set()
        self.relaunches = 0
        self.relaunch_ok = relaunch_ok

    def alive(self):
        return self.page not in self.dead

    def kill(self):
        self.dead.add(self.page)

    def relaunch(self):
        if not self.relaunch_ok:
            return False
        self.relaunches += 1
        self.page = f'page-{self.relaunches + 1}'
        return True


class TestBrowserSession(unittest.TestCase):
    def test_relaunch_retries_then_succeeds(self):
        calls = []

        def launcher():
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError('chrome failed to start')
            return object(), f'page{len(calls)}'

        session = ld.BrowserSession(launcher, max_attempts=3, sleep=_no_sleep)
        session.start()
        self.assertTrue(session.relaunch())
        self.assertEqual(session.page, 'page3')
        self.assertFalse(session.gave_up)

    def test_relaunch_gives_up_after_consecutive_failures(self):
        attempts = []

        def launcher():
            attempts.append(1)
            if len(attempts) > 1:
                raise RuntimeError('no display')
            return object(), 'page'

        session = ld.BrowserSession(launcher, max_attempts=3, sleep=_no_sleep)
        session.start()
        self.assertFalse(session.relaunch())
        self.assertTrue(session.gave_up)
        self.assertEqual(len(attempts), 4)

    def test_relaunch_cap_per_pass(self):
        session = ld.BrowserSession(lambda: (object(), 'p'), max_relaunches=2, sleep=_no_sleep)
        session.start()
        self.assertTrue(session.relaunch())
        self.assertTrue(session.relaunch())
        self.assertFalse(session.relaunch())
        self.assertTrue(session.gave_up)


class TestSyncLoopRecovers(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.state_path = os.path.join(self._tmp.name, 'state.json')

    def tearDown(self):
        self._tmp.cleanup()

    def _books(self, n):
        return {'complete': True, 'books': [{'title': f'Book {i}', 'author': 'A Writer'} for i in range(n)]}

    def test_closed_browser_is_relaunched_and_the_title_retried(self):
        session = FakeSession()
        seen = []

        def one_book(page, title, author, state, state_path, summary, **_k):
            seen.append((page, title))
            if title == 'Book 1' and page == 'page-1':
                summary['failed'] += 1  # what a swallowed closed-page error looks like
                session.kill()
                return
            if page in session.dead:
                raise RuntimeError(CLOSED)
            summary['placed'] += 1

        with patch('libby_sync.ensure_library_key', return_value='bpl'), \
                patch('goodreads_shelf.fetch_want_to_read', return_value=self._books(4)), \
                patch('libby_sync._sync_one_book', side_effect=one_book):
            rc = sync_goodreads_to_libby('page-1', state_path=self.state_path, config={}, session=session)
        self.assertEqual(rc, 0)
        self.assertEqual(session.relaunches, 1)
        self.assertEqual(seen, [
            ('page-1', 'Book 0'), ('page-1', 'Book 1'), ('page-2', 'Book 1'),
            ('page-2', 'Book 2'), ('page-2', 'Book 3'),
        ])

    def test_pass_stops_early_when_relaunch_fails(self):
        session = FakeSession(relaunch_ok=False)
        seen = []

        def one_book(page, title, *a, **k):
            seen.append(title)
            if title == 'Book 1':
                session.kill()
                raise RuntimeError(CLOSED)

        with patch('libby_sync.ensure_library_key', return_value='bpl'), \
                patch('goodreads_shelf.fetch_want_to_read', return_value=self._books(5)), \
                patch('libby_sync._sync_one_book', side_effect=one_book):
            rc = sync_goodreads_to_libby('page-1', state_path=self.state_path, config={}, session=session)
        self.assertEqual(rc, ld.EXIT_BROWSER_FAILED)
        self.assertEqual(seen, ['Book 0', 'Book 1'])
        state = json.load(open(self.state_path))
        self.assertIn(book_sync_key('Book 1', 'A Writer'), state['errors'])


class TestCardNeverSaved(unittest.TestCase):
    def setUp(self):
        # Snapshots and diagnostic screenshots are written only with LIBBY_DEBUG=1.
        env = patch.dict(os.environ, {'LIBBY_DEBUG': '1'})
        env.start()
        self.addCleanup(env.stop)

    def test_mask_and_detect(self):
        text = f'Library Card: {CARD} at Boston Public Library'
        self.assertTrue(ld.text_shows_card_number(text, CFG))
        masked = ld.mask_secrets_in_text(text, CFG)
        self.assertNotIn(CARD, masked)
        self.assertIn('****5678', masked)
        self.assertFalse(ld.text_shows_card_number(masked, CFG))

    def _page(self, html, inputs=()):
        class Frame:
            url = 'https://libbyapp.com/'

            def evaluate(self, _js):
                return list(inputs)

            def content(self):
                return html

        class Page:
            frames = [Frame()]
            shots = []

            def content(self):
                return html

            def screenshot(self, path=None, **_k):
                self.shots.append(path)
                open(path, 'wb').write(b'png')

        return Page()

    def test_snapshot_masks_html_and_skips_png_when_card_is_shown(self):
        page = self._page(f'<span>Library Card: {CARD}</span>')
        with tempfile.TemporaryDirectory() as folder, patch.object(ld, 'config', dict(CFG)), \
                patch.object(ld, 'SNAPSHOT_DIR', folder):
            ld.save_snapshot(page, 'borrow_sheet')
            files = os.listdir(folder)
            self.assertEqual([f for f in files if f.endswith('.png')], [])
            html = open(os.path.join(folder, [f for f in files if f.endswith('.html')][0])).read()
            self.assertNotIn(CARD, html)
            self.assertIn('****5678', html)

    def test_snapshot_keeps_png_for_screens_without_the_card(self):
        page = self._page('<span>Search results</span>')
        with tempfile.TemporaryDirectory() as folder, patch.object(ld, 'config', dict(CFG)), \
                patch.object(ld, 'SNAPSHOT_DIR', folder):
            ld.save_snapshot(page, 'search')
            self.assertEqual(len([f for f in os.listdir(folder) if f.endswith('.png')]), 1)

    def test_debug_screenshot_skips_a_typed_card_or_pin(self):
        for inputs in ([{'type': 'text', 'value': CARD}], [{'type': 'password', 'value': '0000'}]):
            page = self._page('<input>', inputs=inputs)
            with tempfile.TemporaryDirectory() as folder, patch.object(ld, 'config', dict(CFG)), \
                    patch.object(ld, 'DEBUG_SCREENSHOT_DIR', folder):
                self.assertEqual(ld.save_debug_screenshot(page, '08_after_card_number_input.png'), '')
                self.assertEqual(os.listdir(folder), [])

    def test_unreadable_page_fails_closed(self):
        class Broken:
            def content(self):
                raise RuntimeError('gone')

        self.assertTrue(ld.page_shows_secret(Broken(), cfg=CFG))


class TestLoanCounts(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(ld.parse_loan_counts('3 of 10 loans 1 of 10 holds'), (3, 10))
        self.assertEqual(ld.parse_loan_counts('-- of -- loans 2 of 10 loans'), (2, 10))
        self.assertIsNone(ld.parse_loan_counts('[?] of [?] loans'))

    def test_limit_from_config(self):
        self.assertEqual(ld.loan_limit_from_config({}), 10)
        self.assertEqual(ld.loan_limit_from_config({'LIBBY_LOAN_LIMIT': '6'}), 6)
        self.assertEqual(ld.loan_limit_from_config({'LIBBY_LOAN_LIMIT': 'x'}), 10)

    def test_count_shelf_loans_unreadable(self):
        self.assertIsNone(ld.count_shelf_loans(object()))


class TestCircScreens(unittest.TestCase):
    def setUp(self):
        self._sleep = patch('libby_download.time.sleep', _no_sleep)
        self._sleep.start()

    def tearDown(self):
        self._sleep.stop()

    def test_partner_checking_screen_is_continued(self):
        page = CircPage('checking')
        self.assertEqual(ld._confirm_circ_action(page, 'hold'), ld.CIRC_CONFIRMED)
        self.assertTrue(any('interview-answer' in c for c in page.clicks))
        self.assertTrue(any('circ-confirm-button' in c for c in page.clicks))

    def test_partner_access_setup_is_waited_out(self):
        page = CircPage('setup')
        ticks = {'n': 0}

        def body_text():
            ticks['n'] += 1
            if ticks['n'] > 30:
                page.screen = 'confirm'
            return 'Setting up your access at CW MARS…' if page.screen == 'setup' else 'Borrowing 3 of 10 loans'

        page.body_text = body_text
        clock = {'t': 0.0}

        def fake_time():
            clock["t"] += 1.0  # time moves on; setup outlasts one 15s timeout
            return clock['t']

        with patch('libby_download.time.time', fake_time):
            self.assertEqual(ld._confirm_circ_action(page, 'borrow'), ld.CIRC_CONFIRMED)

    def test_try_again_after_error(self):
        page = CircPage('error')
        self.assertEqual(ld._confirm_circ_action(page, 'borrow'), ld.CIRC_CONFIRMED)
        self.assertTrue(any('Try Again' in c for c in page.clicks))

    def test_borrow_not_confirmed_at_loan_limit(self):
        page = CircPage('confirm', loans='10 of 10 loans')
        self.assertEqual(ld._confirm_circ_action(page, 'borrow'), ld.CIRC_LOAN_CAP)
        self.assertFalse(any('circ-confirm-button' in c for c in page.clicks))

    def test_hold_is_still_placed_at_loan_limit(self):
        page = CircPage('confirm', loans='10 of 10 loans')
        self.assertEqual(ld._confirm_circ_action(page, 'hold'), ld.CIRC_CONFIRMED)

    def test_retry_after_circ_error(self):
        page = CircPage('error')
        self.assertTrue(ld.retry_after_circ_error(page, 'borrow', 1))
        self.assertEqual(page.screen, 'success')
        self.assertFalse(ld.retry_after_circ_error(CircPage('error'), 'borrow', 0))


class TestPlaceHoldDefersAtLimit(unittest.TestCase):
    def _place(self, allow_borrow=True, borrow_result=True):
        chosen = {'title': 'Dune', 'author': 'Frank Herbert', '_tile': None}
        with patch('libby_download.current_library_key', return_value=''), \
                patch('libby_download._search_and_open_audiobook', return_value=(chosen, 'match')), \
                patch('libby_download.collect_title_action_labels', return_value=(['Borrow', 'Play Sample'], '')), \
                patch('libby_download.borrow_audiobook_from_title_page', return_value=borrow_result) as borrow:
            result = ld.place_audiobook_hold(object(), 'Dune', 'Frank Herbert', allow_borrow=allow_borrow)
        return result, borrow

    def test_available_now_is_deferred_when_borrowing_is_off(self):
        result, borrow = self._place(allow_borrow=False)
        self.assertEqual(result['status'], ld.HOLD_DEFERRED)
        borrow.assert_not_called()

    def test_loan_cap_on_the_sheet_defers(self):
        result, _ = self._place(borrow_result=ld.CIRC_LOAN_CAP)
        self.assertEqual(result['status'], ld.HOLD_DEFERRED)

    def test_normal_borrow(self):
        result, _ = self._place()
        self.assertEqual(result['status'], ld.HOLD_BORROWED)


class TestSyncLoanCap(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.state_path = os.path.join(self._tmp.name, 'state.json')
        self.state = {'version': 1, 'completed': {}, 'holds': {}, 'skipped': {}, 'errors': {}}
        self.summary = {'skip_done': 0, 'waiting': 0, 'placed': 0, 'downloaded': 0,
                        'returned': 0, 'not_owned': 0, 'failed': 0}

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, loan_count, holds=(), place_result=None):
        with patch('libby_sync.navigate_to_shelf', return_value=True), \
                patch('libby_sync._loan_entries', return_value=[]), \
                patch('libby_sync._collect_hold_entries', return_value=list(holds)), \
                patch('libby_sync.count_shelf_loans', return_value=loan_count), \
                patch('libby_sync.place_audiobook_hold', return_value=place_result) as place, \
                patch('libby_sync.borrow_audiobook_hold', return_value=True) as borrow, \
                patch('libby_sync.download_loan_for_sync') as download:
            _sync_one_book(object(), 'Dune', 'Frank Herbert', self.state, self.state_path, self.summary)
        return place, borrow, download

    def test_at_limit_search_runs_without_borrowing(self):
        place, _b, _d = self._run(10, place_result={
            'status': ld.HOLD_DEFERRED, 'title': 'Dune', 'author': 'Frank Herbert', 'detail': 'limit'})
        self.assertEqual(place.call_args.kwargs.get('allow_borrow'), False)
        self.assertEqual(self.summary['deferred'], 1)
        self.assertEqual(self.summary['failed'], 0)
        self.assertIn(book_sync_key('Dune', 'Frank Herbert'), self.state['deferred'])

    def test_at_limit_a_hold_is_still_placed(self):
        _p, _b, _d = self._run(10, place_result={
            'status': ld.HOLD_PLACED, 'title': 'Dune', 'author': 'Frank Herbert'})
        self.assertEqual(self.summary['placed'], 1)

    def test_ready_hold_is_not_borrowed_at_limit(self):
        hold = {'title': 'Dune', 'author': 'Frank Herbert', 'status': 'Ready', 'ready': True, 'index': 0}
        _p, borrow, download = self._run(10, holds=[hold])
        borrow.assert_not_called()
        download.assert_not_called()
        self.assertEqual(self.summary['deferred'], 1)

    def test_under_limit_borrows_normally(self):
        place, _b, _d = self._run(8, place_result={
            'status': ld.HOLD_PLACED, 'title': 'Dune', 'author': 'Frank Herbert'})
        self.assertNotIn('allow_borrow', place.call_args.kwargs)


class TestDownloadRetryAndCompleteness(unittest.TestCase):
    def test_missing_parts_are_retried_once_from_the_shelf(self):
        bad = {'ok': False, 'path': '/b', 'detail': 'missing parts [5, 6]'}
        good = {'ok': True, 'path': '/b', 'detail': '7 parts'}
        with patch('libby_sync._download_loan_once', side_effect=[bad, good]) as once, \
                patch('libby_sync.page_is_alive', return_value=True):
            result = libby_sync.download_loan_for_sync('page', 'Protector', 'Larry Niven', True)
        self.assertTrue(result['ok'])
        self.assertEqual(once.call_args_list[1].args[3], False)

    def test_no_retry_on_a_dead_page(self):
        bad = {'ok': False, 'path': '/b', 'detail': 'missing parts [67]'}
        with patch('libby_sync._download_loan_once', return_value=bad) as once, \
                patch('libby_sync.page_is_alive', return_value=False):
            libby_sync.download_loan_for_sync('page', 'Songs of the Dead', '', False)
        self.assertEqual(once.call_count, 1)

    def _once(self, status, files=('Part_01.mp3', 'Part_02.mp3')):
        folder = tempfile.mkdtemp()
        for name in files:
            open(os.path.join(folder, name), 'wb').close()

        def fake_download(*_a, **_k):
            ld.last_download_status.update(status)
            return len(files)

        with patch.object(ld, 'config', {'_DOWNLOAD_DIR': '/root'}), \
                patch('libby_sync.navigate_to_shelf', return_value=True), \
                patch('libby_sync.build_book_download_dir', return_value=folder), \
                patch('libby_sync.download_cover_image'), \
                patch('libby_sync.click_open_audiobook', return_value=True), \
                patch('libby_sync.scrape_borrow_success_biblio', return_value=('T', 'A')), \
                patch('libby_sync.time.sleep', _no_sleep), \
                patch('libby_sync.download_playing_audiobook', side_effect=fake_download):
            class P:
                def wait_for_load_state(self, *a, **k):
                    pass
            return libby_sync._download_loan_once(P(), 'T', 'A', True)

    def test_contiguous_parts_without_reaching_the_end_are_not_complete(self):
        result = self._once({'player_ready': True, 'reached_end': False})
        self.assertFalse(result['ok'])
        self.assertIn('last chapter', result['detail'])

    def test_complete_when_the_end_was_reached(self):
        self.assertTrue(self._once({'player_ready': True, 'reached_end': True})['ok'])


class TestSpineUrls(unittest.TestCase):
    def test_extract_relative_and_absolute(self):
        text = ('{"spine":[{"path":"%7BAB%7DFmt425-Part01.mp3?cmpt=eyJzcGluZSI6MH0=--fed3"},'
                '{"path":"https://dewey-1.listen.libbyapp.com/%7BAB%7DFmt425-Part02.mp3?cmpt=eyJzcGluZSI6MX0=--aa11"}]}')
        found = ld.extract_spine_urls(text, 'https://dewey-1.listen.libbyapp.com/openbook.json')
        self.assertEqual(sorted(found), [1, 2])
        self.assertTrue(found[1].startswith('https://dewey-1.listen.libbyapp.com/'))
        self.assertIn('Part02.mp3?cmpt=', found[2])

    def test_early_part_url_is_kept_before_downloads_start(self):
        ld.reset_download_state()

        class Req:
            url = 'https://dewey-1.listen.libbyapp.com/%7BAB%7DFmt425-Part01.mp3?cmpt=eyJzcGluZSI6MH0=--fed3'

        ld.handle_request(Req())
        self.assertIn(1, ld._signed_spine_urls)
        self.assertEqual(ld.found_parts, set())
        ld.reset_download_state()


class TestPlayerReady(unittest.TestCase):
    def test_reload_until_controls_show(self):
        state = {'reloads': 0}

        class Btn:
            def wait_for(self, state=None, timeout=None):
                if page_state['reloads'] < 1:
                    raise ld.PlaywrightTimeoutError('not yet')

        page_state = state

        class Loc:
            first = Btn()

        class Frame:
            def locator(self, _s):
                return Loc()

        class Page:
            def frame_locator(self, _s):
                return Frame()

            def reload(self, **_k):
                state['reloads'] += 1

        with patch('libby_download.time.sleep', _no_sleep):
            self.assertTrue(ld.wait_for_player_ready(Page(), reloads=2, timeout_ms=10))
            state['reloads'] = -5
            self.assertFalse(ld.wait_for_player_ready(Page(), reloads=2, timeout_ms=10))


if __name__ == '__main__':
    unittest.main()


class TestReserves(unittest.TestCase):
    def test_reserve_config(self):
        self.assertEqual(ld.reserve_holds_from_config({}), 1)
        self.assertEqual(ld.reserve_loans_from_config({}), 1)
        self.assertEqual(ld.reserve_holds_from_config({'LIBBY_RESERVE_HOLDS': '2'}), 2)
        self.assertEqual(ld.reserve_loans_from_config({'LIBBY_RESERVE_LOANS': 0}), 0)
        self.assertEqual(ld.reserve_loans_from_config({'LIBBY_RESERVE_LOANS': 'x'}), 1)
        self.assertEqual(ld.hold_limit_from_config({}), 10)

    def test_parse_hold_counts(self):
        self.assertEqual(ld.parse_hold_counts('2 of 10 loans 3 of 10 holds'), (3, 10))
        self.assertIsNone(ld.parse_hold_counts('-- of -- holds'))

    def test_borrow_sheet_keeps_one_loan_free(self):
        page = CircPage('confirm', loans='9 of 10 loans')
        with patch('libby_download.time.sleep', _no_sleep):
            self.assertEqual(ld._confirm_circ_action(page, 'borrow'), ld.CIRC_LOAN_CAP)
        self.assertFalse(any('circ-confirm-button' in c for c in page.clicks))
        page = CircPage('confirm', loans='8 of 10 loans')
        with patch('libby_download.time.sleep', _no_sleep):
            self.assertEqual(ld._confirm_circ_action(page, 'borrow'), ld.CIRC_CONFIRMED)

    def test_hold_sheet_keeps_one_hold_free(self):
        class HoldPage(CircPage):
            def __init__(self, holds):
                super().__init__('confirm')
                self.holds = holds

            def element_for(self, selector):
                if 'library-card-spoken-counts' in selector:
                    return f'3 of 10 loans {self.holds}'
                return super().element_for(selector)

        page = HoldPage('9 of 10 holds')
        with patch('libby_download.time.sleep', _no_sleep):
            self.assertEqual(ld._confirm_circ_action(page, 'hold', hold_guard=lambda: True), ld.CIRC_HOLD_RESERVED)
        self.assertFalse(any('circ-confirm-button' in c for c in page.clicks))
        page = HoldPage('8 of 10 holds')
        with patch('libby_download.time.sleep', _no_sleep):
            self.assertEqual(ld._confirm_circ_action(page, 'hold', hold_guard=lambda: True), ld.CIRC_CONFIRMED)
        # Without the guard (other callers) the hold sheet is not limited.
        page = HoldPage('9 of 10 holds')
        with patch('libby_download.time.sleep', _no_sleep):
            self.assertEqual(ld._confirm_circ_action(page, 'hold'), ld.CIRC_CONFIRMED)


class ShelfCountPage:
    def __init__(self, holds):
        self.holds = holds

    def locator(self, selector):
        page = self

        class L:
            def count(self):
                return 1 if 'holds-count' in selector else 0

            @property
            def first(self):
                return self

            def text_content(self):
                return str(page.holds)

            def inner_text(self, timeout=None):
                return ''
        return L()


class TestSyncHoldReserve(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.state_path = os.path.join(self._tmp.name, 'state.json')
        self.state = {'version': 1, 'completed': {}, 'holds': {}, 'skipped': {}, 'errors': {}}
        self.summary = {'skip_done': 0, 'waiting': 0, 'placed': 0, 'downloaded': 0,
                        'returned': 0, 'not_owned': 0, 'deferred': 0, 'failed': 0}

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, holds_on_shelf, place_result=None, loans=0):
        page = ShelfCountPage(holds_on_shelf)
        # The card limits were read from Libby this pass (limit 15 here).
        ld.HOLD_CARD_STATE.update(attempted=True, read_ok=True, home='bpl', last_known={}, cards={
            'bpl': {'library': 'Boston Public Library', 'key': 'bpl', 'residency': 'home',
                    'holds': holds_on_shelf, 'limit': 15, 'titles': []}})

        def place(page, title, author='', allow_borrow=True, hold_guard=None):
            self.guard_allowed = hold_guard() if hold_guard else None
            if place_result is not None:
                return place_result
            if hold_guard and not hold_guard():
                return {'status': ld.HOLD_DEFERRED_HOLDS, 'title': title, 'author': author}
            return {'status': ld.HOLD_PLACED, 'title': title, 'author': author}

        with patch('libby_sync.navigate_to_shelf', return_value=True), \
                patch('libby_sync._loan_entries', return_value=[]), \
                patch('libby_sync._collect_hold_entries', return_value=[]), \
                patch('libby_sync.count_shelf_loans', return_value=loans), \
                patch('libby_sync.place_audiobook_hold', side_effect=place):
            _sync_one_book(page, 'Dune', 'Frank Herbert', self.state, self.state_path, self.summary)
        return self.guard_allowed

    def test_hold_placed_while_two_slots_free(self):
        self.assertTrue(self._run(8))
        self.assertEqual(self.summary['placed'], 1)

    def test_hold_deferred_when_it_would_use_the_last_slot(self):
        self.assertFalse(self._run(9))
        self.assertEqual(self.summary['deferred'], 1)
        self.assertEqual(self.summary['placed'], 0)
        rec = self.state['deferred'][book_sync_key('Dune', 'Frank Herbert')]
        self.assertEqual(rec['reason'], 'hold slot reserved')

    def test_loan_reserve_defers_available_now_at_nine_loans(self):
        self._run(2, loans=9, place_result={'status': ld.HOLD_DEFERRED, 'title': 'Dune',
                                            'author': 'Frank Herbert', 'detail': 'x'})
        rec = self.state['deferred'][book_sync_key('Dune', 'Frank Herbert')]
        self.assertEqual(rec['reason'], 'loan slot reserved')
        self.assertEqual(self.summary['deferred'], 1)


class TestEditionOverride(unittest.TestCase):
    def setUp(self):
        # Book records loaded by another test must not leak into these lookups.
        ld.set_book_editions({})
        self.addCleanup(ld.set_book_editions, {})

    ENTRIES = [
        {'title': 'The Unwanteds', 'author': 'Lisa McMann', 'format': 'audiobook', 'index': 0, 'title_id': '2038255'},
        {'title': 'The Unwanteds', 'author': 'Lisa McMann', 'format': 'audiobook', 'index': 1, 'title_id': '534859'},
    ]

    def test_two_editions_are_ambiguous_without_override(self):
        _row, status = ld.pick_audiobook_search_result(self.ENTRIES, 'The Unwanteds', 'Lisa McMann')
        self.assertEqual(status, ld.HOLD_AMBIGUOUS)

    def test_override_lookup(self):
        cfg = {'LIBBY_EDITION_OVERRIDES': {'The Unwanteds|mcmann': '534859'}}
        self.assertEqual(ld.edition_override_for('The Unwanteds', 'Lisa McMann', cfg), '534859')
        self.assertEqual(ld.edition_override_for('The Unwanteds', 'McMann, Lisa', cfg), '534859')
        self.assertEqual(ld.edition_override_for('Dune', 'Frank Herbert', cfg), '')
        self.assertEqual(ld.edition_override_for('The Unwanteds', 'Lisa McMann', {}), '')

    def _search(self, cfg):
        scope = unittest.mock.MagicMock()
        with patch.object(ld, 'config', cfg), \
                patch('libby_download._run_one_search', return_value=('results', True)), \
                patch('libby_download._search_result_scope', return_value=scope), \
                patch('libby_download.collect_libby_search_entries', return_value=[dict(e) for e in self.ENTRIES]):
            return ld._search_and_open_audiobook(object(), 'The Unwanteds', 'Lisa McMann')

    def test_search_picks_the_overridden_edition(self):
        chosen, status = self._search({'LIBBY_EDITION_OVERRIDES': {'The Unwanteds|mcmann': '534859'}})
        self.assertEqual(status, 'match')
        self.assertEqual(chosen['title_id'], '534859')
        self.assertEqual(chosen['index'], 1)

    def test_search_without_override_applies_the_edition_policy(self):
        editions, status = self._search({})
        self.assertEqual(status, ld.HOLD_MULTIPLE)
        self.assertEqual(len(editions), 2)
