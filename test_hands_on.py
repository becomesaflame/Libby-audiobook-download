"""Hands-on safety: per-book claims, screen choice, logs, and screenshot folders."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import libby_download as ld
import test_support
import libby_sync
from libby_sync import _sync_one_book

test_support.isolate_claims()

TITLE, AUTHOR = 'The Unwanteds', 'Lisa McMann'
A, B = '534859', '2038255'
CFG = {'LIBRARY_CARD_NUMBER': '29999012345678', 'LIBBY_PASSWORD': '4321', 'LIBRARY': 'Boston Public Library',
       '_DOWNLOAD_DIR': '/tmp/books', 'LIBRARY_SEARCH_RESULT_INDEX': 0, 'LIBRARY_CARD_USAGE_OPTION_INDEX': 0}


class Printed:
    def __enter__(self):
        self._patch = patch('builtins.print', side_effect=self._print)
        self.lines = []
        self._patch.start()
        return self

    def _print(self, *args, **kwargs):
        self.lines.append(' '.join(str(a) for a in args))

    def __exit__(self, *exc):
        self._patch.stop()

    def text(self):
        return '\n'.join(self.lines)


def read_json(path):
    with open(path) as handle:
        return json.load(handle)


class ClaimCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = os.path.join(self._tmp.name, 'locks')
        patcher = patch.object(ld, 'CLAIMS_DIR', self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def files(self):
        return sorted(n for n in os.listdir(self.dir) if n.endswith('.claim')) if os.path.isdir(self.dir) else []

    def dead_pid(self):
        proc = subprocess.Popen([sys.executable, '-c', 'pass'])
        proc.wait()
        return proc.pid

    def plant(self, owner='cli', title=TITLE, author=AUTHOR, media_ids=(), pid=None, age=0, name='planted'):
        data = ld._build_claim(owner, title, author, media_ids)
        data['pid'] = pid if pid is not None else os.getpid()
        data['started_ts'] -= age
        os.makedirs(self.dir, exist_ok=True)
        path = os.path.join(self.dir, f'{owner}-{name}.claim')
        with open(path, 'w') as handle:
            json.dump(data, handle)
        return path


class TestClaims(ClaimCase):
    def test_claim_and_release(self):
        claim = ld.acquire_book_claim('cli', TITLE, AUTHOR, media_ids=[A])
        self.assertEqual(len(self.files()), 1)
        data = read_json(claim.path)
        self.assertEqual((data['owner'], data['pid'], data['key']), ('cli', os.getpid(), 'the unwanteds|mcmann'))
        self.assertEqual(data['media_ids'], [A])
        self.assertIn('started', data)
        claim.release()
        claim.release()  # twice is fine
        self.assertEqual(self.files(), [])

    def test_context_manager_releases_on_error(self):
        with self.assertRaises(RuntimeError):
            with ld.acquire_book_claim('interactive', TITLE, AUTHOR):
                raise RuntimeError('boom')
        self.assertEqual(self.files(), [])

    def test_second_claim_on_the_same_book_is_busy(self):
        with ld.acquire_book_claim('sync', TITLE, AUTHOR):
            with self.assertRaises(ld.BookClaimBusy) as ctx:
                ld.acquire_book_claim('cli', TITLE, 'McMann, Lisa')
        self.assertIn('the sync loop', str(ctx.exception))
        self.assertIn(str(os.getpid()), str(ctx.exception))

    def test_other_books_do_not_collide(self):
        with ld.acquire_book_claim('sync', 'Dune', 'Frank Herbert'):
            claim = ld.acquire_book_claim('cli', TITLE, AUTHOR)
            claim.release()

    def test_stale_claim_with_a_dead_pid_is_ignored_and_removed(self):
        path = self.plant(pid=self.dead_pid())
        claim = ld.acquire_book_claim('sync', TITLE, AUTHOR)
        self.assertFalse(os.path.exists(path))
        claim.release()

    def test_very_old_claim_is_ignored_even_if_the_pid_lives(self):
        path = self.plant(age=ld.CLAIM_MAX_AGE_S + 60)
        ld.acquire_book_claim('sync', TITLE, AUTHOR).release()
        self.assertFalse(os.path.exists(path))

    def test_corrupt_claim_file_is_removed(self):
        os.makedirs(self.dir)
        path = os.path.join(self.dir, 'x.claim')
        with open(path, 'w') as handle:
            handle.write('{not json')
        self.assertEqual(ld.live_claims(), [])
        self.assertFalse(os.path.exists(path))

    def test_pid_checks(self):
        self.assertTrue(ld._pid_alive(os.getpid()))
        self.assertFalse(ld._pid_alive(self.dead_pid()))
        self.assertFalse(ld._pid_alive(10 ** 12))
        self.assertFalse(ld._pid_alive('x'))

    def test_overlap_rules(self):
        make = lambda t, a='', ids=(): ld._build_claim('x', t, a, ids)
        self.assertTrue(ld.claims_overlap(make(TITLE, AUTHOR), make(TITLE, 'McMann, Lisa')))
        self.assertTrue(ld.claims_overlap(make('A', '', [A]), make('Other title', '', [A])))          # same media id
        self.assertTrue(ld.claims_overlap(make('The Unwanteds: Book 1', 'Lisa McMann'), make(TITLE, AUTHOR)))
        self.assertTrue(ld.claims_overlap(make(TITLE), make('the unwanteds!', AUTHOR)))              # no author: equal title
        self.assertFalse(ld.claims_overlap(make('The Unwanteds: Book 1'), make(TITLE)))              # no author: not enough
        self.assertFalse(ld.claims_overlap(make('Dune', 'Frank Herbert'), make('Dune', 'Someone Else')))
        self.assertFalse(ld.claims_overlap(make(TITLE, AUTHOR, [A]), make(TITLE + ' II', 'Other Person', [B])))

    def test_update_publishes_shelf_titles_and_ids(self):
        mine = ld.acquire_book_claim('sync', 'Goodreads Name', AUTHOR)
        mine.update([{'title': 'Shelf Name', 'author': AUTHOR}], [A])
        with self.assertRaises(ld.BookClaimBusy):
            ld.acquire_book_claim('cli', 'Shelf Name', AUTHOR)
        with self.assertRaises(ld.BookClaimBusy):
            ld.acquire_book_claim('cli', 'Unrelated', '', media_ids=[A])
        mine.release()

    def test_check_others_ignores_its_own_claim(self):
        mine = ld.acquire_book_claim('sync', TITLE, AUTHOR)
        mine.check_others(TITLE, AUTHOR)
        other = self.plant(owner='cli', title='Elsewhere', author='Someone', media_ids=[B], name='o')
        mine.check_others(TITLE, AUTHOR, [A])
        with self.assertRaises(ld.BookClaimBusy):
            mine.check_others(TITLE, AUTHOR, [B])
        mine.release()
        self.assertTrue(os.path.exists(other))

    def test_busy_message_for_hands_on_modes(self):
        with ld.acquire_book_claim('sync', TITLE, AUTHOR):
            claim, message = ld.claim_book_for_hands_on('interactive', TITLE, AUTHOR)
        self.assertIsNone(claim)
        self.assertIn("Not touching 'The Unwanteds'", message)
        self.assertIn('the sync loop', message)
        self.assertIn('Nothing was downloaded', message)


def summary():
    return {'skip_done': 0, 'waiting': 0, 'placed': 0, 'downloaded': 0, 'returned': 0,
            'not_owned': 0, 'deferred': 0, 'claimed': 0, 'failed': 0}


class TestLoopClaims(ClaimCase):
    def setUp(self):
        super().setUp()
        self.state_path = os.path.join(self._tmp.name, 'state.json')
        self.state = libby_sync.empty_sync_state()
        ld.set_book_editions(self.state['editions'])
        self.addCleanup(ld.set_book_editions, {})

    def run_book(self, loans=(), holds=(), place_side_effect=None, place_result=None):
        self.summary = summary()
        download = {'ok': True, 'path': '/x', 'detail': '2 parts', 'parts': 2, 'title': TITLE, 'author': AUTHOR}
        with Printed() as out, \
                patch('libby_sync.navigate_to_shelf', return_value=True), \
                patch('libby_sync._loan_entries', return_value=list(loans)), \
                patch('libby_sync._collect_hold_entries', return_value=list(holds)), \
                patch('libby_sync.count_shelf_loans', return_value=2), \
                patch('libby_sync.shelf_hold_counts', return_value=(3, 15)), \
                patch('libby_sync.place_audiobook_hold', return_value=place_result,
                      side_effect=place_side_effect) as place, \
                patch('libby_sync.download_loan_for_sync', return_value=download) as dl, \
                patch('libby_sync.return_audiobook_loan', return_value=True) as ret, \
                patch('libby_sync.borrow_audiobook_hold', return_value=True) as borrow, \
                patch('libby_sync.cancel_audiobook_hold', return_value=True) as cancel, \
                patch('libby_sync.verify_book_parts', return_value=(True, '2 parts')):
            _sync_one_book(object(), TITLE, AUTHOR, self.state, self.state_path, self.summary)
        self.calls = dict(place=place, download=dl, returned=ret, borrow=borrow, cancel=cancel)
        return out

    def assert_untouched(self):
        for name, mock in self.calls.items():
            mock.assert_not_called()
        self.assertFalse(os.path.exists(self.state_path))

    def test_loop_skips_a_book_a_hand_mode_is_downloading(self):
        self.plant(owner='cli', media_ids=[A])
        loans = [{'title': TITLE, 'author': AUTHOR, 'title_id': A, 'index': 0}]
        out = self.run_book(loans=loans)
        self.assert_untouched()
        self.assertEqual(self.summary['claimed'], 1)
        self.assertIn("[claim] skipping 'The Unwanteds'", out.text())
        self.assertIn('CLI mode', out.text())
        self.assertEqual(self.files(), ['cli-planted.claim'])   # the loop took no claim of its own

    def test_loop_skips_every_action_for_a_claimed_book(self):
        # no hold, no edition action, no return of extra loans
        self.plant(owner='interactive')
        loans = [{'title': TITLE, 'author': AUTHOR, 'title_id': A, 'index': 0},
                 {'title': TITLE, 'author': AUTHOR, 'title_id': B, 'index': 1}]
        self.run_book(loans=loans)
        self.assert_untouched()
        holds = [{'title': TITLE, 'author': AUTHOR, 'title_id': A, 'ready': True, 'index': 0},
                 {'title': TITLE, 'author': AUTHOR, 'title_id': B, 'ready': False, 'index': 1}]
        self.state['edition_holds'][TITLE.lower().replace(' ', ' ') + '|mcmann'] = {
            'editions': {A: {'status': 'held'}, B: {'status': 'held'}}}
        self.run_book(holds=holds)
        self.assert_untouched()
        self.run_book()
        self.assert_untouched()

    def test_loop_skips_when_the_shelf_names_the_book_differently(self):
        self.plant(owner='cli', title='A Completely Different Title', author='Nobody', media_ids=[A])
        loans = [{'title': TITLE, 'author': AUTHOR, 'title_id': A, 'index': 0}]
        out = self.run_book(loans=loans)
        self.assert_untouched()
        self.assertIn('[claim] skipping', out.text())

    def test_loop_skips_when_the_hand_claim_uses_the_shelf_title(self):
        self.plant(owner='interactive', title=TITLE + ': Book 1', author=AUTHOR)
        self.run_book(loans=[{'title': TITLE, 'author': AUTHOR, 'index': 0}])
        self.assert_untouched()

    def test_loop_works_normally_without_a_claim(self):
        loans = [{'title': TITLE, 'author': AUTHOR, 'title_id': A, 'index': 0}]
        self.run_book(loans=loans)
        self.calls['download'].assert_called_once()
        self.assertEqual(self.summary['claimed'], 0)
        self.assertEqual(self.files(), [])

    def test_loop_ignores_a_stale_hand_claim(self):
        self.plant(owner='cli', pid=self.dead_pid())
        self.run_book(loans=[{'title': TITLE, 'author': AUTHOR, 'title_id': A, 'index': 0}])
        self.calls['download'].assert_called_once()

    def test_hand_modes_are_refused_while_the_loop_works_on_the_book(self):
        seen = {}

        def place(page, title, author='', allow_borrow=True, hold_guard=None):
            seen['claims'] = [d['owner'] for _p, d in ld.live_claims()]
            seen['cli'] = ld.claim_book_for_hands_on('cli', TITLE, 'McMann, Lisa', media_ids=[A])
            seen['interactive'] = ld.claim_book_for_hands_on('interactive', TITLE + ': Book 1', AUTHOR)
            return {'status': ld.HOLD_PLACED, 'title': TITLE, 'author': AUTHOR}

        self.run_book(place_side_effect=place)
        self.assertEqual(seen['claims'], ['sync'])
        for mode in ('cli', 'interactive'):
            claim, message = seen[mode]
            self.assertIsNone(claim)
            self.assertIn('the sync loop', message)
        self.assertEqual(self.files(), [])        # released when the book is done

    def test_loop_publishes_shelf_titles_on_its_claim(self):
        seen = {}

        def place(page, title, author='', allow_borrow=True, hold_guard=None):
            seen['claim'] = [d for _p, d in ld.live_claims()][0]
            return {'status': ld.HOLD_PLACED, 'title': TITLE, 'author': AUTHOR}

        holds = [{'title': TITLE + ' (Unabridged)', 'author': AUTHOR, 'title_id': A, 'ready': False, 'index': 0}]
        # the shelf already lists this book (as a waiting hold), so no search; use the download path instead
        loans = [{'title': TITLE + ' (Unabridged)', 'author': AUTHOR, 'title_id': A, 'index': 0}]

        def download(*args, **kwargs):
            seen['claim'] = [d for _p, d in ld.live_claims()][0]
            return {'ok': True, 'path': '/x', 'detail': '2 parts', 'parts': 2, 'title': TITLE, 'author': AUTHOR}

        with patch('libby_sync.download_loan_for_sync', side_effect=download):
            self.summary = summary()
            with Printed(), patch('libby_sync.navigate_to_shelf', return_value=True), \
                    patch('libby_sync._loan_entries', return_value=loans), \
                    patch('libby_sync._collect_hold_entries', return_value=[]), \
                    patch('libby_sync.return_audiobook_loan', return_value=True), \
                    patch('libby_sync.verify_book_parts', return_value=(True, 'ok')):
                _sync_one_book(object(), TITLE, AUTHOR, self.state, self.state_path, self.summary)
        self.assertIn(A, seen['claim']['media_ids'])
        self.assertIn(TITLE + ' (Unabridged)', [n['title'] for n in seen['claim']['names']])

    def test_claim_is_released_when_the_book_raises(self):
        with patch('libby_sync.navigate_to_shelf', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                _sync_one_book(object(), TITLE, AUTHOR, self.state, self.state_path, summary())
        self.assertEqual(self.files(), [])


class TestHandModeRefuses(ClaimCase):
    EDITIONS = [
        {'title': TITLE, 'author': AUTHOR, 'format': 'audiobook', 'index': 0, 'title_id': A},
        {'title': TITLE, 'author': AUTHOR, 'format': 'audiobook', 'index': 1, 'title_id': B},
    ]

    def run_cli(self, loans, list_only=False, pick=1, download_side_effect=None):
        closed = []
        state_path = os.path.join(self._tmp.name, 'state.json')
        with Printed() as out, patch.object(ld, 'config', {}), \
                patch('libby_download.load_config', return_value=dict(CFG)), \
                patch('libby_download.list_audiobook_editions', return_value=(list(self.EDITIONS), 'q')), \
                patch('libby_download.navigate_to_shelf', return_value=True), \
                patch('libby_download._loan_entries', return_value=list(loans)), \
                patch('libby_download.return_audiobook_loan', return_value=True) as returned, \
                patch('libby_sync.download_loan_for_sync', side_effect=download_side_effect or (
                    lambda *a, **k: {'ok': True, 'path': '/tmp/b', 'parts': 2, 'title': TITLE, 'author': AUTHOR})) as dl:
            code = ld.run_cli(TITLE, AUTHOR, pick=pick, list_only=list_only, state_path=state_path,
                                 browser_factory=lambda: (MagicMock(), lambda: closed.append(1)))
        return code, out, dl, returned, closed

    LOANS = [{'title': TITLE, 'author': AUTHOR, 'title_id': A, 'index': 0}]

    def test_cli_refuses_while_the_loop_holds_the_book(self):
        loop = ld.acquire_book_claim('sync', TITLE, AUTHOR)
        code, out, dl, returned, closed = self.run_cli(self.LOANS)
        loop.release()
        self.assertEqual(code, ld.CLAIM_BUSY_EXIT)
        self.assertIn("Not touching 'The Unwanteds'", out.text())
        self.assertIn('the sync loop', out.text())
        dl.assert_not_called()
        returned.assert_not_called()
        self.assertEqual(closed, [1])
        self.assertFalse(os.path.exists(os.path.join(self._tmp.name, 'state.json')))

    def test_cli_claims_during_the_download_and_releases_after(self):
        seen = {}

        def download(*args, **kwargs):
            seen['claims'] = [(d['owner'], d['media_ids']) for _p, d in ld.live_claims()]
            with self.assertRaises(ld.BookClaimBusy):
                ld.acquire_book_claim('sync', TITLE, AUTHOR)
            return {'ok': True, 'path': '/tmp/b', 'parts': 2, 'title': TITLE, 'author': AUTHOR}

        code, out, *_ = self.run_cli(self.LOANS, download_side_effect=download)
        self.assertEqual(code, 0)
        self.assertEqual(seen['claims'], [('cli', [A])])
        self.assertEqual(self.files(), [])

    def test_cli_releases_after_a_failed_download(self):
        code, *_ = self.run_cli(self.LOANS, download_side_effect=lambda *a, **k: {'ok': False, 'detail': 'x'})
        self.assertEqual(code, 1)
        self.assertEqual(self.files(), [])

    def test_list_only_takes_no_claim(self):
        with patch('libby_download.acquire_book_claim') as acquire:
            code, *_ = self.run_cli(self.LOANS, list_only=True)
        self.assertEqual(code, 0)
        acquire.assert_not_called()

    def test_not_on_loan_exits_before_claiming(self):
        with patch('libby_download.acquire_book_claim') as acquire:
            code, *_ = self.run_cli(self.LOANS, pick=2)
        self.assertEqual(code, 3)
        acquire.assert_not_called()


class TestDisplayChoice(unittest.TestCase):
    def choose(self, environ=None, reachable=(), wayland=False, **flags):
        return ld.choose_display(
            environ=environ or {}, x_reachable=lambda d: d in reachable,
            wl_reachable=lambda: wayland, free=lambda: ':67', **flags)

    def test_real_screen_when_display_is_reachable(self):
        plan = self.choose({'DISPLAY': ':0'}, reachable=[':0'])
        self.assertEqual((plan.kind, plan.display, plan.visible), ('real', ':0', True))

    def test_private_when_there_is_no_display(self):
        plan = self.choose({})
        self.assertEqual((plan.kind, plan.display, plan.visible), ('private', ':67', False))
        self.assertIn('no DISPLAY', plan.describe())

    def test_private_when_display_is_not_reachable(self):
        plan = self.choose({'DISPLAY': ':6'})
        self.assertEqual(plan.kind, 'private')
        self.assertIn('not reachable', plan.reason)

    def test_the_loops_display_is_never_a_real_screen(self):
        plan = self.choose({'DISPLAY': ':66'}, reachable=[':66'])
        self.assertEqual(plan.kind, 'private')
        self.assertIn("sync loop's screen", plan.reason)
        plan = self.choose({'DISPLAY': ':66.0'}, reachable=[':66.0'])
        self.assertEqual(plan.kind, 'private')
        plan = self.choose({'DISPLAY': ':70', 'LIBBY_LOOP_DISPLAY': ':70'}, reachable=[':70'])
        self.assertEqual(plan.kind, 'private')

    def test_wayland_counts_as_a_screen(self):
        plan = self.choose({'WAYLAND_DISPLAY': 'wayland-0'}, wayland=True)
        self.assertEqual((plan.kind, plan.wayland, plan.visible), ('real', True, True))
        self.assertEqual(plan.launch_args, ['--ozone-platform-hint=auto'])
        self.assertEqual(self.choose({'DISPLAY': ':0'}, reachable=[':0']).launch_args, [])

    def test_x_wins_over_wayland(self):
        plan = self.choose({'DISPLAY': ':0', 'WAYLAND_DISPLAY': 'wayland-0'}, reachable=[':0'], wayland=True)
        self.assertFalse(plan.wayland)

    def test_display_flag(self):
        plan = self.choose({'DISPLAY': ':0'}, reachable=[':5', ':0'], display=':5')
        self.assertEqual((plan.kind, plan.display), ('real', ':5'))
        with self.assertRaises(ValueError):
            self.choose(display=':66', reachable=[':66'])
        with self.assertRaises(ValueError):
            self.choose(display=':5')                       # not reachable
        with self.assertRaises(ValueError):
            self.choose(display='screen')

    def test_private_flag_beats_a_real_screen(self):
        plan = self.choose({'DISPLAY': ':0'}, reachable=[':0'], private=True)
        self.assertEqual((plan.kind, plan.display), ('private', ':67'))

    def test_headless_flag(self):
        plan = self.choose({'DISPLAY': ':0'}, reachable=[':0'], headless=True)
        self.assertEqual((plan.kind, plan.headless, plan.visible), ('headless', True, False))

    def test_only_one_flag(self):
        for flags in ({'display': ':5', 'private': True}, {'private': True, 'headless': True},
                      {'display': ':5', 'headless': True}):
            with self.assertRaises(ValueError):
                self.choose(reachable=[':5'], **flags)

    def test_free_private_display_skips_66_and_used_numbers(self):
        taken = {'/tmp/.X11-unix/X67', '/tmp/.X68-lock'}
        self.assertEqual(ld.free_private_display(exists=lambda p: p in taken), ':69')
        self.assertEqual(ld.free_private_display(exists=lambda p: False), ':67')
        with self.assertRaises(RuntimeError):
            ld.free_private_display(exists=lambda p: True)

    def test_start_private_display_refuses_the_loop_and_busy_displays(self):
        with self.assertRaises(ValueError):
            ld.start_private_display(':66')
        with patch('os.path.exists', return_value=True), self.assertRaises(ValueError):
            ld.start_private_display(':67')
        with self.assertRaises(ValueError):
            ld.start_private_display('x')

    def test_apply_plan_sets_display_and_restores_it(self):
        proc = MagicMock()
        with patch.dict(os.environ, {'DISPLAY': ':6'}), patch('libby_download.start_private_display', return_value=proc):
            handle = ld.apply_display_plan(ld.DisplayPlan('private', ':67', 'test'))
            self.assertEqual(os.environ['DISPLAY'], ':67')
            handle.close()
            self.assertEqual(os.environ['DISPLAY'], ':6')
            proc.terminate.assert_called_once()
            handle = ld.apply_display_plan(ld.DisplayPlan('real', ':0', 'test'))
            self.assertEqual(os.environ['DISPLAY'], ':0')
            handle.close()
            self.assertEqual(os.environ['DISPLAY'], ':6')
            handle = ld.apply_display_plan(ld.DisplayPlan('headless', '', 'test'))
            self.assertEqual(os.environ['DISPLAY'], ':6')
            handle.close()


class TestScreenFlagsInTheCli(unittest.TestCase):
    def test_screen_flags_are_refused_for_automatic_mode(self):
        for flag in (['--private-display'], ['--headless'], ['--display', ':5']):
            with Printed() as out, patch('libby_download.run') as run:
                self.assertEqual(ld.main(['--sync'] + flag), 2)
            run.assert_not_called()
            self.assertIn('Automatic mode stays on its own display', out.text())

    def test_two_screen_flags_are_refused(self):
        with Printed() as out, patch('libby_download.run') as run:
            self.assertEqual(ld.main(['--private-display', '--headless']), 2)
        run.assert_not_called()
        self.assertIn('only one of', out.text())

    def test_interactive_mode_runs_on_the_chosen_screen_with_its_own_artifact_folders(self):
        seen = {}

        def fake_run(**kwargs):
            seen.update(kwargs)
            seen['debug'], seen['snap'] = ld.DEBUG_SCREENSHOT_DIR, ld.SNAPSHOT_DIR
            seen['visible'] = ld._SCREEN_VISIBLE

        plan = ld.DisplayPlan('private', ':67', 'test')
        handle = MagicMock()
        with Printed() as out, patch('libby_download.choose_display', return_value=plan) as choose, \
                patch('libby_download.apply_display_plan', return_value=handle), \
                patch('libby_download.run', side_effect=fake_run):
            code = ld.main(['--private-display', '--audiobooks-root', '/tmp/x'])
        self.assertEqual(code, 0)
        choose.assert_called_once_with(None, True, False)
        self.assertEqual((seen['headless'], seen['audiobooks_root']), (False, '/tmp/x'))
        self.assertEqual((seen['debug'], seen['snap']), (os.path.join('debug', 'interactive'),
                                                         os.path.join('snapshots', 'interactive')))
        self.assertFalse(seen['visible'])
        self.assertIn('option M', out.text())
        self.assertIn('will not be visible', out.text())
        handle.close.assert_called_once()
        self.assertEqual((ld.DEBUG_SCREENSHOT_DIR, ld.SNAPSHOT_DIR), ('debug', 'snapshots'))
        self.assertTrue(ld._SCREEN_VISIBLE)

    def test_interactive_mode_on_a_real_screen_has_no_private_warning(self):
        plan = ld.DisplayPlan('real', ':0', 'DISPLAY=:0')
        with Printed() as out, patch('libby_download.choose_display', return_value=plan), \
                patch('libby_download.apply_display_plan', return_value=MagicMock()), \
                patch('libby_download.run') as run:
            self.assertEqual(ld.main([]), 0)
        self.assertNotIn('option M', out.text())
        self.assertFalse(run.call_args.kwargs['headless'])

    def test_interactive_mode_headless_and_bad_display(self):
        plan = ld.DisplayPlan('headless', '', '--headless')
        with Printed(), patch('libby_download.choose_display', return_value=plan), \
                patch('libby_download.apply_display_plan', return_value=MagicMock()), \
                patch('libby_download.run') as run:
            ld.main(['--headless'])
        self.assertTrue(run.call_args.kwargs['headless'])
        with Printed() as out, patch('libby_download.choose_display', side_effect=ValueError('nope')), \
                patch('libby_download.run') as run:
            self.assertEqual(ld.main(['--display', ':5']), 2)
        run.assert_not_called()
        self.assertIn('nope', out.text())

    def test_pause_for_manual_borrow_warns_on_a_hidden_screen(self):
        for visible, warned in ((False, True), (True, False)):
            ld.set_screen_visible(visible)
            self.addCleanup(ld.set_screen_visible, True)
            with Printed() as out, patch('builtins.input', return_value=''):
                ld.pause_browser_for_manual_borrow()
            self.assertEqual('cannot see it' in out.text(), warned)

    def test_cli_mode_uses_the_chosen_plan(self):
        plan = ld.DisplayPlan('private', ':67', 'test')
        handle = MagicMock()
        with Printed(), patch.object(ld, 'config', {}), patch('libby_download.load_config', return_value=dict(CFG)), \
                patch('libby_download.choose_display', return_value=plan) as choose, \
                patch('libby_download.apply_display_plan', return_value=handle), \
                patch('libby_download.sync_playwright', side_effect=RuntimeError('no browser here')):
            code = ld.run_cli(TITLE, AUTHOR, list_only=True, private_display=True)
        self.assertEqual(code, 4)
        choose.assert_called_once_with(None, True, False)
        handle.close.assert_called_once()


class TestLogsAndFolders(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        previous = os.getcwd()
        os.chdir(self._tmp.name)
        self.addCleanup(os.chdir, previous)
        with open('libby_config.json', 'w') as handle:
            json.dump(CFG, handle)

    def test_log_targets(self):
        self.assertEqual(ld.log_target_for_argv([]), ('libby_interactive.log', 'a'))
        self.assertEqual(ld.log_target_for_argv(['--audiobooks-root', '/x']), ('libby_interactive.log', 'a'))
        self.assertEqual(ld.log_target_for_argv(['--private-display']), ('libby_interactive.log', 'a'))
        self.assertEqual(ld.log_target_for_argv(['--title', 'T', '--list-only']), (ld.CLI_LOG_FILE, 'a'))
        self.assertEqual(ld.log_target_for_argv(['--title=T']), (ld.CLI_LOG_FILE, 'a'))
        self.assertEqual(ld.CLI_LOG_FILE, 'libby_cli.log')
        self.assertEqual(ld.log_target_for_argv(['--manual', 'T']), ('libby_interactive.log', 'a'))
        self.assertEqual(ld.log_target_for_argv(['--sync', '--recheck-days', '30']), ('libby_run.log', 'w'))
        self.assertIsNone(ld.log_target_for_argv(['--set-edition', 'T', '--media-id', '1']))
        self.assertIsNone(ld.log_target_for_argv(['--clear-edition=T']))

    def test_the_interactive_mode_log_appends_and_leaves_libby_run_log_alone(self):
        with open('libby_run.log', 'w') as handle:
            handle.write('sync output\n')
        for round_number in (1, 2):
            code = ld.run_with_log(ld.INTERACTIVE_LOG_FILE, 'a', lambda: (print(f'round {round_number}'), 0)[1])
            self.assertEqual(code, 0)
        with open('libby_run.log') as handle:
            self.assertEqual(handle.read(), 'sync output\n')
        with open(ld.INTERACTIVE_LOG_FILE) as handle:
            self.assertEqual(handle.read().splitlines(), ['round 1', 'round 2'])

    def test_logs_mask_the_card_and_pin(self):
        def entry():
            print('card 29999012345678 pin 4321 library ok')
            print('debug', CFG['LIBRARY_CARD_NUMBER'], file=sys.stderr)
            ld.log_only('note 29999012345678')
            return 0

        ld.run_with_log(ld.INTERACTIVE_LOG_FILE, 'a', entry)
        with open(ld.INTERACTIVE_LOG_FILE) as handle:
            text = handle.read()
        self.assertNotIn('29999012345678', text)
        self.assertNotIn(' 4321 ', text)
        self.assertIn('****5678', text)
        self.assertIn('library ok', text)

    def test_run_with_log_restores_the_streams_and_clears_the_log_handle(self):
        ld.run_with_log(ld.INTERACTIVE_LOG_FILE, 'a', lambda: 0)
        self.assertIs(sys.stdout, sys.__stdout__)
        self.assertIsNone(ld._log_file)

    def test_artifact_subdir_scopes_and_restores(self):
        self.assertEqual(ld.debug_screenshot_path('a.png'), os.path.join('debug', 'a.png'))
        with ld.artifact_subdir('cli'):
            self.assertEqual(ld.debug_screenshot_path('a.png'), os.path.join('debug', 'cli', 'a.png'))
            self.assertEqual(ld.SNAPSHOT_DIR, os.path.join('snapshots', 'cli'))
        self.assertEqual((ld.DEBUG_SCREENSHOT_DIR, ld.SNAPSHOT_DIR), ('debug', 'snapshots'))
        with self.assertRaises(RuntimeError):
            with ld.artifact_subdir('interactive'):
                raise RuntimeError
        self.assertEqual(ld.DEBUG_SCREENSHOT_DIR, 'debug')

    def test_hands_on_screenshots_land_in_their_own_folders(self):
        env = patch.dict(os.environ, {'LIBBY_DEBUG': '1'})   # screenshots only with LIBBY_DEBUG=1
        env.start()
        self.addCleanup(env.stop)
        page = MagicMock()
        self.addCleanup(setattr, ld, 'config', ld.config)
        ld.config = dict(CFG)
        page.screenshot.side_effect = lambda path, **kw: open(path, 'w').close()
        page.content.return_value = '<html>card 29999012345678</html>'
        page.frames = []
        for name in ('cli', 'interactive'):
            with ld.artifact_subdir(name), patch('libby_download.page_shows_secret', return_value=False):
                ld.save_debug_screenshot(page, '01_initial_load.png')
                ld.save_snapshot(page, 'shelf')
        for name in ('cli', 'interactive'):
            self.assertTrue(os.path.exists(os.path.join('debug', name, '01_initial_load.png')))
            snaps = os.listdir(os.path.join('snapshots', name))
            self.assertTrue(any(n.endswith('.png') for n in snaps) and any(n.endswith('.html') for n in snaps))
        self.assertFalse(os.path.exists(os.path.join('debug', '01_initial_load.png')))   # the loop's folder untouched
        html = [n for n in os.listdir(os.path.join('snapshots', 'cli')) if n.endswith('.html')][0]
        with open(os.path.join('snapshots', 'cli', html)) as handle:
            self.assertNotIn('29999012345678', handle.read())

    def test_cli_mode_scopes_its_screenshots_and_restores_them(self):
        seen = {}

        def factory():
            seen['debug'] = ld.DEBUG_SCREENSHOT_DIR
            raise RuntimeError('stop here')

        with Printed(), patch.object(ld, 'config', {}), patch('libby_download.load_config', return_value=dict(CFG)):
            self.assertEqual(ld.run_cli(TITLE, AUTHOR, browser_factory=factory), 4)
        self.assertEqual(seen['debug'], os.path.join('debug', 'cli'))
        self.assertEqual(ld.DEBUG_SCREENSHOT_DIR, 'debug')


if __name__ == '__main__':
    unittest.main()
