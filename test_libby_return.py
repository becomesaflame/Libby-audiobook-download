"""Unit tests for return-success copy.

The Return button selectors are marked LIVE TEST in libby_download.py and are
not exercised here.
"""
import unittest

from libby_download import return_success_text


class TestReturnSuccessText(unittest.TestCase):
    def test_returned_heading(self):
        self.assertTrue(return_success_text(['OK'], 'You returned this title'))
        self.assertTrue(return_success_text(['Returned'], ''))

    def test_return_button_is_not_success(self):
        self.assertFalse(return_success_text(['Return Title', 'Return'], 'Return to library'))

    def test_empty(self):
        self.assertFalse(return_success_text([], ''))


if __name__ == '__main__':
    unittest.main()
