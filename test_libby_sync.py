"""Unit tests for Goodreads sync decisions, part checks, and state.

Browser steps are stubbed. Search, borrow, and return selectors are not driven.
"""
import os
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import libby_download
import test_support

test_support.isolate_claims()

from libby_sync import (
    _sync_one_book,
    book_sync_key,
    completed_download_still_present,
    decide_sync_action,
    load_sync_state,
    not_owned_recheck_due,
    resolve_recheck_days,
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
            loan = {'title': 'Dune', 'author': 'Frank Herbert'}
            action, _key, _payload = decide_sync_action('Dune', 'Frank Herbert', [loan], [], state)
            self.assertEqual(action, 'return_only')
            # nothing on the shelf to return: nothing to do
            action, _key, _payload = decide_sync_action('Dune', 'Frank Herbert', [], [], state)
            self.assertEqual(action, 'skip_done')

    def test_files_gone_does_not_mean_do_the_work_again(self):
        # Moving a finished book out of the output folder must never start another download.
        key = book_sync_key('Dune', 'Frank Herbert')
        state = self._state(completed={
            key: {'verified': True, 'returned': True, 'path': '/tmp/missing-libby-book-dir'},
        })
        action, _key, _payload = decide_sync_action('Dune', 'Frank Herbert', [], [], state)
        self.assertEqual(action, 'skip_done')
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

    def test_not_owned_without_timestamp_is_rechecked(self):
        key = book_sync_key('Dune', 'Frank Herbert')
        state = self._state(skipped={key: {'reason': 'not_owned'}})
        action, _key, _payload = decide_sync_action('Dune', 'Frank Herbert', [], [], state)
        self.assertEqual(action, 'place_hold')

    def test_two_loans_download_one_edition(self):
        loans = [
            {'title': 'Dune', 'author': 'Frank Herbert'},
            {'title': 'Dune', 'author': 'Frank Herbert'},
        ]
        action, _key, _payload = decide_sync_action('Dune', 'Frank Herbert', loans, [], self._state())
        self.assertEqual(action, 'download_multi')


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


class TestRecheckInterval(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        self.key = book_sync_key('Dune', 'Frank Herbert')

    def _skipped(self, days_ago):
        stamp = (self.now - timedelta(days=days_ago)).strftime('%Y-%m-%dT%H:%M:%SZ')
        return {'reason': 'not_owned', 'last_checked': stamp}

    def test_not_rechecked_within_30_days(self):
        state = {'completed': {}, 'holds': {}, 'skipped': {self.key: self._skipped(29)}, 'errors': {}}
        action, _key, _payload = decide_sync_action(
            'Dune', 'Frank Herbert', [], [], state, recheck_days=30, now=self.now,
        )
        self.assertEqual(action, 'skip_not_owned')
        self.assertFalse(not_owned_recheck_due(self._skipped(29), now=self.now, recheck_days=30))

    def test_rechecked_after_30_days(self):
        state = {'completed': {}, 'holds': {}, 'skipped': {self.key: self._skipped(30)}, 'errors': {}}
        action, _key, _payload = decide_sync_action(
            'Dune', 'Frank Herbert', [], [], state, recheck_days=30, now=self.now,
        )
        self.assertEqual(action, 'place_hold')
        self.assertTrue(not_owned_recheck_due(self._skipped(30), now=self.now, recheck_days=30))

    def test_shelf_loan_is_not_blocked_by_a_recent_not_owned_note(self):
        state = {'completed': {}, 'holds': {}, 'skipped': {self.key: self._skipped(1)}, 'errors': {}}
        loans = [{'title': 'Dune', 'author': 'Frank Herbert'}]
        action, _key, _payload = decide_sync_action(
            'Dune', 'Frank Herbert', loans, [], state, now=self.now,
        )
        self.assertEqual(action, 'download')

    def test_waiting_hold_is_not_placed_again(self):
        state = {'completed': {}, 'holds': {}, 'skipped': {self.key: self._skipped(40)}, 'errors': {}}
        holds = [{'title': 'Dune', 'author': 'Frank Herbert', 'status': 'You are number 4', 'ready': False}]
        action, _key, _payload = decide_sync_action(
            'Dune', 'Frank Herbert', [], holds, state, now=self.now,
        )
        self.assertEqual(action, 'waiting')

    def test_cli_beats_env(self):
        self.assertEqual(resolve_recheck_days(7, environ={'LIBBY_RECHECK_DAYS': '14'}), 7)

    def test_env_default(self):
        self.assertEqual(resolve_recheck_days(None, environ={}), 30)
        self.assertEqual(resolve_recheck_days(None, environ={'LIBBY_RECHECK_DAYS': '14'}), 14)

    def test_negative_rejected(self):
        with self.assertRaises(ValueError):
            resolve_recheck_days(-1, environ={})


def _summary():
    return {
        'skip_done': 0, 'waiting': 0, 'placed': 0, 'downloaded': 0,
        'returned': 0, 'not_owned': 0, 'failed': 0,
    }


class TestSyncLoopHoldAndBorrow(unittest.TestCase):
    """The sync loop borrows, holds, or remembers not-owned. No browser."""

    def setUp(self):
        self.now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        self.key = book_sync_key('Dune', 'Frank Herbert')
        self._tmpdir = tempfile.TemporaryDirectory()
        self.state_path = os.path.join(self._tmpdir.name, 'state.json')

    def tearDown(self):
        self._tmpdir.cleanup()

    def _state(self, **kwargs):
        state = {'version': 1, 'completed': {}, 'holds': {}, 'skipped': {}, 'errors': {}}
        state.update(kwargs)
        return state

    def _run(self, state, place_result=None, loans=None, holds=None, download_ok=True):
        loans = loans if loans is not None else []
        holds = holds if holds is not None else []
        summary = _summary()
        download = {
            'ok': download_ok,
            'path': '/books/Herbert, Frank/Dune',
            'detail': '12 parts' if download_ok else 'missing parts',
            'parts': 12 if download_ok else 0,
            'title': 'Dune',
            'author': 'Frank Herbert',
        }
        with patch('libby_sync.navigate_to_shelf', return_value=True), \
                patch('libby_sync._loan_entries', return_value=loans), \
                patch('libby_sync._collect_hold_entries', return_value=holds), \
                patch('libby_sync.place_audiobook_hold', return_value=place_result) as place, \
                patch('libby_sync.download_loan_for_sync', return_value=download) as download_fn, \
                patch('libby_sync.return_audiobook_loan', return_value=True) as return_fn, \
                patch('libby_sync.borrow_audiobook_hold', return_value=True) as borrow_fn:
            _sync_one_book(
                page=object(),
                title='Dune',
                author='Frank Herbert',
                state=state,
                state_path=self.state_path,
                summary=summary,
                recheck_days=30,
                now=self.now,
            )
        return summary, place, download_fn, return_fn, borrow_fn

    def test_not_carried_is_not_searched_again_within_30_days(self):
        stamp = (self.now - timedelta(days=10)).strftime('%Y-%m-%dT%H:%M:%SZ')
        state = self._state(skipped={
            self.key: {'reason': 'not_owned', 'last_checked': stamp, 'title': 'Dune'},
        })
        summary, place, _download, _return_fn, _borrow = self._run(state)
        self.assertEqual(summary['not_owned'], 1)
        place.assert_not_called()
        self.assertEqual(state['skipped'][self.key]['last_checked'], stamp)

    def test_recheck_places_a_hold_when_the_library_now_carries_it(self):
        stamp = (self.now - timedelta(days=31)).strftime('%Y-%m-%dT%H:%M:%SZ')
        state = self._state(skipped={
            self.key: {'reason': 'not_owned', 'last_checked': stamp},
        })
        summary, place, download_fn, _return_fn, _borrow = self._run(state, place_result={
            'status': 'placed', 'title': 'Dune', 'author': 'Frank Herbert', 'detail': '',
        })
        place.assert_called_once()
        download_fn.assert_not_called()
        self.assertEqual(summary['placed'], 1)
        self.assertNotIn(self.key, state['skipped'])
        self.assertEqual(state['holds'][self.key]['status'], 'placed')

    def test_recheck_borrows_immediately_when_available(self):
        stamp = (self.now - timedelta(days=31)).strftime('%Y-%m-%dT%H:%M:%SZ')
        state = self._state(skipped={
            self.key: {'reason': 'not_owned', 'last_checked': stamp},
        })
        summary, place, download_fn, return_fn, _borrow = self._run(state, place_result={
            'status': 'borrowed', 'title': 'Dune', 'author': 'Frank Herbert', 'detail': '',
        })
        place.assert_called_once()
        download_fn.assert_called_once()
        return_fn.assert_called_once()
        self.assertEqual(summary['downloaded'], 1)
        self.assertEqual(summary['returned'], 1)
        self.assertNotIn(self.key, state['skipped'])
        self.assertTrue(state['completed'][self.key]['verified'])
        self.assertTrue(state['completed'][self.key]['returned'])

    def test_fresh_not_owned_records_last_checked(self):
        state = self._state()
        summary, _place, _download, _return_fn, _borrow = self._run(state, place_result={
            'status': 'not_owned', 'title': 'Dune', 'author': 'Frank Herbert', 'detail': 'Notify Me',
        })
        self.assertEqual(summary['not_owned'], 1)
        self.assertEqual(state['skipped'][self.key]['reason'], 'not_owned')
        self.assertEqual(state['skipped'][self.key]['last_checked'], '2026-12-10T12:00:00Z')
        loaded = load_sync_state(self.state_path)
        self.assertEqual(loaded['skipped'][self.key]['last_checked'], '2026-12-10T12:00:00Z')

    def test_already_borrowed_does_not_place_a_hold(self):
        state = self._state()
        summary, place, download_fn, _return_fn, borrow_fn = self._run(
            state, loans=[{'title': 'Dune', 'author': 'Frank Herbert'}],
        )
        place.assert_not_called()
        borrow_fn.assert_not_called()
        download_fn.assert_called_once()
        self.assertEqual(summary['downloaded'], 1)

    def test_search_failure_does_not_start_the_recheck_clock(self):
        stamp = (self.now - timedelta(days=31)).strftime('%Y-%m-%dT%H:%M:%SZ')
        state = self._state(skipped={
            self.key: {'reason': 'not_owned', 'last_checked': stamp},
        })
        summary, place, _download, _return_fn, _borrow = self._run(state, place_result={
            'status': 'failed', 'title': 'Dune', 'author': 'Frank Herbert',
            'detail': 'search results did not finish loading',
        })
        place.assert_called_once()
        self.assertEqual(summary['failed'], 1)
        self.assertEqual(summary['not_owned'], 0)
        self.assertEqual(state['skipped'][self.key]['last_checked'], stamp)
        self.assertNotIn('last_checked', state['errors'][self.key])

    def test_settled_not_found_does_not_start_the_recheck_clock(self):
        state = self._state()
        summary, _place, _download, _return_fn, _borrow = self._run(state, place_result={
            'status': 'not_found', 'title': 'Dune', 'author': 'Frank Herbert', 'detail': '',
        })
        self.assertEqual(summary['failed'], 1)
        self.assertNotIn(self.key, state['skipped'])

    def test_waiting_hold_does_not_place_another(self):
        state = self._state()
        summary, place, download_fn, _return_fn, borrow_fn = self._run(
            state,
            holds=[{
                'title': 'Dune', 'author': 'Frank Herbert',
                'status': 'You are number 4', 'ready': False, 'index': 0,
            }],
        )
        place.assert_not_called()
        borrow_fn.assert_not_called()
        download_fn.assert_not_called()
        self.assertEqual(summary['waiting'], 1)
        self.assertEqual(state['holds'][self.key]['status'], 'You are number 4')


if __name__ == '__main__':
    unittest.main()
