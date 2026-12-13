"""Search-page readiness, tile parsing and tile actions against sanitized live fixtures.

The fixtures in fixtures/libby_search_*.html were saved from a signed-in Libby
search page on 2026-12-10 and stripped of covers, blurbs, ids and circulation
history. Browser tests load them at a libbyapp.com /search/ URL through
page.route, so no network is used. They are skipped when Chrome or Chromium
cannot be launched.
"""
import os
import unittest
from unittest.mock import patch

import requests

import goodreads_shelf
import libby_download as ld
import test_support

test_support.isolate_claims()


HERE = os.path.dirname(os.path.abspath(__file__))


def _fixture(name):
    with open(os.path.join(HERE, 'fixtures', name), encoding='utf-8') as handle:
        return handle.read()


class TestReadinessClassifier(unittest.TestCase):
    def test_marker_with_tiles_is_results_even_if_a_spinner_is_reported(self):
        self.assertEqual(
            ld.classify_search_readiness(
                spinner_visible=True, has_results_container=True, result_tile_count=3,
                visible_text='5 TITLES IN\nSearch Results\nPage 1 of 1',
            ),
            'results',
        )

    def test_spinner_without_marker_is_loading(self):
        self.assertEqual(
            ld.classify_search_readiness(
                spinner_visible=True, has_results_container=True, result_tile_count=3,
                visible_text='',
            ),
            'loading',
        )

    def test_explicit_no_results(self):
        self.assertEqual(
            ld.classify_search_readiness(
                visible_text='Search Results\nNo results.\nWe couldn’t find any titles',
            ),
            'no_results',
        )

    def test_empty_container_without_copy_is_not_ready(self):
        self.assertEqual(
            ld.classify_search_readiness(has_results_container=True, visible_text='Search Results'),
            'not_ready',
        )

    def test_ready_markers(self):
        self.assertTrue(ld.search_ready_marker_present('x\nSearch Results\ny'))
        self.assertTrue(ld.search_ready_marker_present('Page 2 of 7'))
        self.assertFalse(ld.search_ready_marker_present('Searching…'))


class TestTileLabels(unittest.TestCase):
    def test_author_from_link_label(self):
        self.assertEqual(
            ld.author_from_tile_label("Audiobook: Ringworld, by Larry Niven"), 'Larry Niven',
        )
        self.assertEqual(ld.author_from_tile_label('Audiobook: Ringworld'), '')

    def test_tile_actions(self):
        status = 'Title Status: Available to borrow'
        labels = ['#1 in series', 'Ringworld', 'Borrow', 'Play Sample', 'Save', 'Borrowed 1 Jan']
        self.assertEqual(ld.classify_libby_title_actions(labels, status), ld.HOLD_AVAILABLE_NOW)
        labels = ['#3 in series', 'Place Hold', 'Play Sample', 'Save']
        self.assertEqual(
            ld.classify_libby_title_actions(labels, 'Title Status: Wait list, ~2 weeks'),
            ld.HOLD_CAN_PLACE,
        )
        labels = ['Cascadia', 'Notify Me', 'Awaiting Sample', 'Save']
        self.assertEqual(
            ld.classify_libby_title_actions(
                labels, 'Title Status: Not owned by your library, but you can add a Notify Me tag',
            ),
            ld.HOLD_NOT_OWNED,
        )


class TestSettledMissIsNotOwned(unittest.TestCase):
    def test_settled_search_without_audiobook_is_not_owned(self):
        with patch.object(ld, 'current_library_key', return_value='bpl'), \
                patch.object(ld, 'thunder_audiobook_verdict', return_value=('unknown', '')), \
                patch.object(ld, '_search_and_open_audiobook', return_value=(None, ld.HOLD_NOT_FOUND)):
            result = ld.place_audiobook_hold(object(), 'Some Title', 'Some Author')
        self.assertEqual(result['status'], ld.HOLD_NOT_OWNED)

    def test_unsettled_search_is_failed_not_not_owned(self):
        with patch.object(ld, 'current_library_key', return_value='bpl'), \
                patch.object(ld, 'thunder_audiobook_verdict', return_value=('unknown', '')), \
                patch.object(ld, '_search_and_open_audiobook', return_value=(None, ld.HOLD_FAILED)):
            result = ld.place_audiobook_hold(object(), 'Some Title', 'Some Author')
        self.assertEqual(result['status'], ld.HOLD_FAILED)


class _Resp:
    status_code = 200
    text = 'ok'


class TestGoodreadsRetry(unittest.TestCase):
    def test_read_timeout_is_retried(self):
        calls = []

        def request(url, **kwargs):
            calls.append(url)
            if len(calls) < 3:
                raise requests.exceptions.ReadTimeout('read timed out')
            return _Resp()

        sleeps = []
        status, text = goodreads_shelf._default_get(
            'https://example.invalid', request=request, sleep=sleeps.append,
        )
        self.assertEqual((status, text), (200, 'ok'))
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, [5, 15])

    def test_gives_up_after_three_attempts(self):
        def request(url, **kwargs):
            raise requests.exceptions.ReadTimeout('read timed out')

        with self.assertRaises(requests.exceptions.ReadTimeout):
            goodreads_shelf._default_get('https://example.invalid', request=request, sleep=lambda s: None)

    def test_unreadable_shelf_exits_3(self):
        import libby_sync
        with patch.object(libby_sync, 'ensure_library_key', return_value='bpl'), \
                patch('goodreads_shelf.fetch_want_to_read', side_effect=requests.exceptions.ReadTimeout('x')):
            code = libby_sync.sync_goodreads_to_libby(object(), state_path=os.devnull + '.x', config={})
        self.assertEqual(code, 3)


