"""Issue #4: debug output is quiet by default; signed CDN URLs and headers are never logged."""
import contextlib
import io
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import libby_download as ld
import test_support  # noqa: F401

CDN_URL = ('https://audioclips.cdn.overdrive.com/expiretime=1797444928;ctime=172800;badurl=aHR0cHM6Ly9kZXdleS1hYmM='
           '/c6ddd8b26c18a897fcdcb3e658e44cb04cf21da97ee6a465b09689fed6d1b81f/full/odread-prod-cmpts-1/e91fba')
SPINE_URL = 'https://dewey-b4cd.listen.libbyapp.com/%7BAB%7DFmt425-Part03.mp3?cmpt=eyJzcGluZSI6MH0=--fed3'
TOKEN = 'c6ddd8b26c18a897fcdcb3e658e44cb04cf21da97ee6a465b09689fed6d1b81f'


class FakeResponse:
    def __init__(self, url, status=206, body=b'x' * 1234, content_type='audio/mpeg'):
        self.url = url
        self.status_code = status
        self.content = body
        self.headers = {'content-type': content_type, 'set-cookie': 'secret-cookie-value',
                        'x-amz-cf-id': 'cf-id-value'}


class FakeCdnRequest:
    def __init__(self, response):
        self.url = CDN_URL
        self.headers = {'range': 'bytes=0-'}
        self._response = response

    def response(self):
        return self._response


class FakeTrigger:
    def __init__(self, part):
        self.url = SPINE_URL.replace('Part03', f'Part{part:02d}')


def page_mock():
    page = MagicMock()
    page.content.return_value = '<html>shelf</html>'
    page.frames = []
    page.screenshot.side_effect = lambda path=None, **kw: open(path, 'wb').close()
    return page


class DebugCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.prev = os.getcwd()
        os.chdir(self.tmp.name)
        self.addCleanup(os.chdir, self.prev)
        env = patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('LIBBY_DEBUG', None)
        self.addCleanup(setattr, ld, 'config', ld.config)
        ld.config = {'_DOWNLOAD_DIR': os.path.join(self.tmp.name, 'book')}
        os.makedirs(ld.config['_DOWNLOAD_DIR'])
        ld.reset_download_state()
        self.addCleanup(ld.reset_download_state)

    def capture(self, fn, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = fn(*args)
        return result, out.getvalue()


class TestDebugFlag(DebugCase):
    def test_off_by_default_and_truthy_values(self):
        self.assertFalse(ld.debug_enabled({}))
        for value in ('1', 'true', 'YES', 'on', ' On '):
            self.assertTrue(ld.debug_enabled({'LIBBY_DEBUG': value}), value)
        for value in ('', '0', 'false', 'no', 'off'):
            self.assertFalse(ld.debug_enabled({'LIBBY_DEBUG': value}), value)

    def test_snapshots_and_screenshots_are_off_by_default(self):
        page = page_mock()
        self.capture(ld.save_snapshot, page, 'shelf')
        self.assertEqual(ld.save_debug_screenshot(page, '01_initial_load.png'), '')
        self.assertFalse(os.path.exists('snapshots'))
        self.assertFalse(os.path.exists('debug'))
        page.screenshot.assert_not_called()

    def test_snapshots_and_screenshots_are_written_with_libby_debug(self):
        os.environ['LIBBY_DEBUG'] = '1'
        page = page_mock()
        _, out = self.capture(ld.save_snapshot, page, 'shelf')
        ld.save_debug_screenshot(page, '01_initial_load.png')
        self.assertTrue(any(n.endswith('.html') for n in os.listdir('snapshots')))
        self.assertTrue(os.path.exists(os.path.join('debug', '01_initial_load.png')))
        self.assertIn('[snapshot] saved', out)

    def test_debug_print_only_with_flag(self):
        _, out = self.capture(ld.debug_print, 'verbose line')
        self.assertEqual(out, '')
        os.environ['LIBBY_DEBUG'] = '1'
        _, out = self.capture(ld.debug_print, 'verbose line')
        self.assertIn('verbose line', out)

    def test_redact_urls(self):
        text = f'failed GET {CDN_URL} then https://libbyapp.com/shelf'
        self.assertEqual(ld.redact_urls(text), 'failed GET <url> then <url>')


class TestPartDownloadLogging(DebugCase):
    def download(self, part=1, response=None, debug=False):
        if debug:
            os.environ['LIBBY_DEBUG'] = '1'
        ld.downloads_enabled = True
        self.capture(ld.handle_request, FakeTrigger(part))
        response = response or FakeResponse(CDN_URL)
        with patch.object(ld, 'http_get', return_value=response):
            return self.capture(ld.handle_request, FakeCdnRequest(response))

    def test_one_short_line_per_part_without_url_or_headers(self):
        _, out = self.download()
        self.assertIn('Part 1: downloaded 1234 bytes (HTTP 206).', out)
        self.assertNotIn('audioclips', out)
        self.assertNotIn(TOKEN, out)
        self.assertNotIn('set-cookie', out)
        self.assertNotIn('secret-cookie-value', out)
        for noisy in ('Processing CDN audio', 'Response Headers', 'active_downloads_count',
                      'Making direct requests', 'Successfully downloaded', 'Reset _latest'):
            self.assertNotIn(noisy, out)
        self.assertIn(1, ld.downloaded_parts)
        self.assertTrue(os.path.exists(os.path.join(ld.config['_DOWNLOAD_DIR'], 'Part_01.mp3')))

    def test_trigger_lines_are_debug_only(self):
        ld.downloads_enabled = True
        _, out = self.capture(ld.handle_request, FakeTrigger(1))
        self.assertIn('Detected in-order part trigger: Part 1', out)
        self.assertNotIn('Captured Libby URL template', out)
        ld.reset_download_state()
        ld.downloads_enabled = True
        self.capture(ld.handle_request, FakeTrigger(1))
        _, out = self.capture(ld.handle_request, FakeTrigger(4))
        self.assertNotIn('out-of-order', out)

    def test_out_of_order_and_template_lines_show_with_debug(self):
        os.environ['LIBBY_DEBUG'] = '1'
        ld.downloads_enabled = True
        _, out = self.capture(ld.handle_request, FakeTrigger(1))
        self.assertIn('Captured Libby URL template', out)
        _, out = self.capture(ld.handle_request, FakeTrigger(4))
        self.assertIn('Ignoring out-of-order Part 4 trigger', out)

    def test_missing_response_does_not_log_the_url(self):
        ld.downloads_enabled = True
        self.capture(ld.handle_request, FakeTrigger(1))
        _, out = self.capture(ld.handle_request, FakeCdnRequest(None))
        self.assertNotIn('audioclips', out)
        os.environ['LIBBY_DEBUG'] = '1'
        _, out = self.capture(ld.handle_request, FakeCdnRequest(None))
        self.assertIn('No Playwright response object', out)
        self.assertNotIn('audioclips', out)

    def test_already_on_disk_keeps_one_short_line(self):
        path = os.path.join(ld.config['_DOWNLOAD_DIR'], 'Part_01.mp3')
        with open(path, 'wb') as handle:
            handle.write(b'y' * 50)
        ld.downloads_enabled = True
        self.capture(ld.handle_request, FakeTrigger(1))
        probe = FakeResponse(CDN_URL)
        probe.headers = dict(probe.headers, **{'content-range': 'bytes 0-0/50'})
        with patch.object(ld, 'http_get', return_value=probe) as get:
            _, out = self.capture(ld.handle_request, FakeCdnRequest(FakeResponse(CDN_URL)))
        self.assertEqual(get.call_count, 1)
        self.assertIn('Skipping Part 1: already on disk with matching size (50 bytes).', out)
        self.assertNotIn('Processing CDN audio', out)
        self.assertNotIn('audioclips', out)

    def test_download_error_quoting_the_url_is_redacted(self):
        ld.downloads_enabled = True
        self.capture(ld.handle_request, FakeTrigger(1))
        err = ld.requests.exceptions.ConnectionError(f"HTTPSConnectionPool: Max retries exceeded with url: {CDN_URL}")
        with patch.object(ld, 'http_get', side_effect=err):
            _, out = self.capture(ld.handle_request, FakeCdnRequest(FakeResponse(CDN_URL)))
        self.assertIn('Part 1: download error', out)
        self.assertNotIn('audioclips', out)
        self.assertNotIn(TOKEN, out)

    def test_failed_status_line(self):
        _, out = self.download(response=FakeResponse(CDN_URL, status=403, body=b''))
        self.assertIn('Part 1: download failed (HTTP 403, 0 bytes).', out)
        self.assertNotIn(1, ld.downloaded_parts)


if __name__ == '__main__':
    unittest.main()
