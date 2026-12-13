"""Per-book edition records: precedence, merge-on-save, and the --set-edition CLI."""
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
from libby_sync import (
    book_sync_key, clear_book_edition, empty_sync_state, load_sync_state,
    refresh_editions, save_sync_state, set_book_edition,
)

ENTRIES = [
    {'title': 'The Unwanteds', 'author': 'Lisa McMann', 'format': 'audiobook', 'index': 0, 'title_id': '2038255'},
    {'title': 'The Unwanteds', 'author': 'Lisa McMann', 'format': 'audiobook', 'index': 1, 'title_id': '534859'},
]
KEY = 'the unwanteds|mcmann'


def record(media_id, **extra):
    return dict({'media_id': media_id, 'chosen_at': '2026-12-13T20:00:00Z'}, **extra)


class EditionTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self._tmp.name, 'state.json')
        ld.set_book_editions({})
        self.addCleanup(ld.set_book_editions, {})
        self.addCleanup(self._tmp.cleanup)

    def disk(self):
        with open(self.path) as handle:
            return json.load(handle)


class TestPrecedence(EditionTestCase):
    CFG = {'LIBBY_EDITION_OVERRIDES': {'The Unwanteds|mcmann': '111'}}

    def test_book_key_matches_the_state_key(self):
        self.assertEqual(book_sync_key('The Unwanteds', 'Lisa McMann'), KEY)

    def test_book_record_wins_over_config(self):
        editions = {KEY: record('534859')}
        self.assertEqual(
            ld.resolve_edition_override('The Unwanteds', 'Lisa McMann', self.CFG, editions),
            ('534859', 'book record'))

    def test_config_is_the_fallback(self):
        self.assertEqual(
            ld.resolve_edition_override('The Unwanteds', 'Lisa McMann', self.CFG, {}),
            ('111', 'config'))

    def test_nothing_set_means_normal_matching(self):
        self.assertEqual(ld.resolve_edition_override('Dune', 'Frank Herbert', self.CFG, {}), ('', ''))
        self.assertEqual(ld.resolve_edition_override('The Unwanteds', 'Lisa McMann', {}, {}), ('', ''))

    def test_empty_config_override_map_with_book_record(self):
        cfg = {'LIBBY_EDITION_OVERRIDES': {}}
        ld.set_book_editions({KEY: record('534859')})
        self.assertEqual(ld.edition_override_for('The Unwanteds', 'Lisa McMann', cfg), '534859')
        self.assertEqual(ld.resolve_edition_override('The Unwanteds', 'McMann, Lisa', cfg)[1], 'book record')

    def test_record_for_another_book_is_ignored(self):
        ld.set_book_editions({KEY: record('534859')})
        self.assertEqual(ld.edition_override_for('Dune', 'Frank Herbert', {}), '')

    def test_blank_media_id_falls_through_to_config(self):
        self.assertEqual(
            ld.resolve_edition_override('The Unwanteds', 'Lisa McMann', self.CFG, {KEY: record('')}),
            ('111', 'config'))

    def _search(self, cfg):
        scope = unittest.mock.MagicMock()
        with patch.object(ld, 'config', cfg), \
                patch('libby_download._run_one_search', return_value=('results', True)), \
                patch('libby_download._search_result_scope', return_value=scope), \
                patch('libby_download.collect_libby_search_entries', return_value=[dict(e) for e in ENTRIES]):
            return ld._search_and_open_audiobook(object(), 'The Unwanteds', 'Lisa McMann')

    def test_search_uses_the_book_record_and_logs_its_source(self):
        ld.set_book_editions({KEY: record('534859')})
        with patch('builtins.print') as printed:
            chosen, status = self._search({})
        self.assertEqual((status, chosen['title_id']), ('match', '534859'))
        lines = ' '.join(str(c.args[0]) for c in printed.call_args_list if c.args)
        self.assertIn('Edition override (book record): using OverDrive id 534859', lines)

    def test_search_logs_config_source(self):
        with patch('builtins.print') as printed:
            chosen, _status = self._search({'LIBBY_EDITION_OVERRIDES': {KEY: '534859'}})
        self.assertEqual(chosen['title_id'], '534859')
        lines = ' '.join(str(c.args[0]) for c in printed.call_args_list if c.args)
        self.assertIn('Edition override (config): using OverDrive id 534859', lines)

    def test_book_record_beats_a_different_config_id(self):
        ld.set_book_editions({KEY: record('2038255')})
        chosen, _status = self._search({'LIBBY_EDITION_OVERRIDES': {KEY: '534859'}})
        self.assertEqual(chosen['title_id'], '2038255')

    def test_no_pin_hands_every_edition_to_the_edition_policy(self):
        editions, status = self._search({})
        self.assertEqual(status, ld.HOLD_MULTIPLE)
        self.assertEqual(sorted(e['title_id'] for e in editions), ['2038255', '534859'])


