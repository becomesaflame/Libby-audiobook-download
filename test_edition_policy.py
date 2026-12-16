"""Automatic edition policy, cancel-hold helper, and CLI mode. Browser steps are faked."""
import io
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import libby_download as ld
import test_support

test_support.isolate_claims()

import libby_sync
from libby_sync import (
    _sync_one_book, book_sync_key, decide_sync_action, empty_sync_state, load_sync_state,
    record_cli_download, save_sync_state, tracked_edition_ids,
)

TITLE, AUTHOR = 'The Unwanteds', 'Lisa McMann'
KEY = 'the unwanteds|mcmann'
A, B, C = '534859', '2038255', '777001'


def edition(media_id, index):
    return {'title': TITLE, 'author': AUTHOR, 'format': 'audiobook', 'index': index,
            'title_id': media_id, '_tile': f'tile-{media_id}', '_query': 'The Unwanteds Lisa McMann'}


def read_json(path):
    with open(path) as handle:
        return json.load(handle)


def summary():
    return {'skip_done': 0, 'waiting': 0, 'placed': 0, 'downloaded': 0,
            'returned': 0, 'not_owned': 0, 'deferred': 0, 'failed': 0}


class Printed:
    """Collect print() output while a block runs."""

    def __enter__(self):
        self._patch = patch('builtins.print', side_effect=self._print)
        self.lines = []
        self._patch.start()
        return self

    def _print(self, *args, **kwargs):
        self.lines.append(' '.join(str(a) for a in args))

    def __exit__(self, *exc):
        self._patch.stop()

    def edition_lines(self):
        return [line for line in self.lines if line.startswith('[edition]')]


class TestMatchingEditions(unittest.TestCase):
    def test_lists_every_matching_audiobook_once(self):
        rows = [
            {'title': TITLE, 'author': AUTHOR, 'format': 'audiobook', 'index': 0, 'title_id': B},
            {'title': TITLE, 'author': 'McMann, Lisa', 'format': 'audiobook', 'index': 1, 'title_id': A},
            {'title': TITLE, 'author': AUTHOR, 'format': 'ebook', 'index': 2, 'title_id': '9'},
            {'title': TITLE, 'author': AUTHOR, 'format': 'audiobook', 'index': 3, 'title_id': A},
            {'title': 'Island of Silence', 'author': AUTHOR, 'format': 'audiobook', 'index': 4, 'title_id': '5'},
        ]
        found = ld.matching_audiobook_editions(rows, TITLE, AUTHOR)
        self.assertEqual([r['title_id'] for r in found], [B, A])

    def test_search_returns_all_editions_when_author_given(self):
        scope = MagicMock()
        rows = [dict(edition(B, 0)), dict(edition(A, 1))]
        for r in rows:
            r.pop('_tile'); r.pop('_query')
        ld.set_book_editions({})
        with patch.object(ld, 'config', {}), \
                patch('libby_download._run_one_search', return_value=('results', True)), \
                patch('libby_download._search_result_scope', return_value=scope), \
                patch('libby_download.collect_libby_search_entries', return_value=rows):
            found, status = ld._search_and_open_audiobook(object(), TITLE, AUTHOR)
            no_author = ld._search_and_open_audiobook(object(), TITLE, '')
        self.assertEqual(status, ld.HOLD_MULTIPLE)
        self.assertEqual([e['title_id'] for e in found], [B, A])
        self.assertTrue(all('_tile' in e and e['_query'] for e in found))
        self.assertEqual(no_author, (None, ld.HOLD_AMBIGUOUS))

    def test_pin_skips_the_multi_edition_logic(self):
        ld.set_book_editions({KEY: {'media_id': A}})
        self.addCleanup(ld.set_book_editions, {})
        chosen = {'title': TITLE, 'author': AUTHOR, 'title_id': A, '_tile': None}
        with patch('libby_download.current_library_key', return_value=''), \
                patch('libby_download._search_and_open_audiobook', return_value=(chosen, 'match')), \
                patch('libby_download._handle_multiple_editions') as multi, \
                patch('libby_download.collect_title_action_labels', return_value=(['Borrow'], '')), \
                patch('libby_download.borrow_audiobook_from_title_page', return_value=True):
            result = ld.place_audiobook_hold(object(), TITLE, AUTHOR)
        multi.assert_not_called()
        self.assertEqual(result['status'], ld.HOLD_BORROWED)

    def test_place_hold_hands_multiple_editions_to_the_policy(self):
        eds = [edition(A, 0), edition(B, 1)]
        with patch('libby_download.current_library_key', return_value=''), \
                patch('libby_download._search_and_open_audiobook', return_value=(eds, ld.HOLD_MULTIPLE)), \
                patch('libby_download._handle_multiple_editions', return_value={'status': 'x'}) as multi:
            ld.place_audiobook_hold(object(), TITLE, AUTHOR, allow_borrow=False, hold_guard=None)
        multi.assert_called_once()
        self.assertEqual(multi.call_args.args[3], eds)
        self.assertFalse(multi.call_args.kwargs['allow_borrow'])


