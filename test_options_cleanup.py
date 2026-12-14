"""Tests for the options cleanup: retired settings, recheck-days config fallback, help text."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import goodreads_shelf
import libby_download as ld
import libby_sync as ls


class TestRecheckDays(unittest.TestCase):
    def test_order_is_flag_then_environment_then_config_then_30(self):
        self.assertEqual(ls.resolve_recheck_days(5, {'LIBBY_RECHECK_DAYS': '7'}, {'LIBBY_RECHECK_DAYS': 9}), 5)
        self.assertEqual(ls.resolve_recheck_days(None, {'LIBBY_RECHECK_DAYS': '7'}, {'LIBBY_RECHECK_DAYS': 9}), 7)
        self.assertEqual(ls.resolve_recheck_days(None, {}, {'LIBBY_RECHECK_DAYS': 9}), 9)
        self.assertEqual(ls.resolve_recheck_days(None, {}, {'LIBBY_RECHECK_DAYS': ''}), 30)
        self.assertEqual(ls.resolve_recheck_days(None, {}, None), 30)

    def test_a_bad_config_value_names_the_config(self):
        with self.assertRaises(ValueError) as caught:
            ls.resolve_recheck_days(None, {}, {'LIBBY_RECHECK_DAYS': 'soon'})
        self.assertIn('libby_config.json', str(caught.exception))

    def test_sync_from_the_command_line_reads_the_config_key(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'libby_config.json')
            with open(path, 'w') as handle:
                json.dump({'LIBBY_RECHECK_DAYS': 12}, handle)
            with patch.object(ld, 'CONFIG_FILE', path), patch.dict(os.environ, {}, clear=False),                     patch.object(ld, 'run', return_value=0) as run:
                os.environ.pop('LIBBY_RECHECK_DAYS', None)
                self.assertEqual(ld.main(['--sync']), 0)
        self.assertEqual(run.call_args.kwargs['recheck_days'], 12)

    def test_unreadable_config_is_quietly_empty(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'libby_config.json')
            with open(path, 'w') as handle:
                handle.write('{broken')
            with patch.object(ld, 'CONFIG_FILE', path):
                self.assertEqual(ld._read_config_quietly(), {})
            with patch.object(ld, 'CONFIG_FILE', os.path.join(folder, 'missing.json')):
                self.assertEqual(ld._read_config_quietly(), {})


class TestRetiredSettings(unittest.TestCase):
    def test_goodreads_method_is_ignored_and_the_widget_is_used(self):
        seen = {}

        def fake_widget(user_id, shelf, get, pause_seconds, max_requests):
            seen['args'] = (user_id, shelf)
            return {'books': [], 'shelf_count': 0, 'complete': True, 'method': 'widget'}

        with patch.object(goodreads_shelf, '_fetch_widget', fake_widget):
            goodreads_shelf.fetch_want_to_read({'GOODREADS_USER_ID': '42', 'GOODREADS_METHOD': 'rss'},
                                               get=lambda url: (200, ''), pause_seconds=0)
        self.assertEqual(seen['args'], ('42', 'to-read'))

    def test_the_retired_rss_code_is_gone(self):
        for name in ('parse_goodreads_rss', '_fetch_rss', '_rss_url', '_rss_retired_message'):
            self.assertFalse(hasattr(goodreads_shelf, name), name)

    def test_libby_book_title_gets_a_pointer_to_title_mode(self):
        with open(ld.__file__) as handle:
            source = handle.read()
        self.assertIn('LIBBY_BOOK_TITLE is no longer used', source)
        self.assertIn('--title', source[source.index('LIBBY_BOOK_TITLE is no longer used'):][:300])

    def test_the_interactive_hook_removed_from_the_menu_loop(self):
        source = open(ld.__file__).read()
        self.assertNotIn('preselect_title', source)
        self.assertNotIn('AUTO_SELECT_FIRST_AUDIOBOOK', source)
        self.assertFalse(hasattr(ld, 'explain_missing_audiobook'))


class TestHelpText(unittest.TestCase):
    def help_text(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            ld.main(['--help'])
        return out.getvalue()

    def test_help_names_only_the_documented_root_settings(self):
        text = self.help_text()
        self.assertIn('--audiobooks-root', text)
        self.assertIn('LIBBY_AUDIOBOOKS_ROOT', text)
        self.assertIn('AUDIOBOOKS_ROOT', text)
        self.assertNotIn('DOWNLOAD_DIRECTORY', text)
        self.assertNotIn('GOODREADS_METHOD', text)

    def test_the_example_config_has_no_retired_keys(self):
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, 'libby_config.example.json')) as handle:
            cfg = json.load(handle)
        self.assertIn('AUDIOBOOKS_ROOT', cfg)
        self.assertNotIn('DOWNLOAD_DIRECTORY', cfg)
        self.assertNotIn('GOODREADS_METHOD', cfg)

    def test_the_run_pass_wrapper_has_no_secret_printing_hook(self):
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, 'scripts', 'run_pass.py')) as handle:
            self.assertNotIn('LIBBY_MASK_CHECK', handle.read())


if __name__ == '__main__':
    unittest.main()
