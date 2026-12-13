"""HTTP calls have timeouts, a wall-clock deadline, and retries."""
import socket
import ssl
import threading
import time
import unittest
from unittest.mock import patch

import requests

import libby_download as ld


class StallServer:
    """Accepts TCP and then says nothing, so the TLS handshake never finishes."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(('127.0.0.1', 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self.conns = []
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            try:
                conn, _ = self.sock.accept()
                self.conns.append(conn)
            except OSError:
                return

    def close(self):
        self.sock.close()
        for c in self.conns:
            c.close()


class TestHttpGet(unittest.TestCase):
    def test_stalled_handshake_hits_the_deadline_and_retries(self):
        server = StallServer()
        try:
            started = time.time()
            with self.assertRaises(requests.exceptions.Timeout):
                ld.http_get(f'https://127.0.0.1:{server.port}/x', timeout=(30, 30),
                            deadline_s=1.5, retries=1, retry_wait_s=0)
            elapsed = time.time() - started
            self.assertLess(elapsed, 20)
            self.assertGreaterEqual(len(server.conns), 2)  # retried once
        finally:
            server.close()

    def test_timeout_is_retried_then_succeeds(self):
        calls = []

        class Resp:
            content = b'ok'

        def fake_get(url, stream=False, **kw):
            calls.append(kw.get('timeout'))
            if len(calls) < 3:
                raise requests.exceptions.ReadTimeout('slow')
            return Resp()

        with patch('libby_download.requests.get', side_effect=fake_get):
            resp = ld.http_get('https://example.invalid/', retries=2, retry_wait_s=0)
        self.assertEqual(resp.content, b'ok')
        self.assertEqual(calls, [ld.HTTP_TIMEOUT] * 3)

    def test_gives_up_after_retries(self):
        with patch('libby_download.requests.get', side_effect=requests.exceptions.ConnectTimeout('x')) as g:
            with self.assertRaises(requests.exceptions.Timeout):
                ld.http_get('https://example.invalid/', retries=2, retry_wait_s=0)
        self.assertEqual(g.call_count, 3)

    def test_other_errors_are_not_retried(self):
        with patch('libby_download.requests.get', side_effect=requests.exceptions.InvalidURL('x')) as g:
            with self.assertRaises(requests.exceptions.InvalidURL):
                ld.http_get('https://example.invalid/', retries=2, retry_wait_s=0)
        self.assertEqual(g.call_count, 1)

    def test_default_timeout_is_connect_and_read(self):
        connect, read = ld.HTTP_TIMEOUT
        self.assertGreater(connect, 0)
        self.assertGreater(read, 0)


def body_lines(src):
    return [line.strip() for line in src.splitlines()
            if 'requests.get(' in line and not line.strip().startswith('#')
            and 'Making direct' not in line and 'requests.get() for Part' not in line]


class TestCallSitesUseHttpGet(unittest.TestCase):
    def test_no_bare_requests_get_outside_http_get(self):
        import inspect
        for module in ('libby_download', 'goodreads_shelf', 'libby_sync'):
            src = inspect.getsource(__import__(module))
            calls = [line for line in body_lines(src) if 'requests.get(' in line]
            self.assertEqual(calls, ['response = requests.get(url, stream=True, **kwargs)'] if module == 'libby_download' else [], module)

    def test_goodreads_default_get_uses_http_get(self):
        import goodreads_shelf

        class Resp:
            status_code = 200
            text = 'ok'

        with patch('libby_download.http_get', return_value=Resp()) as h:
            self.assertEqual(goodreads_shelf._default_get('https://example.invalid/'), (200, 'ok'))
        self.assertEqual(h.call_count, 1)


if __name__ == '__main__':
    unittest.main()
