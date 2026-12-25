"""Partial downloads, external library rescans, and returning loans this script borrowed."""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import test_support

test_support.isolate_claims()

import libby_ledger as led
import libby_sync
from libby_sync import (
    SyncContext, book_sync_key, build_sync_context, empty_sync_state, lookup_finished,
    refresh_external_ledger,
)
from test_edition_policy import A, AUTHOR, KEY, TITLE, SyncCase
from test_redownload import write_audio


class TestPartialFolders(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.book = os.path.join(self.root, 'McMann, Lisa', 'The Unwanteds')
        write_audio(self.book, [f'Part_{n:02d}.mp3' for n in range(1, 9)])

    def test_contiguous_parts_with_the_downloading_marker_are_not_complete(self):
        led.mark_download_started(self.book)
        index = led.scan_book_folders([self.root], download_root=self.root)
        self.assertEqual([folder['complete'] for folder in index], [False])
        self.assertIsNone(led.find_folder(index, TITLE, AUTHOR))

    def test_the_marker_is_removed_only_when_the_download_is_marked_complete(self):
        led.mark_download_started(self.book)
        self.assertTrue(led.download_in_progress(self.book))
        led.mark_download_complete(self.book)
        self.assertFalse(led.download_in_progress(self.book))
        self.assertTrue(os.path.isfile(os.path.join(self.book, led.COMPLETE_NAME)))
        index = led.scan_book_folders([self.root], download_root=self.root)
        self.assertTrue(led.find_folder(index, TITLE, AUTHOR))

    def test_a_failed_attempt_keeps_a_contiguous_folder_from_counting(self):
        state = empty_sync_state()
        state['attempts'][KEY] = {'count': 1, 'detail': 'forward pass stopped'}
        state['errors'][KEY] = {'title': TITLE, 'author': AUTHOR, 'path': self.book}
        index = led.scan_book_folders(
            [self.root], download_root=self.root, incomplete_keys=led.incomplete_download_keys(state),
        )
        self.assertIsNone(led.find_folder(index, TITLE, AUTHOR))
        ctx = SyncContext(folders=index)
        self.assertIsNone(lookup_finished(state, TITLE, AUTHOR, ctx))

    def test_a_verified_completion_still_counts_even_with_an_old_attempt(self):
        state = empty_sync_state()
        state['completed'][KEY] = {'title': TITLE, 'author': AUTHOR, 'verified': True, 'finished': True}
        state['attempts'][KEY] = {'count': 1}
        self.assertNotIn(KEY, led.incomplete_download_keys(state))
        ctx = SyncContext(folders=led.scan_book_folders([self.root], download_root=self.root))
        self.assertEqual(lookup_finished(state, TITLE, AUTHOR, ctx)['source'], 'state')

    def test_a_ledger_entry_still_counts_without_a_completion_marker(self):
        ctx = SyncContext(
            ledger={KEY: {'title': TITLE, 'author': AUTHOR, 'keys': [led.match_keys(TITLE, AUTHOR)[0]],
                          'source': led.SOURCE_AUTOMATIC}},
            folders=led.scan_book_folders([self.root], download_root=self.root),
        )
        self.assertEqual(lookup_finished(empty_sync_state(), TITLE, AUTHOR, ctx)['source'], 'ledger')

    def test_an_external_library_folder_is_not_judged_by_our_marker_rules(self):
        external = tempfile.TemporaryDirectory()
        self.addCleanup(external.cleanup)
        book = os.path.join(external.name, 'McMann, Lisa', 'The Unwanteds')
        write_audio(book, ['Part_01.mp3', 'Part_02.mp3'])
        led.mark_download_started(book)
        state = empty_sync_state()
        state['attempts'][KEY] = {'count': 1}
        index = led.scan_book_folders(
            [external.name], download_root=self.root, incomplete_keys=led.incomplete_download_keys(state),
        )
        self.assertTrue(led.find_folder(index, TITLE, AUTHOR))

    def test_an_older_complete_folder_without_markers_still_counts(self):
        index = led.scan_book_folders([self.root], download_root=self.root)
        self.assertTrue(led.find_folder(index, TITLE, AUTHOR))


class TestExternalRescan(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = os.path.join(self._tmp.name, 'downloads')
        self.external = os.path.join(self._tmp.name, 'library')
        os.makedirs(self.root)
        os.makedirs(self.external)
        self.ledger_path = os.path.join(self.root, led.LEDGER_NAME)
        self.state_path = os.path.join(self._tmp.name, 'state.json')

    def _context(self, config):
        state = empty_sync_state()
        return build_sync_context(
            None, state, self.state_path, config=config, ledger_path=self.ledger_path, fetch_history=False,
        ), state

    def test_each_pass_rescans_a_book_added_to_an_existing_root(self):
        config = {'_DOWNLOAD_DIR': self.root, 'LIBBY_EXISTING_BOOK_ROOTS': [self.external]}
        context, state = self._context(config)
        self.assertIsNone(lookup_finished(state, TITLE, AUTHOR, context))
        write_audio(os.path.join(self.external, 'McMann, Lisa', 'The Unwanteds'), ['Part_01.mp3', 'Part_02.mp3'])
        context, state = self._context(config)
        found = lookup_finished(state, TITLE, AUTHOR, context)
        self.assertIn(found['source'], ('ledger', 'state'))
        self.assertIn(KEY, led.load_ledger(self.ledger_path))
        self.assertIn(KEY, state['completed'])

    def test_an_existing_books_file_is_reread_each_pass(self):
        listing = os.path.join(self._tmp.name, 'books.txt')
        with open(listing, 'w') as handle:
            handle.write('# none yet\n')
        config = {'_DOWNLOAD_DIR': self.root, 'LIBBY_EXISTING_BOOKS_FILE': listing}
        context, state = self._context(config)
        self.assertIsNone(lookup_finished(state, 'Dune', 'Frank Herbert', context))
        with open(listing, 'w') as handle:
            handle.write('Dune | Frank Herbert\n')
        context, state = self._context(config)
        found = lookup_finished(state, 'Dune', 'Frank Herbert', context)
        self.assertIn(found['source'], ('ledger', 'state'))
        self.assertEqual(found['record']['title'], 'Dune')
        self.assertIn(book_sync_key('Dune', 'Frank Herbert'), led.load_ledger(self.ledger_path))

    def test_an_external_scan_command_refreshes_the_ledger(self):
        config = {'_DOWNLOAD_DIR': self.root, 'LIBBY_EXTERNAL_SCAN_COMMAND': 'list-books'}
        state = empty_sync_state()
        context = SyncContext(ledger_path=self.ledger_path, ledger={}, folders=[])
        calls = []

        def runner(command):
            calls.append(command)
            return 0, json.dumps([{'title': 'Dune', 'author': 'Frank Herbert', 'path': '/library/Dune'}])

        with patch.dict(os.environ, {}, clear=False):
            keys = refresh_external_ledger(context, state, config, download_root=self.root, runner=runner)
        self.assertEqual(calls, ['list-books'])
        self.assertTrue(keys)
        self.assertEqual(
            lookup_finished(state, 'Dune', 'Frank Herbert', context)['record']['title'], 'Dune',
        )

    def test_a_failed_scan_command_does_not_stop_the_pass(self):
        books = led.load_external_books(
            {'LIBBY_EXTERNAL_SCAN_COMMAND': 'list-books'}, environ={},
            runner=lambda command: (2, 'Dune | Frank Herbert\n'),
        )
        self.assertEqual(books, [])

    def test_parse_accepts_paths_lines_and_json(self):
        self.assertEqual(
            led.parse_external_book_list('Dune | Frank Herbert\n'),
            [{'title': 'Dune', 'author': 'Frank Herbert', 'path': ''}],
        )
        parsed = led.parse_external_book_list('{"books": [{"title": "Dune", "author": "Frank Herbert"}]}')
        self.assertEqual(parsed[0]['title'], 'Dune')


class TestScriptBorrowedLoans(SyncCase):
    def setUp(self):
        super().setUp()
        self.root = os.path.join(self._tmp.name, 'root')
        os.makedirs(self.root)
        self.ledger_path = os.path.join(self.root, led.LEDGER_NAME)
        self.ctx = SyncContext(ledger_path=self.ledger_path, ledger={}, folders=[], history=None)
        libby_sync.set_context(self.ctx)
        self.addCleanup(libby_sync.set_context, None)

    def test_skip_done_returns_a_loan_this_script_borrowed(self):
        self.ctx.ledger = {KEY: {'title': TITLE, 'author': AUTHOR, 'keys': [led.match_keys(TITLE, AUTHOR)[0]]}}
        self.state['borrowed'][KEY] = {'title': TITLE, 'author': AUTHOR}
        loan = {'title': TITLE, 'author': AUTHOR, 'index': 0, 'title_id': A}
        calls = self.run_book(loans=[loan])
        calls['returned'].assert_called_once()
        calls['download'].assert_not_called()
        calls['place'].assert_not_called()
        self.assertNotIn(KEY, self.disk().get('borrowed') or {})
        self.assertEqual(self.summary['returned'], 1)
        self.assertTrue(any('this script borrowed it' in line for line in calls['out'].lines))

    def test_skip_done_leaves_a_loan_the_user_borrowed(self):
        self.ctx.ledger = {KEY: {'title': TITLE, 'author': AUTHOR, 'keys': [led.match_keys(TITLE, AUTHOR)[0]]}}
        loan = {'title': TITLE, 'author': AUTHOR, 'index': 0, 'title_id': A}
        calls = self.run_book(loans=[loan])
        calls['returned'].assert_not_called()
        self.assertTrue(any('leaving the loan alone' in line for line in calls['out'].lines))

    def test_borrowing_records_the_loan_and_a_successful_return_clears_it(self):
        ready = {'title': TITLE, 'author': AUTHOR, 'index': 0, 'status': 'Ready to borrow!', 'ready': True,
                 'title_id': A}
        calls = self.run_book(holds=[ready])
        calls['borrow'].assert_called_once()
        calls['returned'].assert_called()
        self.assertNotIn(KEY, self.disk().get('borrowed') or {})
        self.assertTrue(self.disk()['completed'][KEY]['verified'])

    def test_a_failed_download_keeps_the_borrowed_marker(self):
        ready = {'title': TITLE, 'author': AUTHOR, 'index': 0, 'status': 'Ready to borrow!', 'ready': True,
                 'title_id': A}
        self.run_book(holds=[ready], download_ok=False)
        self.assertIn(KEY, self.disk()['borrowed'])
        self.assertNotIn(KEY, self.disk().get('completed') or {})