class TestStateFile(EditionTestCase):
    def test_empty_state_has_editions(self):
        self.assertEqual(empty_sync_state()['editions'], {})

    def test_load_tolerates_a_missing_or_bad_editions_section(self):
        with open(self.path, 'w') as handle:
            json.dump({'version': 1, 'completed': {}, 'holds': {}, 'skipped': {}, 'errors': {}}, handle)
        self.assertEqual(load_sync_state(self.path)['editions'], {})
        with open(self.path, 'w') as handle:
            json.dump({'version': 1, 'editions': ['nope']}, handle)
        self.assertEqual(load_sync_state(self.path)['editions'], {})
        self.assertEqual(load_sync_state(os.path.join(self._tmp.name, 'absent.json'))['editions'], {})

    def test_editions_survive_a_book_moving_between_buckets(self):
        set_book_edition('The Unwanteds', 'Lisa McMann', '534859', state_path=self.path)
        state = load_sync_state(self.path)
        state['holds'][KEY] = {'title': 'The Unwanteds'}
        save_sync_state(state, self.path)
        state = load_sync_state(self.path)
        state['holds'].pop(KEY)
        libby_sync._save_state_record(state, 'completed', KEY, {'verified': True}, self.path)
        self.assertEqual(self.disk()['editions'][KEY]['media_id'], '534859')
        self.assertIn(KEY, self.disk()['completed'])

    def test_bookkeeping_key_is_not_written_to_disk(self):
        save_sync_state(load_sync_state(self.path), self.path)
        self.assertNotIn(libby_sync.EDITIONS_LOADED, self.disk())

    def test_save_keeps_an_edition_written_by_another_process(self):
        state = load_sync_state(self.path)            # pass starts: no editions
        save_sync_state(state, self.path)
        set_book_edition('The Unwanteds', 'Lisa McMann', '534859', state_path=self.path)  # CLI mid-pass
        state['completed']['dune|herbert'] = {'verified': True}
        save_sync_state(state, self.path)             # the pass saves after a book
        self.assertEqual(self.disk()['editions'][KEY]['media_id'], '534859')
        self.assertEqual(state['editions'][KEY]['media_id'], '534859')  # and memory sees it

    def test_save_does_not_resurrect_a_cleared_edition(self):
        set_book_edition('The Unwanteds', 'Lisa McMann', '534859', state_path=self.path)
        state = load_sync_state(self.path)
        self.assertTrue(clear_book_edition('The Unwanteds', 'Lisa McMann', state_path=self.path))
        save_sync_state(state, self.path)
        self.assertEqual(self.disk()['editions'], {})

    def test_save_writes_an_edition_set_in_memory(self):
        state = load_sync_state(self.path)
        state['editions'][KEY] = record('534859')
        save_sync_state(state, self.path)
        self.assertEqual(self.disk()['editions'][KEY]['media_id'], '534859')

    def test_save_keeps_the_dict_object_libby_download_holds(self):
        state = load_sync_state(self.path)
        ld.set_book_editions(state['editions'])
        set_book_edition('The Unwanteds', 'Lisa McMann', '534859', state_path=self.path)
        save_sync_state(state, self.path)
        self.assertEqual(ld.edition_override_for('The Unwanteds', 'Lisa McMann', {}), '534859')

    def test_refresh_editions_reads_disk(self):
        state = load_sync_state(self.path)
        ld.set_book_editions(state['editions'])
        set_book_edition('The Unwanteds', 'Lisa McMann', '534859', state_path=self.path)
        refresh_editions(state, self.path)
        self.assertEqual(ld.resolve_edition_override('The Unwanteds', 'Lisa McMann', {}),
                         ('534859', 'book record'))
        clear_book_edition('The Unwanteds', 'Lisa McMann', state_path=self.path)
        refresh_editions(state, self.path)
        self.assertEqual(ld.edition_override_for('The Unwanteds', 'Lisa McMann', {}), '')

    def test_atomic_write_leaves_no_temp_file(self):
        set_book_edition('The Unwanteds', 'Lisa McMann', '534859', state_path=self.path)
        leftovers = [n for n in os.listdir(self._tmp.name) if n.endswith('.tmp')]
        self.assertEqual(leftovers, [])


