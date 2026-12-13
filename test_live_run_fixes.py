"""Fixes from the first live --sync run. No browser."""
import os
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

import libby_download
import test_support

test_support.isolate_claims()

import libby_sync
from libby_download import (
    build_libby_search_url,
    classify_search_readiness,
    debug_screenshot_path,
    format_card_entry_log,
    format_pin_entry_log,
    library_key_from_locations,
    mask_card_number,
    share_entrypoint_module,
    shelf_is_ready_from_signals,
    wait_for_shelf_ready,
)


class TestEmptyShelf(unittest.TestCase):
    def test_tiles_are_ready(self):
        self.assertTrue(shelf_is_ready_from_signals(tile_count=2))

    def test_list_container_with_zero_tiles_is_ready(self):
        self.assertTrue(shelf_is_ready_from_signals(tile_count=0, has_tile_list=True))

    def test_loans_zero_is_ready(self):
        self.assertTrue(shelf_is_ready_from_signals(visible_text='Loans 0\nHolds 0'))

    def test_empty_phrase_is_ready(self):
        self.assertTrue(shelf_is_ready_from_signals(visible_text='Your shelf is empty'))

    def test_unrelated_page_is_not_the_shelf(self):
        self.assertFalse(shelf_is_ready_from_signals(visible_text='Search the catalog'))

    def test_wait_accepts_loans_zero_without_tiles(self):
        page = _Page(text='Loans 0', has_list=False, tiles=0)
        self.assertTrue(wait_for_shelf_ready(page, timeout_ms=200))

    def test_wait_times_out_when_nothing_looks_like_the_shelf(self):
        page = _Page(text='Sign in', has_list=False, tiles=0)
        self.assertFalse(wait_for_shelf_ready(page, timeout_ms=0))


class _Loc:
    def __init__(self, page, selector):
        self.page = page
        self.selector = selector

    def count(self):
        if self.selector == '.title-list-tiles':
            return 1 if self.page.has_list else 0
        if 'title-tile' in self.selector:
            return self.page.tiles
        return 0

    @property
    def first(self):
        return self

    def is_visible(self):
        return self.count() > 0

    def inner_text(self, timeout=None):
        return self.page.text


class _Page:
    def __init__(self, text, has_list, tiles):
        self.text = text
        self.has_list = has_list
        self.tiles = tiles

    def locator(self, selector):
        return _Loc(self, selector)


class TestCredentialLogs(unittest.TestCase):
    def test_card_log_keeps_only_the_last_four(self):
        card = '1234567890123456'
        line = format_card_entry_log(card)
        self.assertIn('3456', line)
        self.assertNotIn(card, line)
        self.assertNotIn('123456789012', line)
        self.assertEqual(mask_card_number(card), '****3456')

    def test_short_card_is_fully_masked(self):
        self.assertEqual(mask_card_number('12'), '****')
        self.assertNotIn('12', format_card_entry_log('12'))

    def test_pin_log_has_no_secret_and_no_length(self):
        line = format_pin_entry_log()
        self.assertEqual(line, 'PIN: set')
        self.assertNotIn('*', line)
        self.assertFalse(any(ch.isdigit() for ch in line))


