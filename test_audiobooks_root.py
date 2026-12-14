"""Unit tests for the audiobooks output root. No browser."""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import libby_download
from libby_download import (
    default_download_directory,
    resolve_audiobooks_root,
    save_config,
)


class TestResolveRoot(unittest.TestCase):
    def setUp(self):
        self._env = {
            name: os.environ.get(name)
            for name in ('LIBBY_AUDIOBOOKS_ROOT', 'LIBBY_DOWNLOAD_DIRECTORY')
        }
        for name in self._env:
            os.environ.pop(name, None)

    def tearDown(self):
        for name, value in self._env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def test_default_when_unset(self):
        path, source = resolve_audiobooks_root({})
        self.assertEqual(path, default_download_directory())
        self.assertEqual(source, 'default')
        self.assertTrue(path.endswith(os.path.join('Libby_Audiobook_Downloads')))

    def test_download_directory_when_set(self):
        path, source = resolve_audiobooks_root({'DOWNLOAD_DIRECTORY': '/local/audiobooks'})
        self.assertEqual(path, '/local/audiobooks')
        self.assertEqual(source, 'config:DOWNLOAD_DIRECTORY')

    def test_audiobooks_root_beats_download_directory(self):
        path, source = resolve_audiobooks_root({
            'DOWNLOAD_DIRECTORY': '/local/audiobooks',
            'AUDIOBOOKS_ROOT': '/mnt/nas/audiobooks',
        })
        self.assertEqual(path, '/mnt/nas/audiobooks')
        self.assertEqual(source, 'config:AUDIOBOOKS_ROOT')

    def test_env_beats_config(self):
        os.environ['LIBBY_AUDIOBOOKS_ROOT'] = '/mnt/nas/audiobooks'
        path, source = resolve_audiobooks_root({
            'AUDIOBOOKS_ROOT': '/other',
            'DOWNLOAD_DIRECTORY': '/local',
        })
        self.assertEqual(path, '/mnt/nas/audiobooks')
        self.assertEqual(source, 'env:LIBBY_AUDIOBOOKS_ROOT')

    def test_second_env_when_first_is_empty(self):
        os.environ['LIBBY_DOWNLOAD_DIRECTORY'] = '/from-env'
        path, source = resolve_audiobooks_root({'DOWNLOAD_DIRECTORY': '/local'})
        self.assertEqual(path, '/from-env')
        self.assertEqual(source, 'env:LIBBY_DOWNLOAD_DIRECTORY')

    def test_cli_beats_env(self):
        os.environ['LIBBY_AUDIOBOOKS_ROOT'] = '/from-env'
        path, source = resolve_audiobooks_root(
            {'AUDIOBOOKS_ROOT': '/from-config'},
            cli_override='/mnt/nas/audiobooks',
        )
        self.assertEqual(path, '/mnt/nas/audiobooks')
        self.assertEqual(source, 'cli')


class _ConfigFileCase(unittest.TestCase):
    """A temporary libby_config.json and a clean environment for the root variables."""

    def setUp(self):
        self._env = {n: os.environ.pop(n, None) for n in ('LIBBY_AUDIOBOOKS_ROOT', 'LIBBY_DOWNLOAD_DIRECTORY')}
        self._config_file = libby_download.CONFIG_FILE
        self._folder = tempfile.TemporaryDirectory()
        libby_download.CONFIG_FILE = os.path.join(self._folder.name, 'libby_config.json')
        self.addCleanup(self.restore)

    def restore(self):
        libby_download.CONFIG_FILE = self._config_file
        self._folder.cleanup()
        for name, value in self._env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def write_config(self, data):
        with open(libby_download.CONFIG_FILE, 'w') as handle:
            json.dump(data, handle)

    def saved(self):
        with open(libby_download.CONFIG_FILE, 'r') as handle:
            return json.load(handle)


class TestSaveConfig(_ConfigFileCase):
    def test_runtime_keys_are_never_written_and_user_values_are_kept(self):
        save_config({
            'LIBRARY': 'Example',
            'DOWNLOAD_DIRECTORY': '/legacy/audiobooks',
            'AUDIOBOOKS_ROOT': '/mnt/nas/audiobooks',
            '_DOWNLOAD_DIR': '/runtime/book folder',
            '_AUDIOBOOKS_ROOT_SOURCE': 'cli',
        })
        saved = self.saved()
        self.assertEqual(saved, {
            'LIBRARY': 'Example',
            'DOWNLOAD_DIRECTORY': '/legacy/audiobooks',
            'AUDIOBOOKS_ROOT': '/mnt/nas/audiobooks',
        })

    def test_a_cli_override_is_used_for_the_run_but_never_saved(self):
        self.write_config({'LIBRARY': 'Example', 'AUDIOBOOKS_ROOT': '/mnt/nas/audiobooks'})
        with tempfile.TemporaryDirectory() as override, patch('builtins.print'):
            config = libby_download.load_config(interactive=False, cli_audiobooks_root=override)
            self.assertEqual(config['_DOWNLOAD_DIR'], override)
            save_config(config)
        self.assertEqual(self.saved(), {'LIBRARY': 'Example', 'AUDIOBOOKS_ROOT': '/mnt/nas/audiobooks'})


