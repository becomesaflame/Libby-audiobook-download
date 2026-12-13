"""Never fetch a finished book twice: ledger, moved files, existing folders, Libby history, forget-book."""
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import libby_download as ld
import test_support

test_support.isolate_claims()

import libby_ledger as led
import libby_sync
from libby_sync import (
    SyncContext, book_sync_key, decide_sync_action, empty_sync_state, fetch_libby_history,
    forget_book_everywhere, load_sync_state, lookup_finished, merge_ledger_and_state, save_sync_state,
)
from test_edition_policy import A, AUTHOR, KEY, TITLE, Printed, SyncCase, read_json

TIMELINE = '\n'.join([
    'ACTIONS', 'Timeline', 'Activity by year', '3', '2026', 'December 2026',
    "Audiobook: 'Parable of the Sower'. Cover image.", '12 HOURS', 'Parable of the\xa0Sower',
    'Title details at library', 'Octavia E. Butler', 'Borrowed for 14 days.', '11 DEC 2026', '11', 'DEC',
    "Audiobook: 'Designing Your Life'. Cover image.", '6 HOURS', 'Designing Your\xa0Life',
    'Title details at library', 'Bill Burnett, Dave Evans', 'Borrowed.', '16 AUG 2019', '16', "AUG '19",
    "Book: 'Dune'. Cover image.", 'Dune', 'Title details at library', 'Frank Herbert', 'Borrowed.',
    '3 MAR 2021', '3', "MAR '21",
    "Audiobook: 'The Raven Stratagem'. Cover image.", '14 HOURS', 'The Raven\xa0Stratagem',
    'Title details at library', 'Yoon Ha Lee', '#2 in series', 'Borrowed.', '27 NOV 2020', '27', "NOV '20",
    'Search', 'Library', 'Menu',
])


def write_audio(folder, names):
    os.makedirs(folder, exist_ok=True)
    for name in names:
        with open(os.path.join(folder, name), 'wb') as handle:
            handle.write(b'x')


class TestKeys(unittest.TestCase):
    def test_book_key_matches_the_state_files_key(self):
        for title, author in [('The Unwanteds', 'Lisa McMann'), ('Wild: From Lost', 'Cheryl Strayed'),
                              ("Why We're Polarized", 'Ezra Klein'), ('Hemlock & Silver', 'T. Kingfisher'),
                              ('CryoBurn', 'Bujold, Lois McMaster'), ('Dune', '')]:
            self.assertEqual(led.book_key(title, author), book_sync_key(title, author))

    def test_a_subtitle_or_article_does_not_hide_a_match(self):
        known = {led.match_keys('Wild', 'Strayed, Cheryl')[0]}
        self.assertTrue(led.keys_hit(led.match_keys('Wild: From Lost to Found', 'Cheryl Strayed'), known))
        known = {led.match_keys('Salt King', 'Pulley, Natasha')[0]}
        self.assertTrue(led.keys_hit(led.match_keys('The Salt King', 'Natasha Pulley'), known))

    def test_two_books_of_one_series_do_not_match_each_other(self):
        known = {led.match_keys('Mistborn: The Well of Ascension', 'Brandon Sanderson')[0]}
        self.assertFalse(led.keys_hit(led.match_keys('Mistborn: The Final Empire', 'Brandon Sanderson'), known))
        self.assertFalse(led.keys_hit(led.match_keys('Elantris 2', 'Brandon Sanderson'),
                                      {led.match_keys('Elantris', 'Sanderson, Brandon')[0]}))

    def test_another_author_does_not_match(self):
        known = {led.match_keys('Dune', 'Frank Herbert')[0]}
        self.assertFalse(led.keys_hit(led.match_keys('Dune', 'Someone Else'), known))


