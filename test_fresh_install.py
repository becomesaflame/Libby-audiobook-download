"""Tests for the fresh-install fixes: dry run, --limit, display, browser choice, stop, ensure_env, ignores."""
import contextlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

import libby_download as ld
import libby_ledger as led
import libby_sync as ls

REPO = os.path.dirname(os.path.abspath(__file__))


class Printed:
    def __enter__(self):
        self.buffer = io.StringIO()
        self._redirect = contextlib.redirect_stdout(self.buffer)
        self._redirect.__enter__()
        return self

    def __exit__(self, *exc):
        self._redirect.__exit__(*exc)

    @property
    def text(self):
        return self.buffer.getvalue()


class TestReadOnlyLedger(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, '.libby-downloaded.json')
        self.addCleanup(led.set_read_only, False)

    def test_nothing_is_written_while_read_only(self):
        with led.read_only_mode():
            self.assertTrue(led.is_read_only())
            self.assertEqual(led.record_books(self.path, [dict(title='Dune', author='Frank Herbert', source='automatic')]), [])
            self.assertFalse(led.forget_book(self.path, 'Dune', 'Frank Herbert'))
        self.assertFalse(os.path.exists(self.path))
        self.assertFalse(os.path.exists(self.path + '.lock'))
        self.assertFalse(led.is_read_only())
        led.record_book(self.path, 'Dune', 'Frank Herbert', 'automatic')
        self.assertTrue(os.path.exists(self.path))

    def test_an_outer_read_only_block_is_never_switched_off(self):
        with led.read_only_mode(True):
            with led.read_only_mode(False):
                self.assertTrue(led.is_read_only())
            self.assertTrue(led.is_read_only())
        self.assertFalse(led.is_read_only())

    def test_corrupt_ledger_is_not_moved_in_read_only_mode(self):
        with open(self.path, 'w') as handle:
            handle.write('{not json')
        with led.read_only_mode():
            self.assertEqual(led._read_for_update(self.path), {})
        self.assertTrue(os.path.exists(self.path))

    def test_state_file_is_not_written_while_read_only(self):
        path = os.path.join(self.tmp.name, 'state.json')
        state = ls.empty_sync_state()
        with led.read_only_mode():
            ls.save_sync_state(state, path)
        self.assertFalse(os.path.exists(path))
        ls.save_sync_state(state, path)
        self.assertTrue(os.path.exists(path))


class TestMutatingCallsAreGuarded(unittest.TestCase):
    def test_every_account_changing_function_refuses_during_a_dry_run(self):
        calls = [
            (ld.place_audiobook_hold, (MagicMock(), 'Dune', 'Frank Herbert')),
            (ld.borrow_audiobook_hold, (MagicMock(), MagicMock(), 'Dune')),
            (ld.return_audiobook_loan, (MagicMock(), 'Dune', 'Frank Herbert')),
            (ld.cancel_audiobook_hold, (MagicMock(), 'Dune', 'Frank Herbert')),
            (ls.download_loan_for_sync, (MagicMock(), 'Dune', 'Frank Herbert')),
        ]
        with led.read_only_mode():
            for func, args in calls:
                with self.assertRaises(ld.DryRunViolation, msg=func.__name__):
                    func(*args)

    def test_the_decorator_keeps_the_name_and_passes_calls_through(self):
        @ld.mutates_account('do a thing')
        def thing(value):
            """doc"""
            return value + 1
        self.assertEqual(thing.__name__, 'thing')
        self.assertEqual(thing(1), 2)
        with led.read_only_mode():
            with self.assertRaises(ld.DryRunViolation):
                thing(1)


EDITIONS = [
    {'title': 'Dune', 'author': 'Frank Herbert', 'format': 'audiobook', 'title_id': '111', 'available': True},
    {'title': 'Dune', 'author': 'Frank Herbert', 'format': 'audiobook', 'title_id': '222', 'available': False},
]