class TestSyncConfigIdentity(unittest.TestCase):
    def test_other_entry_points_do_not_replace_the_module(self):
        before = sys.modules['libby_download']
        share_entrypoint_module()
        self.assertIs(sys.modules['libby_download'], before)

    def test_script_entry_point_is_the_libby_module(self):
        entry = types.ModuleType('scriptmain')
        entry.__file__ = os.path.abspath('libby_download.py')
        entry.config = {'GOODREADS_USER_ID': '7'}
        previous = sys.modules['libby_download']
        try:
            got = share_entrypoint_module(entry)
            self.assertIs(got, entry)
            self.assertIs(sys.modules['libby_download'], entry)
            self.assertEqual(got.config['GOODREADS_USER_ID'], '7')
        finally:
            sys.modules['libby_download'] = previous

    def test_sync_uses_the_passed_config_when_the_import_is_empty(self):
        original_config = libby_download.config
        original_ld = libby_sync.ld
        libby_download.config = {}
        libby_sync.ld = libby_download
        seen = {}

        def fake_fetch(config, **kwargs):
            seen['user'] = config.get('GOODREADS_USER_ID')
            seen['directory'] = config.get('DOWNLOAD_DIRECTORY')
            return {'books': [], 'complete': True, 'method': 'widget', 'shelf_count': 0}

        loaded = {
            'GOODREADS_USER_ID': '42',
            'GOODREADS_SHELF': 'to-read',
            'GOODREADS_METHOD': 'widget',
            'DOWNLOAD_DIRECTORY': '/mnt/nephila/audiobooks',
            'LIBBY_LIBRARY_KEY': 'bpl',
        }
        try:
            with patch('goodreads_shelf.fetch_want_to_read', fake_fetch):
                with tempfile.TemporaryDirectory() as folder:
                    code = libby_sync.sync_goodreads_to_libby(
                        object(), config=loaded, state_path=os.path.join(folder, 'state.json'))
            self.assertEqual(code, 0)
            self.assertEqual(seen['user'], '42')
            self.assertEqual(seen['directory'], '/mnt/nephila/audiobooks')
            self.assertEqual(libby_sync.ld.config['GOODREADS_USER_ID'], '42')
        finally:
            libby_download.config = original_config
            libby_sync.ld = original_ld


class TestSearchReadiness(unittest.TestCase):
    def test_spinner_is_not_a_miss_even_if_tiles_exist(self):
        self.assertEqual(
            classify_search_readiness(
                spinner_visible=True, has_results_container=False, result_tile_count=14,
            ),
            'loading',
        )

    def test_results_require_the_search_container(self):
        self.assertEqual(
            classify_search_readiness(
                spinner_visible=False, has_results_container=True, result_tile_count=3,
            ),
            'results',
        )
        self.assertEqual(
            classify_search_readiness(
                spinner_visible=False, has_results_container=False, result_tile_count=14,
            ),
            'not_ready',
        )

    def test_explicit_no_results(self):
        self.assertEqual(
            classify_search_readiness(visible_text='No results for that search'),
            'no_results',
        )

    def test_empty_container_without_copy_is_not_a_miss(self):
        self.assertEqual(
            classify_search_readiness(has_results_container=True, result_tile_count=0),
            'not_ready',
        )


class TestSearchUrl(unittest.TestCase):
    def test_library_query_and_audiobook_filter(self):
        url = build_libby_search_url('The Hobbit', 'ottawa')
        self.assertEqual(
            url,
            'https://libbyapp.com/search/ottawa/search/query-The%20Hobbit/format-audiobook/page-1',
        )

    def test_refuses_a_url_without_a_library_key(self):
        from libby_download import LibraryKeyError
        with self.assertRaises(LibraryKeyError):
            build_libby_search_url('Dune', '')

    def test_library_key_from_search_url(self):
        key = library_key_from_locations(
            'https://libbyapp.com/search/kcls/search/query-Dune/page-1',
        )
        self.assertEqual(key, 'kcls')

    def test_library_key_from_shelf_link(self):
        key = library_key_from_locations('', ['https://libbyapp.com/brooklyn/shelf'])
        self.assertEqual(key, 'brooklyn')

    def test_library_key_from_library_path(self):
        key = library_key_from_locations('https://libbyapp.com/library/bpl')
        self.assertEqual(key, 'bpl')


