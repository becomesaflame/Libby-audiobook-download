"""Unit tests for Goodreads sync decisions, part checks, and state.

Browser steps (search, borrow, download, return) are not run here.
"""
import os
import json
import tempfile
import unittest

import libby_download
from libby_sync import (
    book_sync_key,
    completed_download_still_present,
    decide_sync_action,
    load_sync_state,
    save_sync_state,
    sync_config_problems,
    verify_book_parts,
)


class TestBookKey(unittest.TestCase):
    def test_author_file_as_matches_display_name(self):
        self.assertEqual(
            book_sync_key('Dune', 'Frank Herbert'),
            book_sync_key('Dune', 'Herbert, Frank'),
        )

    def test_punctuation_does_not_change_the_key(self):
        self.assertEqual(
            book_sync_key('Dune: Part One', 'Frank Herbert'),
            book_sync_key('Dune Part One', 'Frank Herbert'),
        )


class TestVerifyParts(unittest.TestCase):
    def test_contiguous_parts(self):
        with tempfile.TemporaryDirectory() as folder:
            for name in ('Part_01.mp3', 'Part_02.mp3', 'cover.jpg'):
                open(os.path.join(folder, name), 'wb').close()
            ok, detail = verify_book_parts(folder)
            self.assertTrue(ok)
            self.assertIn('2 parts', detail)

    def test_gap_is_not_ok(self):
        with tempfile.TemporaryDirectory() as folder:
            for name in ('Part_01.mp3', 'Part_03.mp3'):
                open(os.path.join(folder, name), 'wb').close()
            ok, detail = verify_book_parts(folder)
            self.assertFalse(ok)
            self.assertIn('2', detail)

    def test_missing_directory(self):
        ok, _detail = verify_book_parts('/tmp/does-not-exist-libby-book')
        self.assertFalse(ok)


class TestDecide(unittest.TestCase):
    def _state(self, **kwargs):
        state = {'completed': {}, 'holds': {}, 'skipped': {}, 'errors': {}}
        state.update(kwargs)
        return state

    def test_place_hold_when_unknown(self):
        action, _key, payload = decide_sync_action('Dune', 'Frank Herbert', [], [], self._state())
        self.assertEqual(action, 'place_hold')
        self.assertIsNone(payload)

    def test_skip_verified_returned_files(self):
        with tempfile.TemporaryDirectory() as folder:
            open(os.path.join(folder, 'Part_01.mp3'), 'wb').close()
            key = book_sync_key('Dune', 'Frank Herbert')
            state = self._state(completed={
                key: {'verified': True, 'returned': True, 'path': folder},
            })
            action, got_key, _payload = decide_sync_action('Dune', 'Herbert, Frank', [], [], state)
            self.assertEqual(action, 'skip_done')
            self.assertEqual(got_key, key)

    def test_return_only_when_files_remain_and_loan_was_not_returned(self):
        with tempfile.TemporaryDirectory() as folder:
            open(os.path.join(folder, 'Part_01.mp3'), 'wb').close()
            key = book_sync_key('Dune', 'Frank Herbert')
            state = self._state(completed={
                key: {'verified': True, 'returned': False, 'path': folder},
            })
            action, _key, _payload = decide_sync_action('Dune', 'Frank Herbert', [], [], state)
            self.assertEqual(action, 'return_only')

    def test_files_gone_means_do_the_work_again(self):
        key = book_sync_key('Dune', 'Frank Herbert')
        state = self._state(completed={
            key: {'verified': True, 'returned': True, 'path': '/tmp/missing-libby-book-dir'},
        })
        action, _key, _payload = decide_sync_action('Dune', 'Frank Herbert', [], [], state)
        self.assertEqual(action, 'place_hold')
        self.assertFalse(completed_download_still_present(state['completed'][key]))

    def test_existing_loan_downloads(self):
        loans = [{'title': 'Dune', 'author': 'Frank Herbert'}]
        action, _key, payload = decide_sync_action('Dune', 'Herbert, Frank', loans, [], self._state())
        self.assertEqual(action, 'download')
        self.assertEqual(payload['title'], 'Dune')

    def test_waiting_hold(self):
        holds = [{'title': 'Dune', 'author': 'Frank Herbert', 'status': 'You are number 4', 'ready': False}]
        action, _key, _payload = decide_sync_action('Dune', 'Frank Herbert', [], holds, self._state())
        self.assertEqual(action, 'waiting')

    def test_ready_hold_borrows(self):
        holds = [{'title': 'Dune', 'author': '', 'status': 'Ready to borrow!', 'ready': False}]
        action, _key, _payload = decide_sync_action('Dune', 'Frank Herbert', [], holds, self._state())
        self.assertEqual(action, 'borrow')

    def test_not_owned_is_sticky(self):
        key = book_sync_key('Dune', 'Frank Herbert')
        state = self._state(skipped={key: {'reason': 'not_owned'}})
        action, _key, _payload = decide_sync_action('Dune', 'Frank Herbert', [], [], state)
        self.assertEqual(action, 'skip_not_owned')

    def test_two_loans_are_ambiguous(self):
        loans = [
            {'title': 'Dune', 'author': 'Frank Herbert'},
            {'title': 'Dune', 'author': 'Frank Herbert'},
        ]
        action, _key, _payload = decide_sync_action('Dune', 'Frank Herbert', loans, [], self._state())
        self.assertEqual(action, 'ambiguous_shelf')


class TestStateFile(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'state.json')
            save_sync_state({'version': 1, 'completed': {'k': {'verified': True}}, 'holds': {}}, path)
            loaded = load_sync_state(path)
            self.assertTrue(loaded['completed']['k']['verified'])
            self.assertEqual(loaded['skipped'], {})
            self.assertEqual(loaded['errors'], {})

    def test_missing_file(self):
        loaded = load_sync_state('/tmp/does-not-exist-libby-sync-state.json')
        self.assertEqual(loaded['completed'], {})


class TestSyncConfig(unittest.TestCase):
    def test_reports_missing_goodreads_id(self):
        problems = sync_config_problems({
            'LIBRARY_CARD_NUMBER': 'x',
            'LIBBY_PASSWORD': 'y',
            'LIBRARY': 'z',
            'DOWNLOAD_DIRECTORY': '/tmp',
            'LIBRARY_SEARCH_RESULT_INDEX': 0,
            'LIBRARY_CARD_USAGE_OPTION_INDEX': 0,
        })
        self.assertTrue(any('GOODREADS_USER_ID' in problem for problem in problems))

    def test_noninteractive_load_does_not_prompt(self):
        original = libby_download.CONFIG_FILE
        libby_download.CONFIG_FILE = '/tmp/does-not-exist-libby-config.json'
        try:
            config = libby_download.load_config(interactive=False)
        finally:
            libby_download.CONFIG_FILE = original
        self.assertNotIn('LIBRARY_CARD_NUMBER', config)

    def test_sync_cli_exits_when_config_is_missing(self):
        original = libby_download.CONFIG_FILE
        libby_download.CONFIG_FILE = '/tmp/does-not-exist-libby-config.json'
        try:
            code = libby_download.main(['--sync'])
        finally:
            libby_download.CONFIG_FILE = original
        self.assertEqual(code, 2)


if __name__ == '__main__':
    unittest.main()