class TestLegacyFallback(_ConfigFileCase):
    def test_an_old_config_with_only_download_directory_still_works_and_is_left_alone(self):
        with tempfile.TemporaryDirectory() as books, patch('builtins.print'):
            self.write_config({'LIBRARY': 'Example', 'DOWNLOAD_DIRECTORY': books})
            config = libby_download.load_config(interactive=False)
            self.assertEqual(config['_DOWNLOAD_DIR'], books)
            self.assertEqual(config['_AUDIOBOOKS_ROOT_SOURCE'], 'config:DOWNLOAD_DIRECTORY')
            save_config(config)
            self.assertEqual(self.saved(), {'LIBRARY': 'Example', 'DOWNLOAD_DIRECTORY': books})
        self.assertNotIn('DOWNLOAD_DIRECTORY', config.get('_DOWNLOAD_DIR', ''))

    def test_the_old_environment_variable_still_works_below_the_new_one(self):
        os.environ['LIBBY_DOWNLOAD_DIRECTORY'] = '/old/env'
        self.assertEqual(resolve_audiobooks_root({'AUDIOBOOKS_ROOT': '/cfg'}), ('/old/env', 'env:LIBBY_DOWNLOAD_DIRECTORY'))
        os.environ['LIBBY_AUDIOBOOKS_ROOT'] = '/new/env'
        self.assertEqual(resolve_audiobooks_root({'AUDIOBOOKS_ROOT': '/cfg'}), ('/new/env', 'env:LIBBY_AUDIOBOOKS_ROOT'))

    def test_a_config_shaped_like_the_live_one_resolves_to_its_audiobooks_root(self):
        # Live config: both keys set (older DOWNLOAD_DIRECTORY plus AUDIOBOOKS_ROOT). AUDIOBOOKS_ROOT has always won.
        live = {'DOWNLOAD_DIRECTORY': '/old/local/place', 'AUDIOBOOKS_ROOT': '/mnt/nas/audiobooks'}
        self.assertEqual(resolve_audiobooks_root(live), ('/mnt/nas/audiobooks', 'config:AUDIOBOOKS_ROOT'))


class TestFirstRunPrompt(_ConfigFileCase):
    def test_the_prompt_saves_audiobooks_root_not_download_directory(self):
        with tempfile.TemporaryDirectory() as parent:
            typed = os.path.join(parent, 'books')
            self.write_config({'LIBRARY_CARD_NUMBER': '1', 'LIBBY_PASSWORD': '2', 'LIBRARY': 'Example'})
            with patch('builtins.input', return_value=typed), patch('builtins.print'):
                config = libby_download.load_config(interactive=True)
            saved = self.saved()
            self.assertEqual(saved['AUDIOBOOKS_ROOT'], typed)
            self.assertNotIn('DOWNLOAD_DIRECTORY', saved)
            self.assertTrue(all(not key.startswith('_') for key in saved))
            self.assertEqual(config['_DOWNLOAD_DIR'], typed)
            self.assertTrue(os.path.isdir(typed))

    def test_pressing_enter_keeps_the_default_folder(self):
        with tempfile.TemporaryDirectory() as parent:
            default = os.path.join(parent, 'Libby_Audiobook_Downloads')
            self.write_config({'LIBRARY_CARD_NUMBER': '1', 'LIBBY_PASSWORD': '2', 'LIBRARY': 'Example'})
            with patch.object(libby_download, 'default_download_directory', return_value=default),                     patch('builtins.input', return_value=''), patch('builtins.print'):
                config = libby_download.load_config(interactive=True)
            self.assertEqual(self.saved()['AUDIOBOOKS_ROOT'], default)
            self.assertEqual(config['_DOWNLOAD_DIR'], default)

    def test_non_interactive_never_prompts_or_saves(self):
        self.write_config({'LIBRARY': 'Example'})
        with patch('builtins.input', side_effect=AssertionError('prompted')), patch('builtins.print'):
            config = libby_download.load_config(interactive=False)
        self.assertEqual(config['_DOWNLOAD_DIR'], default_download_directory())
        self.assertEqual(self.saved(), {'LIBRARY': 'Example'})


if __name__ == '__main__':
    unittest.main()