class TestLedgerFile(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, 'root', '.libby-downloaded.json')

    def test_record_load_and_forget(self):
        key = led.record_book(self.path, TITLE, AUTHOR, led.SOURCE_AUTOMATIC, media_ids=[A],
                              book_path='/books/x', parts=7, folder_titles=['Unwanteds'])
        self.assertEqual(key, KEY)
        books = led.load_ledger(self.path)
        self.assertEqual(books[KEY]['media_ids'], [A])
        self.assertEqual(books[KEY]['parts'], 7)
        self.assertEqual(sorted(books[KEY]['keys']), ['unwanteds|mcmann'])   # 'the unwanteds' and 'unwanteds' coincide
        self.assertTrue(led.find_entry(books, 'Unwanteds', 'Lisa McMann'))
        self.assertTrue(led.find_entry(books, 'Something else', '', media_ids=[A]))
        self.assertTrue(led.forget_book(self.path, TITLE, AUTHOR))
        self.assertEqual(led.load_ledger(self.path), {})
        self.assertFalse(led.forget_book(self.path, TITLE, AUTHOR))

    def test_an_own_download_keeps_its_source_and_ids_merge(self):
        led.record_book(self.path, TITLE, AUTHOR, led.SOURCE_AUTOMATIC, media_ids=[A])
        led.record_book(self.path, TITLE, AUTHOR, led.SOURCE_CLI, media_ids=['2038255'])
        entry = led.load_ledger(self.path)[KEY]
        self.assertEqual(entry['source'], led.SOURCE_AUTOMATIC)
        self.assertEqual(entry['media_ids'], sorted([A, '2038255']))

    def test_bulk_record_writes_once(self):
        keys = led.record_books(self.path, [dict(title=TITLE, author=AUTHOR, source='x'),
                                            dict(title='Dune', author='Frank Herbert', source='x')])
        self.assertEqual(keys, [KEY, 'dune|herbert'])
        self.assertEqual(set(led.load_ledger(self.path)), {KEY, 'dune|herbert'})

    def test_unreadable_ledger_is_set_aside_not_overwritten_blindly(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, 'w') as handle:
            handle.write('{not json')
        with Printed():
            self.assertEqual(led.load_ledger(self.path), {})
            led.record_book(self.path, TITLE, AUTHOR, 'x')
        names = os.listdir(os.path.dirname(self.path))
        self.assertTrue(any('.corrupt-' in n for n in names))
        self.assertIn(KEY, led.load_ledger(self.path))

    def test_path_precedence(self):
        root = '/data/audiobooks'
        self.assertEqual(led.resolve_ledger_path(root, {}, environ={}), '/data/audiobooks/.libby-downloaded.json')
        self.assertEqual(led.resolve_ledger_path(root, {'LIBBY_LEDGER_FILE': '/c/l.json'}, environ={}), '/c/l.json')
        self.assertEqual(led.resolve_ledger_path(root, {'LIBBY_LEDGER_FILE': '/c/l.json'},
                                                 environ={'LIBBY_LEDGER_FILE': '/e/l.json'}), '/e/l.json')
        self.assertEqual(led.resolve_ledger_path(root, {}, cli_path='/f/l.json',
                                                 environ={'LIBBY_LEDGER_FILE': '/e/l.json'}), '/f/l.json')
        led.set_cli_override('/o/l.json')
        self.addCleanup(led.set_cli_override, '')
        self.assertEqual(led.resolve_ledger_path(root, {}, environ={}), '/o/l.json')

    def test_extra_roots_and_history_switch(self):
        roots = led.existing_book_roots('/a', {'LIBBY_EXISTING_BOOK_ROOTS': '/b:/c'}, environ={})
        self.assertEqual(roots, ['/a', '/b', '/c'])
        self.assertEqual(led.existing_book_roots('/a', {}, environ={'LIBBY_EXISTING_BOOK_ROOTS': '/d'}), ['/a', '/d'])
        self.assertTrue(led.history_check_enabled({}, environ={}))
        self.assertFalse(led.history_check_enabled({'LIBBY_HISTORY_CHECK': False}, environ={}))
        self.assertFalse(led.history_check_enabled({}, environ={'LIBBY_HISTORY_CHECK': 'off'}))