class TestMultiEditionPolicy(unittest.TestCase):
    """Steps 1, 2 and 4 in libby_download._handle_multiple_editions."""

    def run_policy(self, actions, allow_borrow=True, guard=None, borrow=True, place=None):
        eds = [edition(mid, i) for i, mid in enumerate(actions)]
        place = place or (lambda page, scope, tile, t, a, g=None: {'status': ld.HOLD_PLACED})
        with Printed() as out, \
                patch('libby_download._tile_action', side_effect=lambda page, tile: (actions[tile[5:]], [], '')), \
                patch('libby_download.borrow_audiobook_from_title_page', return_value=borrow) as borrow_fn, \
                patch('libby_download._place_hold_on_tile', side_effect=place) as place_fn, \
                patch('libby_download._fresh_edition_tile', side_effect=lambda page, q, mid: f'tile-{mid}'):
            result = ld._handle_multiple_editions(object(), TITLE, AUTHOR, eds,
                                                  allow_borrow=allow_borrow, hold_guard=guard)
        return result, borrow_fn, place_fn, out

    def test_step1_borrows_the_first_available_edition(self):
        result, borrow_fn, place_fn, out = self.run_policy(
            {A: ld.HOLD_CAN_PLACE, B: ld.HOLD_AVAILABLE_NOW, C: ld.HOLD_AVAILABLE_NOW})
        self.assertEqual((result['status'], result['media_id']), (ld.HOLD_BORROWED, B))
        borrow_fn.assert_called_once()
        self.assertEqual(borrow_fn.call_args.kwargs['scope'], f'tile-{B}')
        place_fn.assert_not_called()
        self.assertTrue(any(f'choice: \'{TITLE}\' -> OverDrive {B}' in l for l in out.edition_lines()))

    def test_step1_respects_the_loan_reserve(self):
        result, borrow_fn, _p, out = self.run_policy(
            {A: ld.HOLD_CAN_PLACE, B: ld.HOLD_AVAILABLE_NOW}, allow_borrow=False)
        self.assertEqual(result['status'], ld.HOLD_DEFERRED)
        borrow_fn.assert_not_called()
        self.assertTrue(any('loan slot is reserved' in l for l in out.edition_lines()))

    def test_step1_loan_cap_on_the_sheet_defers(self):
        result, _b, _p, _o = self.run_policy({A: ld.HOLD_AVAILABLE_NOW, B: ld.HOLD_CAN_PLACE},
                                             borrow=ld.CIRC_LOAN_CAP)
        self.assertEqual(result['status'], ld.HOLD_DEFERRED)

    def test_already_borrowed_edition_is_used(self):
        result, borrow_fn, place_fn, _o = self.run_policy(
            {A: ld.HOLD_CAN_PLACE, B: ld.HOLD_ALREADY_BORROWED})
        self.assertEqual((result['status'], result['media_id']), (ld.HOLD_ALREADY_BORROWED, B))
        borrow_fn.assert_not_called()
        place_fn.assert_not_called()

    def test_step2_holds_on_every_edition(self):
        result, _b, place_fn, out = self.run_policy({A: ld.HOLD_CAN_PLACE, B: ld.HOLD_CAN_PLACE})
        self.assertEqual(result['status'], ld.HOLD_PLACED)
        self.assertEqual(result['media_ids']['held'], [A, B])
        self.assertEqual(place_fn.call_count, 2)
        placed = [l for l in out.edition_lines() if l.startswith('[edition] hold placed')]
        self.assertEqual(len(placed), 2)
        self.assertIn(B, placed[1])

    def test_step2_keeps_the_hold_reserve_and_defers_the_rest(self):
        slots = {'free': 1}

        def guard():
            return slots['free'] > 0

        def place(page, scope, tile, t, a, g=None):
            slots['free'] -= 1
            return {'status': ld.HOLD_PLACED}

        result, _b, place_fn, out = self.run_policy(
            {A: ld.HOLD_CAN_PLACE, B: ld.HOLD_CAN_PLACE, C: ld.HOLD_CAN_PLACE}, guard=guard, place=place)
        self.assertEqual(result['status'], ld.HOLD_PLACED)
        self.assertEqual(result['media_ids']['held'], [A])
        self.assertEqual(result['media_ids']['deferred'], [B, C])
        self.assertEqual(place_fn.call_count, 1)
        self.assertTrue(any('reserved hold slot' in l for l in out.edition_lines()))

    def test_step2_no_room_at_all(self):
        result, _b, place_fn, _o = self.run_policy({A: ld.HOLD_CAN_PLACE, B: ld.HOLD_CAN_PLACE},
                                                   guard=lambda: False)
        self.assertEqual(result['status'], ld.HOLD_DEFERRED_HOLDS)
        place_fn.assert_not_called()

    def test_step2_sheet_reserve_counts_as_deferred(self):
        result, _b, _p, _o = self.run_policy(
            {A: ld.HOLD_CAN_PLACE, B: ld.HOLD_CAN_PLACE},
            place=lambda *a, **k: {'status': ld.HOLD_DEFERRED_HOLDS})
        self.assertEqual(result['status'], ld.HOLD_DEFERRED_HOLDS)
        self.assertEqual(result['media_ids']['deferred'], [A, B])

    def test_step2_existing_hold_is_kept_and_others_added(self):
        result, _b, place_fn, _o = self.run_policy({A: ld.HOLD_ALREADY_ON_HOLD, B: ld.HOLD_CAN_PLACE})
        self.assertEqual(result['media_ids']['held'], [A, B])
        self.assertEqual(result['media_ids']['placed'], [B])
        self.assertEqual(place_fn.call_count, 1)

    def test_step2_unholdable_edition_is_skipped(self):
        result, _b, _p, _o = self.run_policy({A: ld.HOLD_NOT_OWNED, B: ld.HOLD_CAN_PLACE})
        self.assertEqual(result['media_ids']['unholdable'], [A])
        self.assertEqual(result['media_ids']['held'], [B])