class TestEditionCommands(EditionTestCase):
    def test_set_records_media_id_time_and_note(self):
        key = set_book_edition('The Unwanteds', 'Lisa McMann', '534859', note='Simon Jones',
                               state_path=self.path, now='2026-12-13T20:10:00Z')
        self.assertEqual(key, KEY)
        self.assertEqual(self.disk()['editions'][KEY],
                         {'media_id': '534859', 'chosen_at': '2026-12-13T20:10:00Z', 'note': 'Simon Jones'})

    def test_set_keeps_other_state_and_replaces_the_pick(self):
        with open(self.path, 'w') as handle:
            json.dump({'version': 1, 'completed': {'x|y': {'verified': True}}, 'holds': {},
                       'skipped': {}, 'errors': {}}, handle)
        set_book_edition('The Unwanteds', 'Lisa McMann', '111', state_path=self.path)
        set_book_edition('The Unwanteds', 'McMann, Lisa', '534859', state_path=self.path)
        data = self.disk()
        self.assertEqual(data['editions'][KEY]['media_id'], '534859')
        self.assertEqual(len(data['editions']), 1)
        self.assertEqual(data['completed'], {'x|y': {'verified': True}})

    def test_set_rejects_a_bad_media_id(self):
        for bad in ('', 'abc', None, '12 3'):
            with self.assertRaises(ValueError):
                set_book_edition('The Unwanteds', 'Lisa McMann', bad, state_path=self.path)
        self.assertFalse(os.path.exists(self.path))

    def test_clear(self):
        set_book_edition('The Unwanteds', 'Lisa McMann', '534859', state_path=self.path)
        self.assertTrue(clear_book_edition('The Unwanteds', 'Lisa McMann', state_path=self.path))
        self.assertFalse(clear_book_edition('The Unwanteds', 'Lisa McMann', state_path=self.path))
        self.assertEqual(self.disk()['editions'], {})

    def test_cli_set_and_clear(self):
        with patch.object(libby_sync, 'SYNC_STATE_FILE', self.path), patch('builtins.print') as printed:
            code = ld.main(['--set-edition', 'The Unwanteds', '--author', 'Lisa McMann',
                            '--media-id', '534859', '--edition-note', 'Simon Jones'])
            self.assertEqual(code, 0)
            self.assertEqual(self.disk()['editions'][KEY]['media_id'], '534859')
            self.assertIn(KEY, ' '.join(str(c.args[0]) for c in printed.call_args_list))
            code = ld.main(['--clear-edition', 'The Unwanteds', '--author', 'Lisa McMann'])
            self.assertEqual(code, 0)
            self.assertEqual(self.disk()['editions'], {})
            self.assertEqual(ld.main(['--clear-edition', 'The Unwanteds', '--author', 'Lisa McMann']), 0)

    def test_cli_errors(self):
        with patch.object(libby_sync, 'SYNC_STATE_FILE', self.path), patch('builtins.print'):
            self.assertEqual(ld.main(['--set-edition', 'The Unwanteds']), 2)
            self.assertEqual(ld.main(['--set-edition', 'The Unwanteds', '--media-id', 'abc']), 2)
            self.assertEqual(ld.main(['--set-edition', 'A', '--clear-edition', 'A', '--media-id', '1']), 2)
        self.assertFalse(os.path.exists(self.path))


if __name__ == '__main__':
    unittest.main()