class TestFolders(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name

    def test_finds_plain_series_and_single_file_layouts(self):
        write_audio(os.path.join(self.root, 'McMann, Lisa', 'The Unwanteds'), ['Part_01.mp3', 'Part_02.mp3'])
        write_audio(os.path.join(self.root, 'Niven, Larry', 'Known Space', '18_Protector'), ['Part_01.mp3'])
        write_audio(os.path.join(self.root, 'Weir, Andy', 'Project Hail Mary'), ['Project Hail Mary.m4b'])
        write_audio(os.path.join(self.root, '.hidden', 'Nope'), ['a.mp3'])
        index = led.scan_book_folders([self.root])
        self.assertEqual(sorted(f['title'] for f in index), ['Project Hail Mary', 'Protector', 'The Unwanteds'])
        self.assertTrue(led.find_folder(index, 'The Unwanteds', 'Lisa McMann'))
        self.assertTrue(led.find_folder(index, 'Protector', 'Larry Niven'))
        self.assertTrue(led.find_folder(index, 'Project Hail Mary', 'Andy Weir'))
        self.assertIsNone(led.find_folder(index, 'The Unwanteds', 'Someone Else'))

    def test_a_half_finished_part_folder_is_not_done(self):
        write_audio(os.path.join(self.root, 'Wells, Martha', 'Gappy'), ['Part_01.mp3', 'Part_03.mp3'])
        write_audio(os.path.join(self.root, 'Wells, Martha', 'NoFirst'), ['Part_02.mp3'])
        index = led.scan_book_folders([self.root])
        self.assertEqual([f['complete'] for f in index], [False, False])
        self.assertIsNone(led.find_folder(index, 'Gappy', 'Martha Wells'))

    def test_a_failed_download_path_can_be_ignored(self):
        path = os.path.join(self.root, 'McMann, Lisa', 'The Unwanteds')
        write_audio(path, ['Part_01.mp3', 'Part_02.mp3'])
        index = led.scan_book_folders([self.root])
        self.assertIsNone(led.find_folder(index, 'The Unwanteds', 'Lisa McMann', ignore_paths=[path]))

    def test_missing_roots_are_fine(self):
        self.assertEqual(led.scan_book_folders(['/definitely/not/here']), [])


class TestTimeline(unittest.TestCase):
    def test_parses_borrows(self):
        entries = led.parse_timeline_text(TIMELINE)
        self.assertEqual([e['title'] for e in entries],
                         ['Parable of the Sower', 'Designing Your Life', 'Dune', 'The Raven Stratagem'])
        self.assertEqual(entries[0]['author'], 'Octavia E. Butler')
        self.assertEqual(entries[0]['date'], '11 DEC 2026')
        self.assertEqual(entries[3]['author'], 'Yoon Ha Lee')
        self.assertEqual(entries[3]['event'], 'Borrowed.')

    def test_history_lookup(self):
        entries = led.parse_timeline_text(TIMELINE)
        self.assertEqual(led.find_history(entries, 'Parable of the Sower', 'Octavia E. Butler')['date'], '11 DEC 2026')
        self.assertTrue(led.find_history(entries, 'Designing Your Life', 'Dave Evans'))   # second author
        self.assertTrue(led.find_history(entries, 'The Raven Stratagem', 'Yoon Ha Lee'))
        self.assertTrue(led.find_history(entries, 'Parable of the Sower: Earthseed 1', 'Octavia Butler'))
        self.assertIsNone(led.find_history(entries, 'Parable of the Sower', 'Someone Else'))
        self.assertIsNone(led.find_history(entries, 'Dune', 'Frank Herbert'))   # an ebook loan is not an audiobook
        self.assertIsNone(led.find_history(entries, 'Never Borrowed', 'Nobody'))
        self.assertIsNone(led.find_history([], 'Dune', 'Frank Herbert'))


class FakeTimelinePage:
    def __init__(self, text, fail=False):
        self.text, self.fail, self.visited = text, fail, []

    def goto(self, url, **kwargs):
        if self.fail:
            raise RuntimeError('net down')
        self.visited.append(url)

    def evaluate(self, script):
        return self.text if 'innerText' in script else None


class TestFetchHistory(unittest.TestCase):
    def test_reads_the_timeline_and_goes_back_to_the_shelf(self):
        page = FakeTimelinePage(TIMELINE)
        with Printed() as out, patch('libby_sync.navigate_to_shelf') as shelf:
            entries = fetch_libby_history(page, sleep=lambda s: None)
        self.assertEqual(page.visited, [libby_sync.TIMELINE_URL])
        self.assertEqual(len(entries), 4)
        shelf.assert_called_once()
        self.assertTrue(any(l.startswith('[history] read 4') for l in out.lines))

    def test_unreadable_or_empty_timeline_is_none_never_an_error(self):
        with Printed(), patch('libby_sync.navigate_to_shelf'):
            self.assertIsNone(fetch_libby_history(FakeTimelinePage('', fail=True), sleep=lambda s: None))
            self.assertIsNone(fetch_libby_history(FakeTimelinePage('Timeline Cover image only'),
                                                  wait_s=0, scrolls=1, sleep=lambda s: None))


class TestDecideNeverRedownloads(unittest.TestCase):
    def state(self, **kwargs):
        state = empty_sync_state()
        state.update(kwargs)
        return state

    def decide(self, state, loans=(), holds=(), **kwargs):
        return decide_sync_action(TITLE, AUTHOR, list(loans), list(holds), state, **kwargs)[0]

    def test_a_completed_record_is_final_even_when_the_files_moved(self):
        record = {'verified': True, 'returned': True, 'path': '/moved/away', 'title': TITLE}
        self.assertEqual(self.decide(self.state(completed={KEY: record})), 'skip_done')

    def test_unreturned_loan_of_ours_is_returned_not_downloaded(self):
        record = {'verified': True, 'returned': False, 'path': '/moved/away'}
        loan = {'title': TITLE, 'author': AUTHOR}
        self.assertEqual(self.decide(self.state(completed={KEY: record}), loans=[loan]), 'return_only')
        self.assertEqual(self.decide(self.state(completed={KEY: record})), 'skip_done')   # no loan: nothing to return

    def test_an_external_copy_is_done_without_being_verified(self):
        record = {'verified': False, 'finished': True, 'source': led.SOURCE_NEPHILA, 'path': 'nephila:/x'}
        loan = {'title': TITLE, 'author': AUTHOR}
        self.assertEqual(self.decide(self.state(completed={KEY: record})), 'skip_done')
        self.assertEqual(self.decide(self.state(completed={KEY: record}), loans=[loan]), 'skip_done')   # not ours to return

    def test_finished_false_opts_out(self):
        record = {'verified': False, 'finished': False}
        self.assertEqual(self.decide(self.state(completed={KEY: record})), 'place_hold')

    def test_the_recorded_libby_title_also_matches(self):
        state = self.state(completed={'wild|strayed': {'verified': True, 'title': 'Wild', 'author': 'Cheryl Strayed'}})
        action = decide_sync_action('Wild: From Lost to Found on the Pacific Crest Trail', 'Cheryl Strayed',
                                    [], [], state)[0]
        self.assertEqual(action, 'skip_done')

    def test_forgotten_books_are_new_again(self):
        state = self.state(completed={KEY: {'verified': True, 'returned': True}}, allowed={KEY: {}})
        self.assertEqual(self.decide(state), 'place_hold')

    def test_history_blocks_a_new_hold_or_borrow(self):
        history = {'date': '11 DEC 2026', 'event': 'Borrowed.'}
        ready = {'title': TITLE, 'author': AUTHOR, 'status': 'Ready to borrow!', 'ready': True}
        waiting = {'title': TITLE, 'author': AUTHOR, 'status': 'You are number 4', 'ready': False}
        self.assertEqual(self.decide(self.state(), history=history), 'skip_history')
        self.assertEqual(self.decide(self.state(), holds=[ready], history=history), 'skip_history')
        self.assertEqual(self.decide(self.state(), holds=[waiting], history=history), 'waiting')
        loan = {'title': TITLE, 'author': AUTHOR}
        self.assertEqual(self.decide(self.state(), loans=[loan], history=history), 'download')   # finishing a loan

    def test_a_failed_download_of_ours_allows_a_limited_retry(self):
        history = {'date': '11 DEC 2026'}
        two = self.state(attempts={KEY: {'count': 2}})
        self.assertEqual(self.decide(two, history=history), 'place_hold')
        three = self.state(attempts={KEY: {'count': libby_sync.MAX_DOWNLOAD_ATTEMPTS}})
        self.assertEqual(self.decide(three, history=history), 'skip_attempts')
        self.assertEqual(self.decide(three), 'skip_attempts')   # even with no Timeline entry

    def test_nothing_known_still_places_the_hold(self):
        self.assertEqual(self.decide(self.state()), 'place_hold')


class TestLookupFinished(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def test_order_state_ledger_folder(self):
        write_audio(os.path.join(self._tmp.name, 'McMann, Lisa', 'The Unwanteds'), ['Part_01.mp3'])
        ctx = SyncContext(ledger={KEY: {'title': TITLE, 'keys': [led.match_keys(TITLE, AUTHOR)[0]], 'source': 'x'}},
                          folders=led.scan_book_folders([self._tmp.name]))
        self.assertEqual(lookup_finished(empty_sync_state(), TITLE, AUTHOR, ctx)['source'], 'ledger')
        ctx.ledger = {}
        self.assertEqual(lookup_finished(empty_sync_state(), TITLE, AUTHOR, ctx)['source'], 'existing-folder')
        state = empty_sync_state()
        state['completed'][KEY] = {'verified': True}
        self.assertEqual(lookup_finished(state, TITLE, AUTHOR, ctx)['source'], 'state')
        self.assertIsNone(lookup_finished(empty_sync_state(), 'Other Book', 'Other Person', ctx))
        self.assertIsNone(lookup_finished(empty_sync_state(), TITLE, AUTHOR, None))

    def test_the_chosen_edition_id_finds_a_ledger_entry_under_another_title(self):
        ctx = SyncContext(ledger={'x|y': {'title': 'Different', 'keys': ['different|y'], 'media_ids': [A]}})
        state = empty_sync_state()
        state['editions'][KEY] = {'media_id': A}
        self.assertEqual(lookup_finished(state, TITLE, AUTHOR, ctx)['key'], 'x|y')

    def test_forget_overrides_every_source(self):
        write_audio(os.path.join(self._tmp.name, 'McMann, Lisa', 'The Unwanteds'), ['Part_01.mp3'])
        ctx = SyncContext(ledger={KEY: {'title': TITLE, 'keys': [led.match_keys(TITLE, AUTHOR)[0]]}},
                          folders=led.scan_book_folders([self._tmp.name]))
        state = empty_sync_state()
        state['completed'][KEY] = {'verified': True}
        state['allowed'][KEY] = {}
        self.assertIsNone(lookup_finished(state, TITLE, AUTHOR, ctx))

    def test_the_folder_of_a_failed_download_is_not_proof(self):
        path = os.path.join(self._tmp.name, 'McMann, Lisa', 'The Unwanteds')
        write_audio(path, ['Part_01.mp3', 'Part_02.mp3'])
        ctx = SyncContext(folders=led.scan_book_folders([self._tmp.name]))
        state = empty_sync_state()
        state['errors'][KEY] = {'path': path, 'detail': 'forward pass stopped before the last chapter'}
        self.assertIsNone(lookup_finished(state, TITLE, AUTHOR, ctx))


class TestSyncPass(SyncCase):
    """_sync_one_book with the fakes of SyncCase and a SyncContext."""

    def setUp(self):
        super().setUp()
        self.root = os.path.join(self._tmp.name, 'root')
        os.makedirs(self.root)
        self.ledger_path = os.path.join(self.root, led.LEDGER_NAME)
        self.ctx = SyncContext(ledger_path=self.ledger_path, ledger={}, folders=[], history=None)
        libby_sync.set_context(self.ctx)
        self.addCleanup(libby_sync.set_context, None)

    placed = {'status': ld.HOLD_PLACED, 'title': TITLE, 'author': AUTHOR}

    def assert_untouched(self, calls):
        calls['place'].assert_not_called()
        calls['download'].assert_not_called()
        calls['borrow'].assert_not_called()
        calls['returned'].assert_not_called()
        calls['cancel'].assert_not_called()

    def test_a_moved_book_is_not_borrowed_or_downloaded_again(self):
        self.state['completed'][KEY] = {'title': TITLE, 'author': AUTHOR, 'verified': True, 'returned': True,
                                        'path': os.path.join(self._tmp.name, 'moved-elsewhere')}
        calls = self.run_book(place_result=self.placed)
        self.assert_untouched(calls)
        self.assertEqual(self.summary['skip_done'], 1)
        self.assertTrue(any('no longer at' in l for l in calls['out'].lines))
        self.assertTrue(self.state['completed'][KEY]['verified'])   # not rewritten as "gone"

    def test_a_ledger_entry_survives_a_clean_state_file(self):
        self.ctx.ledger = {KEY: {'title': TITLE, 'author': AUTHOR, 'source': led.SOURCE_AUTOMATIC,
                                 'keys': [led.match_keys(TITLE, AUTHOR)[0]], 'path': '/gone', 'parts': 7}}
        calls = self.run_book(place_result=self.placed)
        self.assert_untouched(calls)
        record = self.disk()['completed'][KEY]
        self.assertEqual((record['source'], record['finished'], record['verified']),
                         (led.SOURCE_AUTOMATIC, True, False))

    def test_an_existing_book_folder_is_done_and_gets_remembered(self):
        write_audio(os.path.join(self.root, 'McMann, Lisa', 'The Unwanteds'), ['Part_01.mp3', 'Part_02.mp3'])
        self.ctx.folders = led.scan_book_folders([self.root])
        calls = self.run_book(place_result=self.placed)
        self.assert_untouched(calls)
        self.assertEqual(self.disk()['completed'][KEY]['source'], led.SOURCE_FOLDER)
        self.assertIn(KEY, led.load_ledger(self.ledger_path))
        # a later pass finds it in the ledger even if the folder is then moved away
        self.ctx.folders = []
        self.assertEqual(lookup_finished(self.state, TITLE, AUTHOR, self.ctx)['source'], 'state')

    def test_a_half_downloaded_folder_does_not_count(self):
        write_audio(os.path.join(self.root, 'McMann, Lisa', 'The Unwanteds'), ['Part_01.mp3', 'Part_04.mp3'])
        self.ctx.folders = led.scan_book_folders([self.root])
        calls = self.run_book(place_result=self.placed)
        calls['place'].assert_called_once()

    def test_an_open_loan_of_a_done_book_is_left_alone(self):
        self.ctx.ledger = {KEY: {'title': TITLE, 'keys': [led.match_keys(TITLE, AUTHOR)[0]], 'source': 'x'}}
        loan = {'title': TITLE, 'author': AUTHOR, 'index': 0, 'title_id': A}
        calls = self.run_book(loans=[loan])
        self.assert_untouched(calls)
        self.assertTrue(any('leaving the loan alone' in l for l in calls['out'].lines))

    def test_holds_on_an_external_copy_are_reported_not_cancelled(self):
        self.state['completed'][KEY] = {'title': TITLE, 'verified': False, 'finished': True,
                                        'source': led.SOURCE_NEPHILA, 'path': 'nephila:/x'}
        self.track(**{A: 'held'})
        calls = self.run_book()
        calls['cancel'].assert_not_called()
        self.assertTrue(any('leaving them in place' in l for l in calls['out'].lines))
        self.assertIn(KEY, self.state['edition_holds'])

    def test_history_stops_a_new_hold_and_records_why(self):
        self.ctx.history = led.parse_timeline_text(TIMELINE)
        with patch.object(self.ctx, 'history', led.parse_timeline_text(
                "Audiobook: 'The Unwanteds'. Cover image.\nThe Unwanteds\nTitle details at library\nLisa McMann\n"
                "Borrowed.\n4 JAN 2024\n4")):
            calls = self.run_book(place_result=self.placed)
        self.assert_untouched(calls)
        self.assertEqual(self.summary['skip_history'], 1)
        skipped = self.disk()['skipped'][KEY]
        self.assertEqual(skipped['reason'], 'previously_borrowed')
        self.assertTrue(any(l.startswith('  [history] skipping') for l in calls['out'].lines))
        self.assertTrue(any('--forget-book' in l for l in calls['out'].lines))

    def test_history_does_not_block_the_retry_of_a_failed_download(self):
        self.ctx.history = led.parse_timeline_text(
            "Audiobook: 'The Unwanteds'. Cover image.\nThe Unwanteds\nTitle details at library\nLisa McMann\n"
            "Borrowed.\n4 JAN 2024\n4")
        self.state['attempts'][KEY] = {'count': 1}
        calls = self.run_book(place_result=self.placed)
        calls['place'].assert_called_once()

    def test_downloads_that_never_verify_stop_after_the_limit(self):
        loan = {'title': TITLE, 'author': AUTHOR, 'index': 0}
        for expected in range(1, libby_sync.MAX_DOWNLOAD_ATTEMPTS + 1):
            self.run_book(loans=[loan], download_ok=False)
            self.assertEqual(self.disk()['attempts'][KEY]['count'], expected)
        calls = self.run_book(place_result=self.placed)           # the loan is gone now
        self.assert_untouched(calls)
        self.assertEqual(self.summary['skip_attempts'], 1)
        self.assertEqual(self.disk()['skipped'][KEY]['reason'], 'too_many_failed_downloads')

    def test_a_good_download_writes_the_ledger_and_clears_the_counters(self):
        self.state['attempts'][KEY] = {'count': 2}
        self.state['allowed'][KEY] = {'at': 'x'}
        loan = {'title': TITLE, 'author': AUTHOR, 'index': 0}
        self.run_book(loans=[loan])
        entry = led.load_ledger(self.ledger_path)[KEY]
        self.assertEqual((entry['source'], entry['path'], entry['parts']), (led.SOURCE_AUTOMATIC, self.book_dir, 2))
        data = self.disk()
        self.assertNotIn(KEY, data['attempts'])
        self.assertNotIn(KEY, data['allowed'])
        self.assertTrue(data['completed'][KEY]['verified'])
        # and the next pass, with the files moved away, does nothing
        os.rename(self.book_dir, self.book_dir + '-moved')
        calls = self.run_book(place_result=self.placed)
        self.assert_untouched(calls)

    def test_a_clean_checkout_with_the_ledger_restores_the_state(self):
        led.record_book(self.ledger_path, TITLE, AUTHOR, led.SOURCE_AUTOMATIC, media_ids=[A], book_path='/x', parts=3)
        fresh = empty_sync_state()
        context = SyncContext(ledger_path=self.ledger_path, ledger=led.load_ledger(self.ledger_path))
        with Printed():
            merge_ledger_and_state(context, fresh, self.path)
        self.assertEqual(fresh['completed'][KEY]['source'], led.SOURCE_AUTOMATIC)
        self.assertTrue(fresh['completed'][KEY]['finished'])
        self.assertEqual(fresh['completed'][KEY]['media_id'], A)

    def test_the_state_file_reaches_the_ledger(self):
        state = empty_sync_state()
        state['completed'][KEY] = {'title': TITLE, 'author': AUTHOR, 'verified': True, 'path': '/p', 'parts': 4,
                                   'media_id': A}
        state['completed']['dune|herbert'] = {'title': 'Dune', 'author': 'Frank Herbert', 'finished': False}
        context = SyncContext(ledger_path=self.ledger_path, ledger={})
        with Printed():
            merge_ledger_and_state(context, state, self.path)
        books = led.load_ledger(self.ledger_path)
        self.assertEqual(set(books), {KEY})
        self.assertEqual(books[KEY]['media_ids'], [A])

    def test_building_the_context_reads_everything_once(self):
        write_audio(os.path.join(self.root, 'Niven, Larry', 'Ringworld'), ['Part_01.mp3'])
        led.record_book(self.ledger_path, TITLE, AUTHOR, 'x')
        config = {'DOWNLOAD_DIRECTORY': self.root}
        state = empty_sync_state()
        page = object()
        with Printed(), patch('libby_sync.fetch_libby_history', return_value=[{'title': 'T'}]) as fetch:
            ctx = libby_sync.build_sync_context(page, state, self.path, config)
        fetch.assert_called_once_with(page)
        self.assertEqual(ctx.ledger_path, self.ledger_path)
        self.assertEqual([f['title'] for f in ctx.folders], ['Ringworld'])
        self.assertEqual(ctx.history, [{'title': 'T'}])
        self.assertIn(KEY, state['completed'])
        with Printed(), patch('libby_sync.fetch_libby_history') as fetch:
            ctx = libby_sync.build_sync_context(page, state, self.path, dict(config, LIBBY_HISTORY_CHECK=False))
        fetch.assert_not_called()
        self.assertIsNone(ctx.history)


class TestForget(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, 'state.json')
        self.ledger = os.path.join(self._tmp.name, led.LEDGER_NAME)

    def test_forget_clears_everything_and_sets_the_override(self):
        state = empty_sync_state()
        state['completed'][KEY] = {'title': TITLE, 'author': AUTHOR, 'verified': True}
        state['skipped'][KEY] = {'reason': 'previously_borrowed'}
        state['attempts'][KEY] = {'count': 3}
        state['errors'][KEY] = {'detail': 'x'}
        save_sync_state(state, self.path)
        led.record_book(self.ledger, TITLE, AUTHOR, 'x')
        key, cleared = forget_book_everywhere(TITLE, AUTHOR, state_path=self.path, ledger_path=self.ledger)
        self.assertEqual(key, KEY)
        self.assertEqual(set(cleared), {'completed', 'skipped', 'attempts', 'errors', 'ledger'})
        data = read_json(self.path)
        self.assertIn(KEY, data['allowed'])
        self.assertNotIn(KEY, data['completed'])
        self.assertEqual(led.load_ledger(self.ledger), {})
        self.assertIsNone(lookup_finished(load_sync_state(self.path), TITLE, AUTHOR, SyncContext()))

    def test_forget_while_a_pass_holds_an_older_copy_survives_the_passes_save(self):
        state = empty_sync_state()
        state['completed'][KEY] = {'title': TITLE, 'author': AUTHOR, 'verified': True}
        save_sync_state(state, self.path)
        running = load_sync_state(self.path)            # the pass loaded this
        forget_book_everywhere(TITLE, AUTHOR, state_path=self.path)   # then the user ran --forget-book
        save_sync_state(running, self.path)             # and the pass saves its in-memory copy
        data = read_json(self.path)
        self.assertIn(KEY, data['allowed'])             # the override survives
        self.assertIsNone(lookup_finished(data, TITLE, AUTHOR, None))

    def test_the_pass_clearing_an_override_removes_it_from_disk(self):
        state = empty_sync_state()
        state['allowed'][KEY] = {'at': 'x'}
        save_sync_state(state, self.path)
        running = load_sync_state(self.path)
        running['allowed'].pop(KEY)
        running.setdefault(libby_sync.ALLOWED_REMOVED, set()).add(KEY)
        save_sync_state(running, self.path)
        self.assertNotIn(KEY, read_json(self.path)['allowed'])

    def test_command_line(self):
        cwd = os.getcwd()
        os.chdir(self._tmp.name)
        self.addCleanup(os.chdir, cwd)
        state = empty_sync_state()
        state['completed'][KEY] = {'title': TITLE, 'author': AUTHOR, 'verified': True}
        save_sync_state(state, libby_sync.SYNC_STATE_FILE)
        with open('libby_config.json', 'w') as handle:
            json.dump({'AUDIOBOOKS_ROOT': self._tmp.name}, handle)
        with Printed() as out:
            code = ld.main(['--forget-book', TITLE, '--author', AUTHOR])
        self.assertEqual(code, 0)
        self.assertTrue(any('Forgot' in l for l in out.lines))
        self.assertIn(KEY, read_json(libby_sync.SYNC_STATE_FILE)['allowed'])

    def test_forget_book_is_rejected_with_the_other_modes_and_writes_no_log(self):
        for extra in (['--sync'], ['--list-goodreads'], ['--title', 'T'], ['--set-edition', 'T']):
            with Printed() as out, patch('libby_download.cmd_forget') as forget:
                self.assertEqual(ld.main(['--forget-book', TITLE] + extra), 2, extra)
            forget.assert_not_called()
        self.assertIsNone(ld.log_target_for_argv(['--forget-book', TITLE]))
        self.assertIsNone(ld.log_target_for_argv(['--forget-book=' + TITLE]))

    def test_ledger_flag_sets_the_path(self):
        self.addCleanup(led.set_cli_override, '')
        with Printed(), patch('libby_download.cmd_forget', return_value=0):
            ld.main(['--forget-book', TITLE, '--ledger', '/tmp/x/ledger.json'])
        self.assertEqual(led.resolve_ledger_path('/root', {}, environ={}), '/tmp/x/ledger.json')


class TestHumanModes(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.state_path = os.path.join(self.root, 'state.json')
        patcher = patch.object(ld, 'config', {'DOWNLOAD_DIRECTORY': self.root})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_warn_when_the_ledger_or_a_folder_has_the_book(self):
        led.record_book(os.path.join(self.root, led.LEDGER_NAME), TITLE, AUTHOR, led.SOURCE_NEPHILA, book_path='n:/x')
        write_audio(os.path.join(self.root, 'McMann, Lisa', 'The Unwanteds'), ['Part_01.mp3'])
        with Printed() as out:
            found = ld.warn_if_known('CLI mode', TITLE, AUTHOR, state_path=self.state_path)
        self.assertTrue(found)
        text = '\n'.join(out.lines)
        self.assertIn('the ledger has it (nephila-existing', text)
        self.assertIn('a book folder already exists', text)
        self.assertIn('Continuing because CLI mode is driven by you', text)

    def test_warn_includes_libbys_timeline_in_cli_mode(self):
        entries = led.parse_timeline_text(TIMELINE)
        with Printed() as out, patch('libby_sync.fetch_libby_history', return_value=entries):
            found = ld.warn_if_known('CLI mode', 'Parable of the Sower', 'Octavia E. Butler', page=object(),
                                     check_history=True, state_path=self.state_path)
        self.assertTrue(found)
        self.assertTrue(any("Timeline shows it was borrowed on 11 DEC 2026" in l for l in out.lines))

    def test_no_warning_for_a_new_book(self):
        with Printed() as out:
            self.assertFalse(ld.warn_if_known('interactive mode', 'Brand New', 'Nobody', state_path=self.state_path))
        self.assertEqual(out.lines, [])

    def test_cli_mode_records_the_ledger(self):
        with Printed():
            libby_sync.record_cli_download(TITLE, AUTHOR, {'path': '/p', 'parts': 7}, A, True, state_path=self.state_path)
        entry = led.load_ledger(os.path.join(self.root, led.LEDGER_NAME))[KEY]
        self.assertEqual((entry['source'], entry['media_ids'], entry['parts']), (led.SOURCE_CLI, [A], 7))
        self.assertEqual(read_json(self.state_path)['completed'][KEY]['source'], led.SOURCE_CLI)

    def test_interactive_mode_records_only_verified_downloads(self):
        book = os.path.join(self.root, 'McMann, Lisa', 'The Unwanteds')
        write_audio(book, ['Part_01.mp3', 'Part_02.mp3'])
        ledger = os.path.join(self.root, led.LEDGER_NAME)
        with Printed(), patch.object(ld, 'last_download_status', {'reached_end': False}):
            self.assertIsNone(ld.record_interactive_download(TITLE, AUTHOR, book, 2))
        self.assertEqual(led.load_ledger(ledger), {})
        with Printed(), patch.object(ld, 'last_download_status', {'reached_end': True}):
            self.assertEqual(ld.record_interactive_download(TITLE, AUTHOR, book, 2, media_ids=[A]), KEY)
        self.assertEqual(led.load_ledger(ledger)[KEY]['source'], led.SOURCE_INTERACTIVE)
        # automatic mode then leaves that book alone, loan or no loan
        ctx = SyncContext(ledger=led.load_ledger(ledger))
        self.assertEqual(lookup_finished(empty_sync_state(), TITLE, AUTHOR, ctx)['source'], 'ledger')


if __name__ == '__main__':
    unittest.main()