class TestDecideMultiEdition(unittest.TestCase):
    def state(self, tracked=None):
        state = empty_sync_state()
        if tracked:
            state['edition_holds'][KEY] = {'editions': {m: {'status': s} for m, s in tracked.items()}}
        return state

    def test_two_holds_are_a_multi_hold_group(self):
        holds = [{'title': TITLE, 'author': AUTHOR, 'title_id': A}, {'title': TITLE, 'author': AUTHOR, 'title_id': B}]
        self.assertEqual(decide_sync_action(TITLE, AUTHOR, [], holds, self.state())[0], 'multi_hold')

    def test_one_hold_with_tracked_editions_is_a_multi_hold_group(self):
        holds = [{'title': TITLE, 'author': AUTHOR, 'title_id': A}]
        state = self.state({A: 'held', B: 'deferred'})
        self.assertEqual(decide_sync_action(TITLE, AUTHOR, [], holds, state)[0], 'multi_hold')
        self.assertEqual(decide_sync_action(TITLE, AUTHOR, [], holds, self.state())[0], 'waiting')

    def test_two_loans_download_one(self):
        loans = [{'title': TITLE, 'author': AUTHOR, 'title_id': A}, {'title': TITLE, 'author': AUTHOR, 'title_id': B}]
        self.assertEqual(decide_sync_action(TITLE, AUTHOR, loans, [], self.state())[0], 'download_multi')

    def test_every_tracked_hold_gone_searches_again(self):
        self.assertEqual(decide_sync_action(TITLE, AUTHOR, [], [], self.state({A: 'held', B: 'held'}))[0],
                         'place_hold')


