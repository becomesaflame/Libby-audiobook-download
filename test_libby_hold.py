"""Unit tests for Libby hold matching and title-page action classification.

The Playwright search / Place Hold selectors are marked LIVE TEST in
libby_download.py and are not exercised here.
"""
import unittest

from libby_download import (
    HOLD_ALREADY_BORROWED,
    HOLD_ALREADY_ON_HOLD,
    HOLD_AMBIGUOUS,
    HOLD_AVAILABLE_NOW,
    HOLD_CAN_PLACE,
    HOLD_NOT_FOUND,
    HOLD_NOT_OWNED,
    HOLD_UNKNOWN,
    author_matches,
    classify_libby_title_actions,
    hold_is_ready,
    matching_entries,
    pick_audiobook_search_result,
    titles_equivalent,
)


def _row(title, author, fmt, index):
    return {'title': title, 'author': author, 'format': fmt, 'index': index}


class TestAuthorMatch(unittest.TestCase):
    def test_file_as_and_display_name(self):
        self.assertTrue(author_matches('Ursula K. Le Guin', 'Le Guin, Ursula K.'))
        self.assertTrue(author_matches('Frank Herbert', 'Herbert, Frank'))

    def test_different_author(self):
        self.assertFalse(author_matches('Frank Herbert', 'Brian Herbert'))

    def test_surname_alone_matches(self):
        self.assertTrue(author_matches('Herbert', 'Frank Herbert'))

    def test_blank_candidate_does_not_match_a_requested_author(self):
        self.assertFalse(author_matches('Frank Herbert', ''))

    def test_no_requested_author_matches_anything(self):
        self.assertTrue(author_matches('', 'Frank Herbert'))
        self.assertTrue(author_matches('', ''))


class TestTitleEquivalence(unittest.TestCase):
    def test_punctuation_and_case(self):
        self.assertTrue(titles_equivalent('Dune: The Duke', 'dune the duke'))
        self.assertFalse(titles_equivalent('Dune', 'Dune Messiah'))


class TestPickSearchResult(unittest.TestCase):
    def test_audiobook_only(self):
        results = [
            _row('Dune', 'Frank Herbert', 'ebook', 0),
            _row('Dune', 'Frank Herbert', 'audiobook', 1),
        ]
        chosen, status = pick_audiobook_search_result(results, 'Dune', 'Frank Herbert')
        self.assertEqual(status, 'match')
        self.assertEqual(chosen['index'], 1)

    def test_author_disambiguates(self):
        results = [
            _row('Dune', 'Frank Herbert', 'audiobook', 0),
            _row('Dune', 'Other Person', 'audiobook', 1),
        ]
        chosen, status = pick_audiobook_search_result(results, 'Dune', 'Herbert, Frank')
        self.assertEqual(status, 'match')
        self.assertEqual(chosen['index'], 0)

    def test_ambiguous_without_author(self):
        results = [
            _row('Dune', 'Frank Herbert', 'audiobook', 0),
            _row('Dune', 'Other Person', 'audiobook', 1),
        ]
        chosen, status = pick_audiobook_search_result(results, 'Dune', '')
        self.assertIsNone(chosen)
        self.assertEqual(status, HOLD_AMBIGUOUS)

    def test_ebook_only_is_not_found(self):
        results = [_row('Dune', 'Frank Herbert', 'ebook', 0)]
        chosen, status = pick_audiobook_search_result(results, 'Dune', 'Frank Herbert')
        self.assertIsNone(chosen)
        self.assertEqual(status, HOLD_NOT_FOUND)

    def test_fuzzy_unique_subtitle(self):
        results = [_row('Dune: Part One', 'Frank Herbert', 'audiobook', 3)]
        chosen, status = pick_audiobook_search_result(results, 'Dune', 'Frank Herbert')
        self.assertEqual(status, 'match')
        self.assertEqual(chosen['index'], 3)


class TestClassifyActions(unittest.TestCase):
    def test_place_hold(self):
        self.assertEqual(
            classify_libby_title_actions(['Place Hold'], ''),
            HOLD_CAN_PLACE,
        )

    def test_already_on_hold(self):
        self.assertEqual(
            classify_libby_title_actions(['Cancel Hold'], "You're number 4 on the wait list"),
            HOLD_ALREADY_ON_HOLD,
        )

    def test_already_borrowed(self):
        self.assertEqual(
            classify_libby_title_actions(['Open Audiobook', 'Return Title'], 'Borrowed until Jan 1'),
            HOLD_ALREADY_BORROWED,
        )

    def test_not_owned(self):
        self.assertEqual(
            classify_libby_title_actions(['Notify Me'], 'Not available from your library'),
            HOLD_NOT_OWNED,
        )

    def test_available_now_borrow_instead(self):
        self.assertEqual(
            classify_libby_title_actions(['Borrow'], ''),
            HOLD_AVAILABLE_NOW,
        )

    def test_ready_to_borrow_whisper_is_not_a_borrow_button(self):
        self.assertEqual(
            classify_libby_title_actions(['Ready to borrow!'], 'Ready to borrow!'),
            HOLD_UNKNOWN,
        )

    def test_unknown_when_empty(self):
        self.assertEqual(classify_libby_title_actions([], ''), HOLD_UNKNOWN)


class TestHoldReady(unittest.TestCase):
    def test_ready(self):
        self.assertTrue(hold_is_ready('Ready to borrow!'))
        self.assertTrue(hold_is_ready('Available now'))

    def test_waiting(self):
        self.assertFalse(hold_is_ready('Available in 3 weeks'))
        self.assertFalse(hold_is_ready('Waiting'))
        self.assertFalse(hold_is_ready(''))


class TestMatchingEntries(unittest.TestCase):
    def test_blank_author_kept_when_nothing_else_matches(self):
        entries = [
            {'title': 'Dune', 'author': ''},
            {'title': 'Other', 'author': 'Someone'},
        ]
        hits = matching_entries(entries, 'Dune', 'Frank Herbert')
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]['title'], 'Dune')

    def test_authored_row_wins(self):
        entries = [
            {'title': 'Dune', 'author': ''},
            {'title': 'Dune', 'author': 'Frank Herbert'},
        ]
        hits = matching_entries(entries, 'Dune', 'Herbert, Frank')
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]['author'], 'Frank Herbert')


if __name__ == '__main__':
    unittest.main()