class DryRunCase(unittest.TestCase):
    """_sync_one_book_claimed with a fake shelf. Any account-changing call fails the test."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_path = os.path.join(self.tmp.name, 'state.json')
        self.addCleanup(led.set_read_only, False)
        self.forbidden = {}
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        for name in ('place_audiobook_hold', 'borrow_audiobook_hold', 'return_audiobook_loan',
                     'cancel_audiobook_hold', 'download_loan_for_sync', 'download_playing_audiobook'):
            self.forbidden[name] = stack.enter_context(patch.object(ls, name))
        stack.enter_context(patch.object(ls, 'navigate_to_shelf', return_value=True))
        stack.enter_context(patch.object(ls, 'count_shelf_loans', return_value=2))
        self.hold_counts = (3, 15)
        stack.enter_context(patch.object(ls, 'shelf_hold_counts', side_effect=lambda page: self.hold_counts))
        self.loans, self.holds = [], []
        stack.enter_context(patch.object(ls, '_loan_entries', side_effect=lambda page: list(self.loans)))
        stack.enter_context(patch.object(ls, '_collect_hold_entries', side_effect=lambda page: list(self.holds)))
        self.editions = list(EDITIONS)
        stack.enter_context(patch.object(ld, 'list_audiobook_editions',
                                         side_effect=lambda page, t, a='': (list(self.editions), 'q')))
        stack.enter_context(patch.object(ld, 'config', {}))
        stack.enter_context(patch.object(ld, 'BOOK_EDITIONS', {}))

    def run_dry(self, title='Dune', author='Frank Herbert', state=None):
        state = state or ls.empty_sync_state()
        summary = {'skip_done': 0, 'waiting': 0, 'placed': 0, 'downloaded': 0, 'returned': 0, 'not_owned': 0,
                   'deferred': 0, 'claimed': 0, 'skip_history': 0, 'skip_attempts': 0, 'failed': 0}
        with Printed() as out, led.read_only_mode():
            ls._sync_one_book_claimed(MagicMock(), title, author, state, self.state_path, summary)
        for name, mock in self.forbidden.items():
            mock.assert_not_called()
        self.assertFalse(os.path.exists(self.state_path), 'a dry run must not write the state file')
        return out.text, summary, state

    def test_available_book_would_be_borrowed_with_the_edition_pick(self):
        text, summary, _ = self.run_dry()
        self.assertIn('[dry-run] would borrow', text)
        self.assertIn('OverDrive 111', text)
        self.assertIn('[edition] (dry-run)', text)
        self.assertEqual(summary.get('would_borrow'), 1)

    def test_unavailable_book_would_get_a_hold_on_every_edition(self):
        self.editions = [dict(e, available=False) for e in EDITIONS]
        text, summary, _ = self.run_dry()
        self.assertIn('would place 2 hold(s)', text)
        self.assertIn('OverDrive 111, OverDrive 222', text)
        self.assertEqual(summary.get('would_hold'), 1)

    def test_a_pinned_edition_limits_the_pick(self):
        state = ls.empty_sync_state()
        state['editions'][ls.book_sync_key('Dune', 'Frank Herbert')] = {'media_id': '222'}
        with patch.object(ld, 'BOOK_EDITIONS', state['editions']):
            text, summary, _ = self.run_dry(state=state)
        self.assertIn('pinned OverDrive 222', text)
        self.assertIn('would place 1 hold(s)', text)

    def test_loan_slot_reserved_defers_the_borrow(self):
        with patch.object(ls, 'count_shelf_loans', return_value=9):
            text, summary, _ = self.run_dry()
        self.assertIn('would NOT borrow', text)
        self.assertEqual(summary.get('would_defer'), 1)

    def test_hold_slot_reserved_defers_the_hold(self):
        self.editions = [dict(e, available=False) for e in EDITIONS]
        self.hold_counts = (14, 15)
        text, summary, _ = self.run_dry()
        self.assertIn('would NOT place a hold', text)
        self.assertEqual(summary.get('would_defer'), 1)

    def test_not_carried_is_reported_with_the_timer(self):
        self.editions = []
        text, summary, _ = self.run_dry()
        self.assertIn('not carried', text)
        self.assertEqual(summary.get('would_not_carried'), 1)

    def test_finished_book_is_skipped_with_its_reason(self):
        state = ls.empty_sync_state()
        state['completed'][ls.book_sync_key('Dune', 'Frank Herbert')] = {
            'title': 'Dune', 'author': 'Frank Herbert', 'path': '/books/Dune', 'verified': True, 'returned': True}
        text, summary, _ = self.run_dry(state=state)
        self.assertIn('would skip', text)
        self.assertIn('already finished', text)
        self.assertEqual(summary['skip_done'], 1)

    def test_loan_on_the_shelf_would_be_downloaded(self):
        self.loans = [{'title': 'Dune', 'author': 'Frank Herbert', 'title_id': '111', 'index': 0}]
        text, summary, _ = self.run_dry()
        self.assertIn('would download its parts', text)
        self.assertEqual(summary.get('would_download'), 1)

    def test_ready_hold_would_be_borrowed(self):
        self.holds = [{'title': 'Dune', 'author': 'Frank Herbert', 'title_id': '111', 'index': 0,
                       'status': 'Ready to borrow', 'ready': True}]
        text, summary, _ = self.run_dry()
        self.assertIn('would borrow it', text)

    def test_waiting_hold_is_left_alone(self):
        self.holds = [{'title': 'Dune', 'author': 'Frank Herbert', 'title_id': '111', 'index': 0,
                       'status': 'Hold 3 of 5', 'ready': False}]
        text, summary, _ = self.run_dry()
        self.assertIn('would leave the existing hold', text)
        self.assertEqual(summary['waiting'], 1)

    def test_search_failure_is_reported_not_raised(self):
        with patch.object(ld, 'list_audiobook_editions', side_effect=RuntimeError('boom')):
            text, summary, _ = self.run_dry()
        self.assertIn('could not search Libby', text)
        self.assertEqual(summary.get('would_retry'), 1)

    def test_sync_wrapper_turns_read_only_on_and_off(self):
        seen = []
        with patch.object(ls, '_sync_goodreads_to_libby', side_effect=lambda *a, **k: seen.append(led.is_read_only()) or 0):
            self.assertEqual(ls.sync_goodreads_to_libby(MagicMock(), dry_run=True), 0)
            self.assertEqual(ls.sync_goodreads_to_libby(MagicMock()), 0)
        self.assertEqual(seen, [True, False])
        self.assertFalse(led.is_read_only())


class TestLimitAndFlags(unittest.TestCase):
    def test_limit_zero_and_negative_are_errors_not_unlimited(self):
        for value in ('0', '-3'):
            with Printed() as out, patch.object(ld, 'run') as run:
                self.assertEqual(ld.main(['--sync', '--limit', value]), 2)
            run.assert_not_called()
            self.assertIn('--limit must be 1 or more', out.text)

    def test_library_level_limit_zero_is_refused_too(self):
        with Printed() as out:
            self.assertEqual(ls.sync_goodreads_to_libby(MagicMock(), limit=0), 2)
        self.assertIn('--limit must be 1 or more', out.text)

    def test_dry_run_needs_sync(self):
        with Printed() as out, patch.object(ld, 'run') as run:
            self.assertEqual(ld.main(['--dry-run']), 2)
        run.assert_not_called()
        self.assertIn('--dry-run only works with --sync', out.text)

    def test_dry_run_reaches_run(self):
        with patch.object(ld, 'run', return_value=0) as run, patch.object(ls, 'resolve_recheck_days', return_value=30):
            self.assertEqual(ld.main(['--sync', '--dry-run', '--limit', '3']), 0)
        self.assertTrue(run.call_args.kwargs['dry_run'])
        self.assertEqual(run.call_args.kwargs['limit'], 3)
        with patch.object(ld, 'run', return_value=0) as run, patch.object(ls, 'resolve_recheck_days', return_value=30):
            ld.main(['--sync'])
        self.assertFalse(run.call_args.kwargs['dry_run'])

    def test_log_targets(self):
        self.assertIsNone(ld.log_target_for_argv(['--list-goodreads']))
        self.assertIsNone(ld.log_target_for_argv(['--help']))
        self.assertIsNone(ld.log_target_for_argv(['-h']))
        self.assertEqual(ld.log_target_for_argv(['--sync']), (ld.RUN_LOG_FILE, 'w'))
        self.assertEqual(ld.log_target_for_argv(['--sync', '--dry-run']), (ld.DRY_RUN_LOG_FILE, 'w'))
        self.assertEqual(ld.log_target_for_argv(['--title', 'X']), (ld.CLI_LOG_FILE, 'a'))
        self.assertEqual(ld.log_target_for_argv([]), (ld.INTERACTIVE_LOG_FILE, 'a'))

    def test_run_does_not_create_the_download_folder_in_a_dry_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, 'books')
            cfg = {'AUDIOBOOKS_ROOT': target}
            with patch.object(ld, 'prepare_sync_display', return_value=None), \
                    patch.object(ld, 'load_config', return_value=cfg), \
                    patch('libby_sync.sync_config_problems', return_value=[]), \
                    patch.object(ld, 'sync_playwright'), patch.object(ld, 'Stealth'), \
                    patch.object(ld, 'BrowserSession') as session, Printed():
                session.return_value.start.side_effect = RuntimeError('stop here')
                ld.run(sync=True, dry_run=True)
            self.assertFalse(os.path.exists(target))


class TestSyncDisplay(unittest.TestCase):
    def test_a_reachable_display_is_used_as_it_is(self):
        self.assertIsNone(ld.prepare_sync_display({'DISPLAY': ':99'}, x_reachable=lambda d: True))
        # the loop's own display (:66) is fine for automatic mode
        self.assertIsNone(ld.prepare_sync_display({'DISPLAY': ':66'}, x_reachable=lambda d: True))

    def test_no_display_starts_a_private_xvfb_from_67(self):
        handle = MagicMock()
        with Printed() as out, patch.object(ld, 'apply_display_plan', return_value=handle) as apply:
            result = ld.prepare_sync_display({}, x_reachable=lambda d: False, free=lambda: ':67')
        self.assertIs(result, handle)
        plan = apply.call_args.args[0]
        self.assertEqual((plan.kind, plan.display), ('private', ':67'))
        self.assertIn('no DISPLAY is set', out.text)

    def test_an_unreachable_display_also_gets_a_private_one(self):
        with Printed() as out, patch.object(ld, 'apply_display_plan', return_value=MagicMock()):
            ld.prepare_sync_display({'DISPLAY': ':5'}, x_reachable=lambda d: False, free=lambda: ':68')
        self.assertIn('DISPLAY=:5 is not reachable', out.text)

    def test_free_display_never_picks_the_loop_display(self):
        self.assertEqual(ld.free_private_display(exists=lambda p: False), ':67')

    def test_private_display_start_can_be_raised_but_not_lowered(self):
        self.assertEqual(ld.free_private_display(exists=lambda p: False, environ={'LIBBY_PRIVATE_DISPLAY_START': '70'}), ':70')
        self.assertEqual(ld.free_private_display(exists=lambda p: False, environ={'LIBBY_PRIVATE_DISPLAY_START': '12'}), ':67')
        self.assertEqual(ld.free_private_display(exists=lambda p: False, environ={'LIBBY_PRIVATE_DISPLAY_START': 'x'}), ':67')
        taken = {'/tmp/.X11-unix/X70'}
        self.assertEqual(ld.free_private_display(exists=lambda p: p in taken, environ={'LIBBY_PRIVATE_DISPLAY_START': '70'}), ':71')

    def test_missing_xvfb_is_a_clear_message_and_exit_4(self):
        with Printed() as out, patch.object(ld, 'prepare_sync_display', side_effect=FileNotFoundError('Xvfb')):
            code = ld.run(sync=True)
        self.assertEqual(code, ld.EXIT_BROWSER_FAILED)
        self.assertIn('Xvfb is not installed', out.text)
        self.assertIn('apt install xvfb', out.text)

    def test_the_private_display_is_closed_after_the_pass(self):
        handle = MagicMock()
        with patch.object(ld, 'prepare_sync_display', return_value=handle), \
                patch.object(ld, '_run', return_value=0) as inner:
            self.assertEqual(ld.run(sync=True), 0)
        handle.close.assert_called_once()
        self.assertFalse(inner.call_args.kwargs.get('headless'))

    def test_interactive_run_does_not_start_a_display(self):
        with patch.object(ld, 'prepare_sync_display') as prepare, patch.object(ld, '_run', return_value=None):
            ld.run(sync=False)
        prepare.assert_not_called()


class TestBrowserChoice(unittest.TestCase):
    def test_auto_prefers_chrome_and_falls_back_to_bundled_chromium(self):
        self.assertEqual(ld.resolve_browser_channel({}, {}, installed=lambda: True)[0], 'chrome')
        channel, label = ld.resolve_browser_channel({}, {}, installed=lambda: False)
        self.assertIsNone(channel)
        self.assertIn('bundled Chromium', label)

    def test_explicit_settings(self):
        self.assertIsNone(ld.resolve_browser_channel({'BROWSER_CHANNEL': 'chromium'}, {}, installed=lambda: True)[0])
        self.assertEqual(ld.resolve_browser_channel({'BROWSER_CHANNEL': 'chrome'}, {}, installed=lambda: False)[0], 'chrome')
        self.assertEqual(ld.resolve_browser_channel({'BROWSER_CHANNEL': 'msedge'}, {})[0], 'msedge')
        # the environment beats the config file
        env = {'LIBBY_BROWSER_CHANNEL': 'Chromium'}
        self.assertIsNone(ld.resolve_browser_channel({'BROWSER_CHANNEL': 'chrome'}, env)[0])

    def test_launch_options(self):
        p = MagicMock()
        with Printed(), patch.object(ld, 'resolve_browser_channel', return_value=('chrome', 'Google Chrome')):
            ld.launch_browser(p, headless=False, extra_args=['--x'])
        kwargs = p.chromium.launch.call_args.kwargs
        self.assertEqual(kwargs['channel'], 'chrome')
        self.assertEqual(kwargs['args'][-1], '--x')
        self.assertFalse(kwargs['headless'])
        p = MagicMock()
        with Printed(), patch.object(ld, 'resolve_browser_channel', return_value=(None, 'x')):
            ld.launch_browser(p, headless=True)
        self.assertNotIn('channel', p.chromium.launch.call_args.kwargs)

    def test_missing_chrome_prints_how_to_install_it_and_still_raises(self):
        p = MagicMock()
        p.chromium.launch.side_effect = RuntimeError("BrowserType.launch: Chromium distribution 'chrome' is not found")
        with Printed() as out, patch.object(ld, 'resolve_browser_channel', return_value=('chrome', 'Google Chrome')):
            with self.assertRaises(RuntimeError):
                ld.launch_browser(p)
        self.assertIn('playwright install --with-deps chrome', out.text)
        self.assertIn('google-chrome-stable_current_amd64.deb', out.text)
        self.assertIn('BROWSER_CHANNEL', out.text)

    def test_other_channels_get_their_own_install_command(self):
        text = ld.browser_launch_help('msedge', "Chromium distribution 'msedge' is not found")
        self.assertIn('playwright install --with-deps msedge', text)
        self.assertNotIn('google-chrome-stable', text)

    def test_missing_bundled_chromium_and_missing_screen_messages(self):
        self.assertIn('playwright install --with-deps chromium',
                      ld.browser_launch_help(None, "Executable doesn't exist at /x/chrome"))
        self.assertIn('Xvfb', ld.browser_launch_help('chrome', 'Looks like you launched a headed browser without having a XServer running.'))
        self.assertEqual(ld.browser_launch_help('chrome', 'some other failure'), '')


def _bash_available():
    return bool(shutil.which('bash') and shutil.which('pgrep'))


@unittest.skipUnless(_bash_available(), 'needs bash and pgrep')
class TestStartScript(unittest.TestCase):
    """libby-start.sh with a fake pass: --stop and a plain TERM both clean everything up."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = self.tmp.name
        os.makedirs(os.path.join(home, 'locks'))
        self.fake_pass = os.path.join(home, 'fake_pass.py')
        with open(self.fake_pass, 'w') as handle:
            handle.write(
                "import os, subprocess, sys, time\n"
                "home = os.environ['LIBBY_HOME']\n"
                "child = subprocess.Popen(['sleep', '300'])\n"
                "open(os.path.join(home, 'locks', 'sync-%d-book.claim' % os.getpid()), 'w').write('{}')\n"
                "open(os.path.join(home, 'pass.pids'), 'w').write('%d %d' % (os.getpid(), child.pid))\n"
                "time.sleep(300)\n")
        self.env = dict(os.environ, LIBBY_REPO=home, LIBBY_HOME=home, LIBBY_PASS_PY=self.fake_pass,
                        LIBBY_PYTHON=sys.executable, LIBBY_SKIP_ENSURE_ENV='1', LIBBY_XVFB='0',
                        LIBBY_DISPLAY=':0', LIBBY_KILL_GRACE='3', LIBBY_ENV_FILE=os.path.join(home, 'none.env'))
        self.script = os.path.join(REPO, 'scripts', 'libby-start.sh')
        self.loop = None
        self.addCleanup(self.kill_everything)

    def kill_everything(self):
        pids = []
        if os.path.exists(os.path.join(self.tmp.name, 'pass.pids')):
            pids += [int(p) for p in open(os.path.join(self.tmp.name, 'pass.pids')).read().split()]
        if self.loop is not None:
            pids.append(self.loop.pid)
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        if self.loop is not None:
            try:
                self.loop.wait(timeout=5)
            except Exception:
                pass

    def start_loop(self):
        self.loop = subprocess.Popen(['bash', self.script, '--foreground'], env=self.env,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        marker = os.path.join(self.tmp.name, 'pass.pids')
        for _ in range(100):
            if os.path.exists(marker) and open(marker).read().strip().count(' ') == 1:
                break
            time.sleep(0.1)
        else:
            self.fail('the fake pass did not start')
        pass_pid, child_pid = (int(p) for p in open(marker).read().split())
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, 'libby-start.pid')))
        return pass_pid, child_pid

    @staticmethod
    def alive(pid):
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        try:
            with open(f'/proc/{pid}/status') as handle:
                return 'Z' not in [l.split()[1] for l in handle if l.startswith('State:')][0]
        except OSError:
            return False

    def assert_all_gone(self, pass_pid, child_pid):
        for _ in range(60):
            if not any(self.alive(p) for p in (self.loop.pid, pass_pid, child_pid)):
                break
            time.sleep(0.1)
        self.assertFalse(self.alive(self.loop.pid), 'loop still running')
        self.assertFalse(self.alive(pass_pid), 'pass still running')
        self.assertFalse(self.alive(child_pid), 'pass child (the browser stand-in) still running')
        self.assertEqual([n for n in os.listdir(os.path.join(self.tmp.name, 'locks')) if n.endswith('.claim')], [])
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, 'libby-start.pid')))

    def test_stop_ends_the_loop_the_pass_its_child_and_releases_claims(self):
        pass_pid, child_pid = self.start_loop()
        done = subprocess.run(['bash', self.script, '--stop'], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('stopped libby-start', done.stdout)
        self.loop.wait(timeout=10)
        self.assert_all_gone(pass_pid, child_pid)

    def test_a_plain_kill_of_the_pid_cleans_up_too(self):
        pass_pid, child_pid = self.start_loop()
        os.kill(int(open(os.path.join(self.tmp.name, 'libby-start.pid')).read()), signal.SIGTERM)
        self.loop.wait(timeout=15)
        self.assert_all_gone(pass_pid, child_pid)

    def test_stop_when_nothing_runs_is_fine(self):
        done = subprocess.run(['bash', self.script, '--stop'], env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0)
        self.assertIn('not running', done.stdout)

    def test_usage_lists_stop(self):
        done = subprocess.run(['bash', self.script, '--help'], env=self.env, capture_output=True, text=True, timeout=30)
        self.assertIn('--stop', done.stdout)


@unittest.skipUnless(shutil.which('bash'), 'needs bash')
class TestEnsureEnv(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = dict(os.environ, LIBBY_REPO=self.tmp.name, LIBBY_HOME=self.tmp.name,
                        LIBBY_ENV_FILE=os.path.join(self.tmp.name, 'none.env'))
        self.env.pop('LIBBY_SKIP_ENSURE_ENV', None)
        self.env.pop('LIBBY_PYTHON', None)
        self.script = os.path.join(REPO, 'scripts', 'ensure_env.sh')

    def test_a_broken_virtualenv_is_reported_and_left_alone(self):
        venv = os.path.join(self.tmp.name, '.venv')
        os.makedirs(os.path.join(venv, 'lib'))
        marker = os.path.join(venv, 'lib', 'keep-me.txt')
        open(marker, 'w').write('mine')
        done = subprocess.run(['bash', self.script], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 1)
        self.assertIn('Leaving it alone', done.stdout)
        self.assertTrue(os.path.exists(marker))

    def test_skip_switch(self):
        env = dict(self.env, LIBBY_SKIP_ENSURE_ENV='1')
        done = subprocess.run(['bash', self.script], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0)

    def test_playwright_cache_is_not_redirected_by_default(self):
        env = {k: v for k, v in self.env.items() if k != 'PLAYWRIGHT_BROWSERS_PATH'}
        done = subprocess.run(['bash', '-c', 'source scripts/libby-env.sh; echo "[$PLAYWRIGHT_BROWSERS_PATH]"'],
                              cwd=REPO, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(done.stdout.strip(), '[]')
        env['PLAYWRIGHT_BROWSERS_PATH'] = '/somewhere'
        done = subprocess.run(['bash', '-c', 'source scripts/libby-env.sh; echo "[$PLAYWRIGHT_BROWSERS_PATH]"'],
                              cwd=REPO, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(done.stdout.strip(), '[/somewhere]')


class TestRepoFiles(unittest.TestCase):
    def read(self, *parts):
        with open(os.path.join(REPO, *parts)) as handle:
            return handle.read()

    def test_gitignore_covers_every_log(self):
        lines = self.read('.gitignore').split()
        self.assertIn('*.log', lines)
        self.assertIn('libby_config.json', lines)

    def test_systemd_unit(self):
        unit = self.read('deploy', 'systemd', 'libby-downloader.service')
        self.assertNotIn('StandardOutput', unit)
        self.assertNotIn('StandardError', unit)
        self.assertIn('ExecStopPost=/path/to/Libby-audiobook-download/scripts/libby-start.sh --stop', unit)
        self.assertIn('must be an account that can read AND write', unit)

    def test_requirements_note_python_310(self):
        self.assertIn('3.10', self.read('README.md'))


class TestLibraryKeyIsOptional(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_path = os.path.join(self.tmp.name, 'state.json')
        self.addCleanup(ld.set_cached_library_key, '')

    def test_the_example_config_leaves_the_key_empty_and_is_valid_json(self):
        with open(os.path.join(REPO, 'libby_config.example.json')) as handle:
            cfg = json.load(handle)
        self.assertEqual(cfg['LIBBY_LIBRARY_KEY'], '')
        self.assertEqual(cfg['BROWSER_CHANNEL'], 'auto')

    def test_an_empty_key_falls_back_to_the_signed_in_page(self):
        with patch.object(ld, 'detect_library_key_from_page', return_value='mylib'):
            key = ls.ensure_library_key({'LIBBY_LIBRARY_KEY': ''}, MagicMock(), self.state_path)
        self.assertEqual(key, 'mylib')

    def test_then_the_cached_state_then_overdrive_by_library_name(self):
        with patch.object(ld, 'detect_library_key_from_page', return_value=''):
            with open(self.state_path, 'w') as handle:
                json.dump({'libby_library_key': 'cached'}, handle)
            self.assertEqual(ls.ensure_library_key({}, MagicMock(), self.state_path), 'cached')
            os.remove(self.state_path)
            with patch.object(ld, 'lookup_library_key', return_value='found'):
                self.assertEqual(ls.ensure_library_key({'LIBRARY': 'Some Library'}, MagicMock(), self.state_path), 'found')
            os.remove(self.state_path)
            with patch.object(ld, 'lookup_library_key', return_value=''):
                with self.assertRaises(ld.LibraryKeyError):
                    ls.ensure_library_key({'LIBRARY': 'Some Library'}, MagicMock(), self.state_path)

    def test_a_dry_run_does_not_cache_the_key_to_disk(self):
        with patch.object(ld, 'detect_library_key_from_page', return_value='mylib'), led.read_only_mode():
            ls.ensure_library_key({}, MagicMock(), self.state_path)
        self.assertFalse(os.path.exists(self.state_path))


class TestTerminationHandlers(unittest.TestCase):
    def test_sigterm_becomes_a_normal_exit(self):
        old = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, old)
        self.addCleanup(signal.signal, signal.SIGHUP, signal.getsignal(signal.SIGHUP))
        ld.install_termination_handlers()
        handler = signal.getsignal(signal.SIGTERM)
        with self.assertRaises(SystemExit) as caught:
            handler(signal.SIGTERM, None)
        self.assertEqual(caught.exception.code, 128 + signal.SIGTERM)


if __name__ == '__main__':
    unittest.main()