class SyncCase(unittest.TestCase):
    """Runs _sync_one_book with every browser step faked."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, 'state.json')
        self.state = empty_sync_state()
        self.book_dir = os.path.join(self._tmp.name, 'book')
        os.makedirs(self.book_dir)
        for n in (1, 2):
            open(os.path.join(self.book_dir, f'Part_0{n}.mp3'), 'wb').close()
        ld.set_book_editions(self.state['editions'])
        self.addCleanup(ld.set_book_editions, {})

    def track(self, **editions):
        self.state['edition_holds'][KEY] = {
            'title': TITLE, 'author': AUTHOR,
            'editions': {mid: {'status': status} for mid, status in editions.items()}}

    def download(self, ok=True):
        return {'ok': ok, 'path': self.book_dir, 'detail': '2 parts', 'parts': 2, 'title': TITLE, 'author': AUTHOR}

    def run_book(self, loans=(), holds=(), place_result=None, loan_count=3, hold_counts=(5, 15),
                 cancel_ok=True, download_ok=True, place_side_effect=None):
        self.summary = summary()
        calls = {}
        with Printed() as out, \
                patch('libby_sync.navigate_to_shelf', return_value=True), \
                patch('libby_sync._loan_entries', return_value=list(loans)), \
                patch('libby_sync._collect_hold_entries', return_value=list(holds)), \
                patch('libby_sync.count_shelf_loans', return_value=loan_count), \
                patch('libby_sync.shelf_hold_counts', return_value=hold_counts), \
                patch('libby_sync.place_audiobook_hold', return_value=place_result,
                      side_effect=place_side_effect) as place, \
                patch('libby_sync.download_loan_for_sync', return_value=self.download(download_ok)) as download, \
                patch('libby_sync.return_audiobook_loan', return_value=True) as returned, \
                patch('libby_sync.borrow_audiobook_hold', return_value=True) as borrow, \
                patch('libby_sync.borrow_success_visible', return_value=True), \
                patch('libby_sync.audiobook_hold_tiles') as tiles, \
                patch('libby_sync.cancel_audiobook_hold', return_value=cancel_ok) as cancel:
            _sync_one_book(object(), TITLE, AUTHOR, self.state, self.path, self.summary)
        calls.update(place=place, download=download, returned=returned, borrow=borrow, tiles=tiles,
                     cancel=cancel, out=out)
        return calls

    def disk(self):
        with open(self.path) as handle:
            return json.load(handle)


class TestSyncEditionPolicy(SyncCase):
    def test_step2_holds_are_tracked_per_book(self):
        result = {'status': ld.HOLD_PLACED, 'title': TITLE, 'author': AUTHOR,
                  'media_ids': {'all': [A, B, C], 'held': [A, B], 'placed': [A, B], 'deferred': [C],
                                'unholdable': [], 'failed': []}}
        self.run_book(place_result=result)
        tracked = self.disk()['edition_holds'][KEY]['editions']
        self.assertEqual({m: v['status'] for m, v in tracked.items()}, {A: 'held', B: 'held', C: 'deferred'})
        self.assertEqual(self.disk()['holds'][KEY]['editions'], [A, B])
        self.assertEqual(self.summary['placed'], 1)

    def test_step1_borrowed_edition_is_downloaded_and_recorded(self):
        result = {'status': ld.HOLD_BORROWED, 'title': TITLE, 'author': AUTHOR, 'media_id': B,
                  'media_ids': {'all': [A, B], 'held': [], 'placed': [], 'deferred': [], 'unholdable': [], 'failed': []}}
        calls = self.run_book(place_result=result)
        self.assertEqual(calls['download'].call_args.kwargs['media_id'], B)
        self.assertEqual(calls['returned'].call_args.kwargs['media_id'], B)
        self.assertEqual(self.disk()['editions'][KEY]['media_id'], B)
        self.assertEqual(self.disk()['completed'][KEY]['media_id'], B)
        self.assertTrue(any('chosen edition recorded' in l for l in calls['out'].edition_lines()))

    def test_step3_granted_hold_is_borrowed_recorded_and_the_others_cancelled(self):
        self.track(**{A: 'held', B: 'held', C: 'deferred'})
        holds = [{'title': TITLE, 'author': AUTHOR, 'title_id': A, 'ready': False, 'status': 'Wait list', 'index': 0},
                 {'title': TITLE, 'author': AUTHOR, 'title_id': B, 'ready': True, 'status': 'Ready to borrow!', 'index': 1}]
        calls = self.run_book(holds=holds)
        calls['borrow'].assert_called_once()
        calls['tiles'].return_value.nth.assert_called_with(1)
        self.assertEqual(calls['download'].call_args.kwargs['media_id'], B)
        self.assertEqual(calls['returned'].call_args.kwargs['media_id'], B)
        self.assertEqual([c.kwargs['media_id'] for c in calls['cancel'].call_args_list], [A])
        data = self.disk()
        self.assertEqual(data['editions'][KEY]['media_id'], B)
        self.assertNotIn(KEY, data['edition_holds'])
        lines = calls['out'].edition_lines()
        self.assertTrue(any(l.startswith(f"[edition] hold granted: '{TITLE}' OverDrive {B}") for l in lines))
        self.assertTrue(any(l.startswith(f"[edition] hold cancelled: '{TITLE}' OverDrive {A}") for l in lines))

    def test_step3_ready_hold_waits_when_the_loan_reserve_is_reached(self):
        self.track(**{A: 'held', B: 'held'})
        holds = [{'title': TITLE, 'author': AUTHOR, 'title_id': A, 'ready': True, 'index': 0},
                 {'title': TITLE, 'author': AUTHOR, 'title_id': B, 'ready': False, 'index': 1}]
        calls = self.run_book(holds=holds, loan_count=9)
        calls['borrow'].assert_not_called()
        calls['cancel'].assert_not_called()
        self.assertEqual(self.state['deferred'][KEY]['reason'], 'loan slot reserved')

    def test_step3_failed_cancel_is_retried_on_the_next_pass(self):
        self.track(**{A: 'held', B: 'held'})
        holds = [{'title': TITLE, 'author': AUTHOR, 'title_id': A, 'ready': True, 'index': 0},
                 {'title': TITLE, 'author': AUTHOR, 'title_id': B, 'ready': False, 'index': 1}]
        self.run_book(holds=holds, cancel_ok=False)
        self.assertEqual(self.state['edition_holds'][KEY]['editions'][B]['status'], 'cancel_failed')
        # Next pass: the book is done, so only the leftover hold is cancelled. Nothing is placed.
        calls = self.run_book(holds=holds[1:])
        self.assertEqual(self.summary['skip_done'], 1)
        self.assertEqual([c.kwargs['media_id'] for c in calls['cancel'].call_args_list], [B])
        calls['place'].assert_not_called()
        self.assertNotIn(KEY, self.state['edition_holds'])

    def test_step5_missing_tracked_hold_is_placed_again_within_the_reserve(self):
        self.track(**{A: 'held', B: 'held'})
        holds = [{'title': TITLE, 'author': AUTHOR, 'title_id': A, 'ready': False, 'index': 0}]
        seen = {}

        def place(page, title, author='', allow_borrow=True, hold_guard=None):
            seen['guard'] = hold_guard()
            return {'status': ld.HOLD_PLACED, 'title': TITLE, 'author': AUTHOR,
                    'media_ids': {'all': [A, B], 'held': [A, B], 'placed': [B], 'deferred': [],
                                  'unholdable': [], 'failed': []}}

        ld.HOLD_CARD_STATE.update(attempted=True, read_ok=True, home='bpl', last_known={}, cards={
            'bpl': {'library': 'Boston Public Library', 'key': 'bpl', 'residency': 'home',
                    'holds': 13, 'limit': 15, 'titles': []}})
        calls = self.run_book(holds=holds, place_side_effect=place, hold_counts=(13, 15))
        calls['place'].assert_called_once()
        self.assertTrue(seen['guard'])
        self.assertTrue(any('not on the shelf' in l for l in calls['out'].edition_lines()))
        self.assertEqual(self.state['edition_holds'][KEY]['editions'][B]['status'], 'held')

    def test_step5_reserve_blocks_the_replacement(self):
        self.track(**{A: 'held', B: 'held'})
        holds = [{'title': TITLE, 'author': AUTHOR, 'title_id': A, 'ready': False, 'index': 0}]
        seen = {}

        def place(page, title, author='', allow_borrow=True, hold_guard=None):
            seen['guard'] = hold_guard()
            return {'status': ld.HOLD_DEFERRED_HOLDS, 'title': TITLE, 'author': AUTHOR,
                    'media_ids': {'all': [A, B], 'held': [A], 'placed': [], 'deferred': [B],
                                  'unholdable': [], 'failed': []}}

        ld.HOLD_CARD_STATE.update(attempted=True, read_ok=True, home='bpl', last_known={}, cards={
            'bpl': {'library': 'Boston Public Library', 'key': 'bpl', 'residency': 'home',
                    'holds': 14, 'limit': 15, 'titles': []}})
        self.run_book(holds=holds, place_side_effect=place, hold_counts=(14, 15))
        self.assertFalse(seen['guard'])
        self.assertEqual(self.state['edition_holds'][KEY]['editions'][B]['status'], 'deferred')
        self.assertEqual(self.state['deferred'][KEY]['reason'], 'hold slot reserved')

    def test_waiting_group_with_every_hold_present_does_nothing(self):
        self.track(**{A: 'held', B: 'held'})
        holds = [{'title': TITLE, 'author': AUTHOR, 'title_id': A, 'ready': False, 'index': 0},
                 {'title': TITLE, 'author': AUTHOR, 'title_id': B, 'ready': False, 'index': 1}]
        calls = self.run_book(holds=holds)
        calls['place'].assert_not_called()
        self.assertEqual(self.summary['waiting'], 1)

    def test_step5_not_after_the_chosen_edition_was_downloaded(self):
        self.state['completed'][KEY] = {'verified': True, 'returned': True, 'path': self.book_dir,
                                        'media_id': B, 'updated_at': '2026-12-13T20:00:00Z'}
        self.state['editions'][KEY] = {'media_id': B}
        self.track(**{A: 'deferred', B: 'chosen'})
        calls = self.run_book(holds=[])
        calls['place'].assert_not_called()
        calls['cancel'].assert_not_called()
        self.assertNotIn(KEY, self.state['edition_holds'])

    def test_shelf_several_holds_untracked_become_a_group(self):
        holds = [{'title': TITLE, 'author': AUTHOR, 'title_id': A, 'ready': False, 'index': 0},
                 {'title': TITLE, 'author': AUTHOR, 'title_id': B, 'ready': False, 'index': 1}]
        self.run_book(holds=holds)
        self.assertEqual(sorted(tracked_edition_ids(self.state, KEY)), sorted([A, B]))

    def test_shelf_several_loans_download_first_and_return_the_rest(self):
        loans = [{'title': TITLE, 'author': AUTHOR, 'title_id': A, 'index': 0},
                 {'title': TITLE, 'author': AUTHOR, 'title_id': B, 'index': 1}]
        calls = self.run_book(loans=loans)
        self.assertEqual(calls['download'].call_args.kwargs['media_id'], A)
        self.assertEqual([c.kwargs['media_id'] for c in calls['returned'].call_args_list], [A, B])
        self.assertEqual(self.disk()['editions'][KEY]['media_id'], A)
        self.assertTrue(any(f'returned extra loan' in l and B in l for l in calls['out'].edition_lines()))

    def test_shelf_several_loans_prefer_the_pinned_edition(self):
        self.state['editions'][KEY] = {'media_id': B}
        loans = [{'title': TITLE, 'author': AUTHOR, 'title_id': A, 'index': 0},
                 {'title': TITLE, 'author': AUTHOR, 'title_id': B, 'index': 1}]
        calls = self.run_book(loans=loans)
        self.assertEqual(calls['download'].call_args.kwargs['media_id'], B)
        self.assertEqual([c.kwargs['media_id'] for c in calls['returned'].call_args_list], [B, A])

    def test_shelf_several_loans_are_kept_until_the_download_verifies(self):
        loans = [{'title': TITLE, 'author': AUTHOR, 'title_id': A, 'index': 0},
                 {'title': TITLE, 'author': AUTHOR, 'title_id': B, 'index': 1}]
        calls = self.run_book(loans=loans, download_ok=False)
        calls['returned'].assert_not_called()

    def test_shelf_loans_without_ids_are_an_error(self):
        loans = [{'title': TITLE, 'author': AUTHOR, 'index': 0}, {'title': TITLE, 'author': AUTHOR, 'index': 1}]
        calls = self.run_book(loans=loans)
        calls['download'].assert_not_called()
        self.assertIn('could not be told apart', self.state['errors'][KEY]['detail'])

    def test_single_loan_with_tracked_holds_cancels_the_others(self):
        self.track(**{A: 'held', B: 'held'})
        loans = [{'title': TITLE, 'author': AUTHOR, 'title_id': B, 'index': 0}]
        holds = [{'title': TITLE, 'author': AUTHOR, 'title_id': A, 'ready': False, 'index': 0}]
        calls = self.run_book(loans=loans, holds=holds)
        self.assertEqual([c.kwargs['media_id'] for c in calls['cancel'].call_args_list], [A])
        self.assertEqual(self.state['editions'][KEY]['media_id'], B)


class FakeTiles:
    def __init__(self):
        self.picked = []

    def nth(self, index):
        self.picked.append(index)
        return f'hold-tile-{index}'


class TestCancelHold(unittest.TestCase):
    def run_cancel(self, before, after, media_id=None, clicks=('a[href*="/cancel-hold"]',), page_clicks=None):
        tiles = FakeTiles()
        entries = [list(before), list(after)]
        clicked = []

        def click(scope, selectors):
            allowed = clicks if isinstance(scope, str) or page_clicks is None else page_clicks
            for selector in selectors:
                if selector in allowed:
                    clicked.append((scope, selector))
                    return selector
            return None

        page = MagicMock()
        with Printed(), patch('libby_download.navigate_to_shelf', return_value=True), \
                patch('libby_download._hold_entries', side_effect=lambda p: entries.pop(0) if entries else []), \
                patch('libby_download.audiobook_hold_tiles', return_value=tiles), \
                patch('libby_download._click_first_visible_selector', side_effect=click), \
                patch('libby_download.save_snapshot'), patch('libby_download.time.sleep'),                 patch.object(ld, 'PLAYWRIGHT_TIMEOUT_MS', 1):
            ok = ld.cancel_audiobook_hold(page, TITLE, AUTHOR, media_id=media_id)
        return ok, tiles, clicked

    HOLDS = [{'title': TITLE, 'author': AUTHOR, 'index': 0, 'title_id': A},
             {'title': TITLE, 'author': AUTHOR, 'index': 1, 'title_id': B}]

    def test_cancels_only_the_named_edition(self):
        ok, tiles, clicked = self.run_cancel(self.HOLDS, self.HOLDS[:1], media_id=B)
        self.assertTrue(ok)
        self.assertEqual(tiles.picked, [1])
        self.assertEqual(clicked[0], ('hold-tile-1', 'a[href*="/cancel-hold"]'))

    def test_hold_already_gone_is_fine(self):
        ok, tiles, clicked = self.run_cancel(self.HOLDS[:1], [], media_id=B)
        self.assertTrue(ok)
        self.assertEqual(clicked, [])

    def test_two_matches_without_an_id_are_left_alone(self):
        ok, _t, clicked = self.run_cancel(self.HOLDS, self.HOLDS)
        self.assertFalse(ok)
        self.assertEqual(clicked, [])

    def test_still_on_the_shelf_is_a_failure(self):
        ok, _t, _c = self.run_cancel(self.HOLDS, self.HOLDS, media_id=B)
        self.assertFalse(ok)

    def test_no_cancel_control_is_a_failure(self):
        ok, _t, _c = self.run_cancel(self.HOLDS, self.HOLDS[:1], media_id=B, clicks=())
        self.assertFalse(ok)

    def test_cancel_through_the_manage_hold_menu(self):
        ok, _t, clicked = self.run_cancel(self.HOLDS, self.HOLDS[1:], media_id=A,
                                          clicks=('button:has-text("Manage Hold")',),
                                          page_clicks=('button:has-text("Cancel Hold")',))
        self.assertTrue(ok)
        self.assertEqual(clicked[0], ('hold-tile-0', 'button:has-text("Manage Hold")'))
        self.assertEqual(clicked[1][1], 'button:has-text("Cancel Hold")')


class TestReturnByEdition(unittest.TestCase):
    def test_return_picks_the_edition_tile(self):
        loans = [{'title': TITLE, 'author': AUTHOR, 'index': 0, 'title_id': A},
                 {'title': TITLE, 'author': AUTHOR, 'index': 1, 'title_id': B}]
        tiles = FakeTiles()
        with Printed(), patch('libby_download.navigate_to_shelf', return_value=True), \
                patch('libby_download._loan_entries', side_effect=[loans, loans[:1]]), \
                patch('libby_download.audiobook_loan_tiles', return_value=tiles), \
                patch('libby_download._click_first_visible_selector', return_value='x'), \
                patch('libby_download._confirm_circ_action'), \
                patch('libby_download.collect_title_action_labels', return_value=([], '')), \
                patch('libby_download.save_snapshot'), patch('libby_download.time.sleep'), \
                patch.object(ld, 'PLAYWRIGHT_TIMEOUT_MS', 1):
            self.assertTrue(ld.return_audiobook_loan(MagicMock(), TITLE, AUTHOR, media_id=B))
        self.assertEqual(tiles.picked, [1])

    def test_shelf_rows_by_id(self):
        rows = [{'title': TITLE, 'author': AUTHOR, 'title_id': A}, {'title': TITLE, 'author': AUTHOR, 'title_id': B}]
        self.assertEqual(ld._matching_shelf_rows(rows, TITLE, AUTHOR, B), [rows[1]])
        self.assertEqual(ld._matching_shelf_rows(rows, TITLE, AUTHOR, C), [])
        self.assertEqual(len(ld._matching_shelf_rows(rows, TITLE, AUTHOR)), 2)
        no_ids = [{'title': TITLE, 'author': AUTHOR}]
        self.assertEqual(ld._matching_shelf_rows(no_ids, TITLE, AUTHOR, B), no_ids)


class TestCliRecordMerge(unittest.TestCase):
    def test_cli_completion_survives_a_running_pass_save(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'state.json')
            save_sync_state(empty_sync_state(), path)
            pass_state = load_sync_state(path)          # the loop's in-memory copy
            record_cli_download(TITLE, AUTHOR, {'path': '/books/x', 'parts': 7}, A, True,
                                   state_path=path, now='2026-12-13T21:00:00Z')
            pass_state['completed']['dune|herbert'] = {'verified': True, 'updated_at': '2026-12-13T21:01:00Z'}
            save_sync_state(pass_state, path)
            data = read_json(path)
            self.assertTrue(data['completed'][KEY]['cli'])
            self.assertEqual(data['completed'][KEY]['media_id'], A)
            self.assertEqual(data['editions'][KEY]['media_id'], A)
            self.assertIn('dune|herbert', data['completed'])
            self.assertIn(KEY, pass_state['completed'])  # and the pass now skips it

    def test_newer_pass_record_wins(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'state.json')
            record_cli_download(TITLE, AUTHOR, {}, A, False, state_path=path, now='2026-12-13T21:00:00Z')
            state = load_sync_state(path)
            state['completed'][KEY] = dict(state['completed'][KEY], returned=True, updated_at='2026-12-13T22:00:00Z')
            save_sync_state(state, path)
            self.assertTrue(read_json(path)['completed'][KEY]['returned'])


CFG = {'LIBRARY_CARD_NUMBER': '29999012345678', 'LIBBY_PASSWORD': '4321', 'LIBRARY': 'Boston Public Library',
       '_DOWNLOAD_DIR': '/tmp/books', 'LIBRARY_SEARCH_RESULT_INDEX': 0, 'LIBRARY_CARD_USAGE_OPTION_INDEX': 0}
EDITIONS = [
    {'title': TITLE, 'author': AUTHOR, 'format': 'audiobook', 'index': 0, 'title_id': A,
     'narrators': ['Simon Jones'], 'publisher': 'Simon & Schuster Audio'},
    {'title': TITLE, 'author': AUTHOR, 'format': 'audiobook', 'index': 1, 'title_id': B,
     'narrators': ['James Langton'], 'publisher': 'Recorded Books, Inc.'},
]


class TestCliHelpers(unittest.TestCase):
    def test_format_line(self):
        line = ld.format_edition_line(1, EDITIONS[0])
        self.assertEqual(line, '1. The Unwanteds — Lisa McMann — audiobook — narrated by Simon Jones — '
                               'Simon & Schuster Audio — OverDrive 534859')

    def test_parse_thunder_details(self):
        item = {'title': TITLE, 'firstCreatorName': AUTHOR, 'isAvailable': False,
                'creators': [{'role': 'Author', 'name': AUTHOR}, {'role': 'Narrator', 'name': 'Simon Jones'}],
                'publisher': {'id': '1', 'name': 'Simon & Schuster Audio'}}
        details = ld.parse_edition_details(item)
        self.assertEqual(details['narrators'], ['Simon Jones'])
        self.assertEqual(details['publisher'], 'Simon & Schuster Audio')
        self.assertFalse(details['available'])
        got = ld.fetch_edition_details('bpl', A, get=lambda url: (200, item))
        self.assertEqual(got['narrators'], ['Simon Jones'])
        self.assertEqual(ld.fetch_edition_details('bpl', A, get=lambda url: (404, None)), {})

    def test_choose(self):
        self.assertEqual(ld.choose_edition(EDITIONS, pick=2)['title_id'], B)
        self.assertEqual(ld.choose_edition(EDITIONS, media_id=A)['title_id'], A)
        self.assertEqual(ld.choose_edition(EDITIONS, input_fn=lambda prompt: '1')['title_id'], A)
        for kwargs in ({'pick': 3}, {'pick': 0}, {'media_id': C}, {'input_fn': lambda p: 'x'}):
            with self.assertRaises(ValueError):
                ld.choose_edition(EDITIONS, **kwargs)

        def eof(prompt):
            raise EOFError
        with self.assertRaises(ValueError):
            ld.choose_edition(EDITIONS, input_fn=eof)

    def test_find_loan(self):
        loans = [{'title': TITLE, 'author': AUTHOR, 'title_id': B, 'index': 0}]
        self.assertEqual(ld.find_loan_for_edition(loans, B, TITLE, AUTHOR)['index'], 0)
        self.assertIsNone(ld.find_loan_for_edition(loans, A, TITLE, AUTHOR))
        no_ids = [{'title': TITLE, 'author': AUTHOR, 'index': 3}]
        self.assertEqual(ld.find_loan_for_edition(no_ids, A, TITLE, AUTHOR)['index'], 3)
        self.assertIsNone(ld.find_loan_for_edition([], A, TITLE, AUTHOR))

    def test_list_editions_reads_search_and_details(self):
        rows = [{'title': TITLE, 'author': AUTHOR, 'format': 'audiobook', 'index': 0, 'title_id': A},
                {'title': TITLE, 'author': AUTHOR, 'format': 'audiobook', 'index': 1, 'title_id': B},
                {'title': TITLE, 'author': AUTHOR, 'format': 'ebook', 'index': 2, 'title_id': '1'}]
        details = {A: {'narrators': ['Simon Jones'], 'publisher': 'S&S'}, B: {'narrators': ['James Langton']}}
        with patch('libby_download._run_one_search', return_value=('results', False)), \
                patch('libby_download.collect_libby_search_entries', return_value=rows), \
                patch('libby_download.current_library_key', return_value='bpl'), \
                patch('libby_download.fetch_edition_details', side_effect=lambda k, m: details.get(m, {})):
            editions, query = ld.list_audiobook_editions(object(), TITLE, AUTHOR)
        self.assertEqual([e['title_id'] for e in editions], [A, B])
        self.assertEqual(editions[1]['narrators'], ['James Langton'])
        self.assertEqual(query, 'The Unwanteds Lisa McMann')

    def test_masked_stream_hides_card_and_pin_but_not_ids(self):
        out = io.StringIO()
        stream = ld._SecretMaskStream(out, CFG['LIBRARY_CARD_NUMBER'], '4321')
        stream.write('card 29999012345678 pin 4321 id 543215 ok\n')
        text = out.getvalue()
        self.assertNotIn('29999012345678', text)
        self.assertNotIn(' 4321 ', text)
        self.assertIn('543215', text)


class TestRunCli(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, 'state.json')
        self.closed = []

    def factory(self):
        return MagicMock(), lambda: self.closed.append(True)

    def run_cli(self, loans=(), **kwargs):
        with Printed() as out, patch.object(ld, 'config', {}), \
                patch('libby_download.load_config', return_value=dict(CFG)), \
                patch('libby_download.list_audiobook_editions', return_value=(list(EDITIONS), 'q')), \
                patch('libby_download.navigate_to_shelf', return_value=True) as shelf, \
                patch('libby_download._loan_entries', return_value=list(loans)), \
                patch('libby_download.return_audiobook_loan', return_value=True) as returned, \
                patch('libby_sync.download_loan_for_sync', return_value={
                    'ok': True, 'path': '/tmp/books/x', 'parts': 7, 'title': TITLE, 'author': AUTHOR}) as download:
            code = ld.run_cli(TITLE, AUTHOR, state_path=self.path, browser_factory=self.factory, **kwargs)
        return code, out, shelf, download, returned

    def test_list_only_lists_and_touches_nothing(self):
        code, out, shelf, download, returned = self.run_cli(list_only=True)
        self.assertEqual(code, 0)
        text = '\n'.join(out.lines)
        self.assertIn('OverDrive 534859', text)
        self.assertIn('narrated by James Langton', text)
        shelf.assert_not_called()
        download.assert_not_called()
        returned.assert_not_called()
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(self.closed, [True])

    def test_refuses_an_edition_that_is_not_on_loan(self):
        loans = [{'title': TITLE, 'author': AUTHOR, 'title_id': A, 'index': 0}]
        code, out, _s, download, returned = self.run_cli(loans=loans, pick=2)
        self.assertEqual(code, 3)
        self.assertTrue(any('not on your loans shelf' in l and 'Nothing was borrowed' in l for l in out.lines))
        download.assert_not_called()
        returned.assert_not_called()
        self.assertFalse(os.path.exists(self.path))

    def test_pick_downloads_returns_and_records(self):
        loans = [{'title': TITLE, 'author': AUTHOR, 'title_id': B, 'index': 0}]
        code, out, _s, download, returned = self.run_cli(loans=loans, pick=2)
        self.assertEqual(code, 0)
        self.assertEqual(download.call_args.kwargs['media_id'], B)
        self.assertEqual(returned.call_args.kwargs['media_id'], B)
        data = read_json(self.path)
        self.assertEqual(data['editions'][KEY]['media_id'], B)
        self.assertEqual(data['editions'][KEY]['note'], 'CLI pick')
        self.assertTrue(data['completed'][KEY]['cli'])
        self.assertTrue(any(l.startswith('[edition] CLI choice') for l in out.lines))

    def test_media_id_and_prompt(self):
        loans = [{'title': TITLE, 'author': AUTHOR, 'title_id': A, 'index': 0}]
        code, *_ = self.run_cli(loans=loans, media_id=A)
        self.assertEqual(code, 0)
        code, *_ = self.run_cli(loans=loans, input_fn=lambda prompt: '1')
        self.assertEqual(code, 0)
        code, *_ = self.run_cli(loans=loans, media_id=C)
        self.assertEqual(code, 2)

    def test_unverified_download_keeps_the_loan(self):
        loans = [{'title': TITLE, 'author': AUTHOR, 'title_id': A, 'index': 0}]
        with Printed(), patch.object(ld, 'config', {}), \
                patch('libby_download.load_config', return_value=dict(CFG)), \
                patch('libby_download.list_audiobook_editions', return_value=(list(EDITIONS), 'q')), \
                patch('libby_download.navigate_to_shelf', return_value=True), \
                patch('libby_download._loan_entries', return_value=loans), \
                patch('libby_download.return_audiobook_loan') as returned, \
                patch('libby_sync.download_loan_for_sync', return_value={'ok': False, 'detail': 'missing parts'}):
            code = ld.run_cli(TITLE, AUTHOR, pick=1, state_path=self.path, browser_factory=self.factory)
        self.assertEqual(code, 1)
        returned.assert_not_called()
        self.assertFalse(os.path.exists(self.path))

    def test_missing_config_does_nothing(self):
        with Printed(), patch.object(ld, 'config', {}), patch('libby_download.load_config', return_value={}):
            self.assertEqual(ld.run_cli(TITLE, AUTHOR, browser_factory=self.factory), 2)
        self.assertEqual(self.closed, [])

    def test_cli_flags(self):
        with Printed(), patch('libby_download.run_cli', return_value=0) as run:
            self.assertEqual(ld.main(['--title', TITLE, '--author', AUTHOR, '--list-only']), 0)
            self.assertTrue(run.call_args.kwargs['list_only'])
            self.assertEqual(ld.main(['--title', TITLE, '--pick', '1', '--media-id', A]), 2)
            self.assertEqual(ld.main(['--title', TITLE, '--sync']), 2)
            ld.main(['--title', TITLE, '--media-id', B, '--display', ':68'])
            self.assertEqual(run.call_args.kwargs['media_id'], B)
            self.assertEqual(run.call_args.kwargs['display'], ':68')

    def test_title_is_rejected_with_sync_list_goodreads_and_edition_commands(self):
        combos = (['--sync'], ['--list-goodreads'], ['--set-edition', TITLE], ['--clear-edition', TITLE])
        with Printed() as out, patch('libby_download.run_cli', return_value=0) as run, patch('libby_download.cmd_interactive', return_value=0) as menu:
            for combo in combos:
                self.assertEqual(ld.main(['--title', TITLE] + combo), 2, combo)
                self.assertEqual(ld.main(combo + ['--title', TITLE]), 2, combo)
            run.assert_not_called()
            menu.assert_not_called()
        self.assertTrue(any('--title cannot be combined' in l for l in out.lines))

    def test_old_manual_flag_and_abbreviations_are_not_accepted(self):
        for argv in (['--manual', TITLE], ['--tit', TITLE], ['--titl', TITLE], ['--title=' + TITLE, '--syn']):
            with self.subTest(argv=argv), Printed(), patch('libby_download.run_cli', return_value=0) as run,                     patch('libby_download.cmd_interactive', return_value=0) as menu,                     patch('sys.stderr'):
                with self.assertRaises(SystemExit) as caught:
                    ld.main(argv)
                self.assertEqual(caught.exception.code, 2)
                run.assert_not_called()
                menu.assert_not_called()

    def test_cli_mode_flags_still_work_with_title(self):
        with Printed(), patch('libby_download.run_cli', return_value=0) as run:
            argv = ['--title', TITLE, '--author', AUTHOR, '--pick', '2', '--list-only',
                    '--private-display', '--headless', '--display', ':68']
            self.assertEqual(ld.main(argv), 0)
            kw = run.call_args
            self.assertEqual(kw.args[0], TITLE)
            self.assertEqual((kw.kwargs['author'], kw.kwargs['pick'], kw.kwargs['list_only']), (AUTHOR, 2, True))
            self.assertEqual((kw.kwargs['private_display'], kw.kwargs['headless'], kw.kwargs['display']),
                             (True, True, ':68'))
            self.assertEqual(ld.main(['--title', TITLE, '--media-id', B]), 0)
            self.assertEqual(run.call_args.kwargs['media_id'], B)


if __name__ == '__main__':
    unittest.main()