class TestLibraryKeyLookup(unittest.TestCase):
    def test_config_key_wins(self):
        import libby_sync
        key = libby_sync.ensure_library_key(
            {'LIBBY_LIBRARY_KEY': 'bpl', 'LIBRARY': 'Somewhere Else'},
            page=None,
            state_path=None,
            get=lambda url: (_ for _ in ()).throw(AssertionError(url)),
        )
        self.assertEqual(key, 'bpl')

    def test_page_library_path(self):
        from libby_download import library_key_from_storage_dump
        dump = {'session': 'https://libbyapp.com/library/bpl/shelf'}
        self.assertEqual(library_key_from_storage_dump(dump), 'bpl')
        self.assertEqual(
            library_key_from_storage_dump({'preferredKey': 'bpl'}),
            'bpl',
        )

    def test_overdrive_alias_returns_preferred_key(self):
        from libby_download import lookup_library_key

        def get(url):
            if url.endswith('/libraries/epl'):
                return 200, {
                    'preferredKey': 'exlib',
                    'id': 'exlib',
                    'name': 'Example Public Library',
                }
            if '/libraries?' in url:
                return 200, {'items': []}
            return 404, None

        self.assertEqual(lookup_library_key('Example Public Library', get=get), 'exlib')

    def test_missing_key_fails_once(self):
        import libby_sync
        from libby_download import LibraryKeyError
        with self.assertRaises(LibraryKeyError) as caught:
            libby_sync.ensure_library_key(
                {'LIBRARY': 'Not A Real Library ZZ'},
                page=None,
                state_path=None,
                get=lambda url: (404, None),
            )
        self.assertIn('LIBBY_LIBRARY_KEY', str(caught.exception))

    def test_cached_state_key_is_reused(self):
        import libby_sync
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'state.json')
            libby_sync.save_sync_state({'version': 1, 'libby_library_key': 'bpl'}, path)
            key = libby_sync.ensure_library_key(
                {'LIBRARY': 'Example Public Library'},
                page=None,
                state_path=path,
                get=lambda url: (_ for _ in ()).throw(AssertionError('should use cache')),
            )
        self.assertEqual(key, 'bpl')

    def test_api_hit_is_cached(self):
        import libby_sync
        from libby_download import lookup_library_key
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'state.json')

            def get(url):
                if url.endswith('/libraries/epl') or url.endswith('/libraries/exlib'):
                    return 200, {'preferredKey': 'exlib', 'name': 'Example Public Library'}
                return 200, {'items': []}

            key = libby_sync.ensure_library_key(
                {'LIBRARY': 'Example Public Library'},
                page=None,
                state_path=path,
                get=get,
            )
            saved = libby_sync.load_sync_state(path)
        self.assertEqual(key, 'exlib')
        self.assertEqual(saved['libby_library_key'], 'exlib')
        self.assertEqual(lookup_library_key('exlib', get=get), 'exlib')


class TestThunderVerdict(unittest.TestCase):
    def test_owned_and_available(self):
        from libby_download import classify_thunder_media
        items = [{
            'title': 'The Hobbit',
            'firstCreatorName': 'J.R.R. Tolkien',
            'type': {'id': 'audiobook'},
            'isOwned': True,
            'isAvailable': True,
            'availableCopies': 1,
        }]
        self.assertEqual(classify_thunder_media(items, 'The Hobbit', 'J.R.R. Tolkien'), 'available')

    def test_owned_but_checked_out_is_a_hold(self):
        from libby_download import classify_thunder_media
        items = [{
            'title': 'The Hobbit',
            'firstCreatorName': 'J.R.R. Tolkien',
            'type': {'id': 'audiobook'},
            'isOwned': True,
            'isAvailable': False,
            'availableCopies': 0,
            'isHoldable': True,
        }]
        self.assertEqual(classify_thunder_media(items, 'The Hobbit', 'Tolkien'), 'hold')

    def test_not_owned(self):
        from libby_download import classify_thunder_media
        items = [{
            'title': 'Dune',
            'firstCreatorName': 'Frank Herbert',
            'type': {'id': 'audiobook'},
            'isOwned': False,
            'isAvailable': False,
        }]
        self.assertEqual(classify_thunder_media(items, 'Dune', 'Frank Herbert'), 'not_owned')

    def test_unrelated_hits_are_unknown(self):
        from libby_download import classify_thunder_media
        items = [{
            'title': 'Something Else',
            'firstCreatorName': 'Other Person',
            'type': {'id': 'audiobook'},
            'isOwned': True,
            'isAvailable': True,
        }]
        self.assertEqual(classify_thunder_media(items, 'Dune', 'Frank Herbert'), 'unknown')


class TestDebugScreenshots(unittest.TestCase):
    def test_numbered_shots_are_not_in_the_audiobooks_root(self):
        path = debug_screenshot_path('01_initial_load.png')
        self.assertEqual(path, os.path.join('debug', '01_initial_load.png'))
        self.assertNotIn('audiobooks', path.replace('\\', '/'))
        self.assertFalse(path.startswith('/mnt'))


if __name__ == '__main__':
    unittest.main()
