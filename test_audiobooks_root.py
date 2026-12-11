"""Unit tests for the audiobooks output root. No browser."""
import json
import os
import tempfile
import unittest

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
            'AUDIOBOOKS_ROOT': '/mnt/nephila/audiobooks',
        })
        self.assertEqual(path, '/mnt/nephila/audiobooks')
        self.assertEqual(source, 'config:AUDIOBOOKS_ROOT')

    def test_env_beats_config(self):
        os.environ['LIBBY_AUDIOBOOKS_ROOT'] = '/mnt/nephila/audiobooks'
        path, source = resolve_audiobooks_root({
            'AUDIOBOOKS_ROOT': '/other',
            'DOWNLOAD_DIRECTORY': '/local',
        })
        self.assertEqual(path, '/mnt/nephila/audiobooks')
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
            cli_override='/mnt/nephila/audiobooks',
        )
        self.assertEqual(path, '/mnt/nephila/audiobooks')
        self.assertEqual(source, 'cli')


class TestSaveDoesNotFreezeOverride(unittest.TestCase):
    def test_cli_override_keeps_saved_download_directory(self):
        original = libby_download.CONFIG_FILE
        with tempfile.TemporaryDirectory() as folder:
            libby_download.CONFIG_FILE = os.path.join(folder, 'libby_config.json')
            try:
                save_config({
                    'LIBRARY': 'Example',
                    'DOWNLOAD_DIRECTORY': '/mnt/nephila/audiobooks',
                    'AUDIOBOOKS_ROOT': '/mnt/nephila/audiobooks',
                    '_AUDIOBOOKS_ROOT_SOURCE': 'cli',
                    '_SAVED_DOWNLOAD_DIRECTORY': '/local/audiobooks',
                })
                with open(libby_download.CONFIG_FILE, 'r') as handle:
                    saved = json.load(handle)
            finally:
                libby_download.CONFIG_FILE = original
        self.assertEqual(saved['DOWNLOAD_DIRECTORY'], '/local/audiobooks')
        self.assertEqual(saved['AUDIOBOOKS_ROOT'], '/mnt/nephila/audiobooks')
        self.assertNotIn('_AUDIOBOOKS_ROOT_SOURCE', saved)
        self.assertNotIn('_SAVED_DOWNLOAD_DIRECTORY', saved)
        self.assertEqual(saved['LIBRARY'], 'Example')


if __name__ == '__main__':
    unittest.main()