class TestLimitFlag(unittest.TestCase):
    def test_limit_processes_first_n(self):
        import tempfile
        import libby_sync
        books = [{'title': f'T{i}', 'author': 'A'} for i in range(6)]
        seen = []
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(libby_sync, 'ensure_library_key', return_value='bpl'), \
                patch('goodreads_shelf.fetch_want_to_read', return_value={'books': books, 'complete': True}), \
                patch.object(libby_sync, '_sync_one_book', side_effect=lambda page, t, *a, **k: seen.append(t)):
            libby_sync.sync_goodreads_to_libby(
                object(), state_path=os.path.join(tmp, 's.json'), config={}, limit=2,
            )
        self.assertEqual(seen, ['T0', 'T1'])


def _launch(p):
    for kwargs in ({'channel': 'chrome', 'headless': True}, {'headless': True}):
        try:
            return p.chromium.launch(**kwargs)
        except Exception:
            continue
    return None


class TestSearchPageInBrowser(unittest.TestCase):
    URL = 'https://libbyapp.com/search/bpl/search/query-Ringworld%20Larry%20Niven/page-1'

    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:  # pragma: no cover
            raise unittest.SkipTest(f'playwright unavailable: {exc}')
        cls._pw = sync_playwright().start()
        cls.browser = _launch(cls._pw)
        if cls.browser is None:
            cls._pw.stop()
            raise unittest.SkipTest('no Chrome/Chromium to launch')

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls._pw.stop()

    def _open(self, fixture, url=None):
        page = self.browser.new_page()
        body = _fixture(fixture)
        page.route('**/*', lambda route: route.fulfill(status=200, content_type='text/html', body=body))
        page.goto(url or self.URL)
        self.addCleanup(page.close)
        return page

    def test_hidden_spinners_do_not_block_readiness(self):
        page = self._open('libby_search_results.html')
        self.assertFalse(ld._search_spinner_visible(page))
        self.assertEqual(ld.read_search_readiness(page), 'results')

    def test_visible_spinner_in_main_area_is_loading(self):
        page = self._open('libby_search_results.html')
        page.evaluate("""() => {
            document.querySelector('header').remove();
            document.querySelector('.page-marker').remove();
            const s = document.createElement('div');
            s.className = 'shibui-spinner'; s.style.width = '40px'; s.style.height = '40px';
            document.querySelector('main').appendChild(s);
        }""")
        self.assertTrue(ld._search_spinner_visible(page))
        self.assertEqual(ld.read_search_readiness(page), 'loading')

    def test_no_results_page(self):
        page = self._open('libby_search_no_results.html',
                          'https://libbyapp.com/search/bpl/search/query-zzqxv/page-1')
        self.assertEqual(ld.read_search_readiness(page), 'no_results')

    def test_title_list_not_used_off_the_search_route(self):
        page = self._open('libby_search_results.html', 'https://libbyapp.com/shelf')
        self.assertIsNone(ld._search_result_scope(page))

    def test_tiles_parse_title_author_format(self):
        page = self._open('libby_search_results.html')
        entries = ld.collect_libby_search_entries(page)
        self.assertEqual(len(entries), 5)
        self.assertEqual(entries[0]['title'], 'Ringworld')
        self.assertEqual(entries[0]['author'], 'Larry Niven')
        self.assertTrue(all(e['format'] == 'audiobook' for e in entries))
        chosen, status = ld.pick_audiobook_search_result(entries, 'Ringworld', 'Larry Niven')
        self.assertEqual(status, 'match')
        self.assertEqual(chosen['index'], 0)

    def test_tile_action_states(self):
        page = self._open('libby_search_results.html')
        tiles = page.locator('.title-list-tiles .title-tile')
        states = []
        for i in range(tiles.count()):
            labels, status = ld.collect_tile_action_labels(tiles.nth(i))
            states.append(ld.classify_libby_title_actions(labels, status))
        self.assertIn(ld.HOLD_AVAILABLE_NOW, states)
        self.assertIn(ld.HOLD_CAN_PLACE, states)
        self.assertNotIn(ld.HOLD_UNKNOWN, states)

    def test_not_owned_tile(self):
        page = self._open('libby_search_not_owned.html',
                          'https://libbyapp.com/search/bpl/search/query-Cascadia/page-1')
        entries = ld.collect_libby_search_entries(page)
        chosen, status = ld.pick_audiobook_search_result(entries, 'Cascadia: A Novel', 'Colin Meloy')
        self.assertEqual(status, 'match')
        tile = page.locator('.title-list-tiles .title-tile').nth(chosen['index'])
        labels, text = ld.collect_tile_action_labels(tile)
        self.assertEqual(ld.classify_libby_title_actions(labels, text), ld.HOLD_NOT_OWNED)


if __name__ == '__main__':
    unittest.main()
