"""Hold-limit guard: the shelf count is read once on the shelf and carried forward."""
import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import libby_download as ld
import libby_sync as ls


def _no_sleep(*_a, **_k):
    return None


class FakeLocator:
    def __init__(self, page, selector):
        self.page = page
        self.selector = selector

    def count(self):
        value = self.page.value_for(self.selector)
        if isinstance(value, bool):
            return 1 if value else 0
        if isinstance(value, int):
            return value
        return 1 if value else 0

    @property
    def first(self):
        return self

    def nth(self, _i):
        return self

    def is_visible(self):
        return bool(self.page.value_for(self.selector))

    def text_content(self):
        value = self.page.value_for(self.selector)
        return '' if value is None else str(value)

    def inner_text(self, **_k):
        return self.text_content()

    def click(self, timeout=None):
        self.page.clicks.append(self.selector)

    def scroll_into_view_if_needed(self):
        pass


class ShelfOrSearchPage:
    """on_shelf=True shows the shelf nav count; otherwise it is a search page with no hold tiles."""

    def __init__(self, on_shelf, holds=0, body=''):
        self.on_shelf = on_shelf
        self.holds = holds
        self.body = body

    def value_for(self, selector):
        if 'collation-nav-holds-count' in selector:
            return str(self.holds) if self.on_shelf else None
        if 'data-tile-class_hold' in selector:
            return self.holds if self.on_shelf else 0
        if selector == 'body':
            return self.body
        return None

    def locator(self, selector):
        return FakeLocator(self, selector)


class HoldSheetPage:
    def __init__(self, holds=None, screen='confirm'):
        self.holds = holds  # e.g. '9 of 10 holds' or None
        self.screen = screen
        self.clicks = []

    def value_for(self, selector):
        if 'library-card-spoken-counts' in selector:
            return f'3 of 10 loans {self.holds}' if self.holds else '3 of 10 loans'
        if 'circ-confirm-button' in selector:
            return self.screen == 'confirm'
        if 'Try Again' in selector:
            return self.screen == 'limit'
        if selector == 'body':
            if self.screen == 'limit':
                return ("Something didn't work. You've reached your holds limit for this card. "
                        'To place a hold on this title, you must cancel another hold. Try Again')
            return f'Placing a hold {self.holds or ""}'
        return None

    def locator(self, selector):
        return FakeLocator(self, selector)

    def wait_for_load_state(self, *a, **k):
        pass


class TestShelfHoldCounts(unittest.TestCase):
    def test_search_page_reads_zero_holds(self):
        # This is the old bug: re-reading on the search page gives 0, not the shelf count.
        self.assertEqual(ld.shelf_hold_counts(ShelfOrSearchPage(False))[0], 0)
        self.assertEqual(ld.shelf_hold_counts(ShelfOrSearchPage(True, 17))[0], 17)


class TestHoldBudget(unittest.TestCase):
    def setUp(self):
        ld.HOLD_PASS_MEMORY.update(card_limit=None, limit_reached=False)

    def test_stops_at_limit_minus_reserve(self):
        with redirect_stdout(io.StringIO()):
            self.assertTrue(ld.HoldBudget(13, 15, 1)())
            self.assertFalse(ld.HoldBudget(14, 15, 1)())
            self.assertFalse(ld.HoldBudget(17, 15, 1)())
            self.assertFalse(ld.HoldBudget(19, 15, 1)())

    def test_unknown_count_does_not_place(self):
        with redirect_stdout(io.StringIO()) as out:
            self.assertFalse(ld.HoldBudget(None, 15, 1)())
        self.assertIn('could not be read', out.getvalue())

    def test_card_limit_is_the_lower_limit(self):
        b = ld.HoldBudget(8, 15, 1)
        b.note_card_counts((8, 10))
        with redirect_stdout(io.StringIO()):
            self.assertTrue(b())
            b.note_card_counts((9, 10))
            self.assertFalse(b())
        # Remembered for later books in the same pass.
        self.assertEqual(ld.HoldBudget(9, 15, 1).limit, 10)

    def test_placed_holds_raise_the_count(self):
        b = ld.HoldBudget(12, 15, 1)
        b.note_placed()
        b.note_placed()
        with redirect_stdout(io.StringIO()):
            self.assertFalse(b())

    def test_limit_refusal_blocks_later_holds(self):
        b = ld.HoldBudget(3, 15, 1)
        b.note_limit_reached()
        with redirect_stdout(io.StringIO()):
            self.assertFalse(b())
            self.assertFalse(ld.HoldBudget(3, 15, 1)())


class TestHoldSheet(unittest.TestCase):
    def setUp(self):
        ld.HOLD_PASS_MEMORY.update(card_limit=None, limit_reached=False)

    def confirm(self, page, guard):
        with patch('libby_download.time.sleep', _no_sleep), redirect_stdout(io.StringIO()):
            return ld._confirm_circ_action(page, 'hold', hold_guard=guard)

    def test_card_count_at_reserve_blocks(self):
        page = HoldSheetPage('9 of 10 holds')
        self.assertEqual(self.confirm(page, ld.HoldBudget(5, 15, 1)), ld.CIRC_HOLD_RESERVED)
        self.assertNotIn('circ-confirm-button', page.clicks)

    def test_card_count_below_reserve_confirms(self):
        page = HoldSheetPage('8 of 10 holds')
        self.assertEqual(self.confirm(page, ld.HoldBudget(5, 15, 1)), ld.CIRC_CONFIRMED)

    def test_budget_from_shelf_blocks_even_without_card_counts(self):
        page = HoldSheetPage(None)
        self.assertEqual(self.confirm(page, ld.HoldBudget(17, 15, 1)), ld.CIRC_HOLD_RESERVED)

    def test_unknown_everywhere_does_not_confirm(self):
        page = HoldSheetPage(None)
        self.assertEqual(self.confirm(page, ld.HoldBudget(None, 15, 1)), ld.CIRC_HOLD_RESERVED)

    def test_holds_limit_screen_is_a_refusal_not_a_retry(self):
        page = HoldSheetPage(None, screen='limit')
        guard = ld.HoldBudget(5, 15, 1)
        self.assertEqual(self.confirm(page, guard), ld.CIRC_HOLDS_LIMIT)
        self.assertTrue(guard.limit_reached)
        self.assertEqual(page.clicks, [])


class TestSyncGuardUsesShelfCount(unittest.TestCase):
    """The guard handed to place_audiobook_hold must use the count read on the shelf."""

    def guard_for(self, shelf_counts):
        seen = {}

        def place(page, title, author='', allow_borrow=True, hold_guard=None):
            # Simulate being on the search page: a fresh shelf read would say 0.
            seen['guard'] = hold_guard
            with redirect_stdout(io.StringIO()):
                seen['allowed'] = hold_guard()
            return {'status': ld.HOLD_DEFERRED_HOLDS, 'title': title, 'author': author}

        state = ls.empty_sync_state() if hasattr(ls, 'empty_sync_state') else {}
        with redirect_stdout(io.StringIO()), \
                patch('libby_sync.navigate_to_shelf', return_value=True), \
                patch('libby_sync._loan_entries', return_value=[]), \
                patch('libby_sync._collect_hold_entries', return_value=[]), \
                patch('libby_sync.count_shelf_loans', return_value=2), \
                patch('libby_sync.shelf_hold_counts', return_value=shelf_counts), \
                patch('libby_sync.place_audiobook_hold', side_effect=place), \
                patch('libby_sync.decide_sync_action', return_value=('place_hold', 'k', None)), \
                patch('libby_sync.lookup_finished', return_value=None), \
                patch('libby_sync.lookup_history', return_value=None), \
                patch('libby_sync.save_sync_state'):
            try:
                ls._sync_one_book_claimed(object(), 'Some Book', 'Some Author', state, '/tmp/none.json',
                                          {'placed': 0, 'deferred': 0, 'failed': 0})
            except Exception as exc:  # reported in the assertion message
                seen['error'] = repr(exc)
        return seen

    def test_full_shelf_blocks(self):
        ld.HOLD_PASS_MEMORY.update(card_limit=None, limit_reached=False)
        seen = self.guard_for((17, None))
        self.assertNotIn('error', seen)
        self.assertFalse(seen['allowed'])

    def test_room_on_shelf_allows(self):
        ld.HOLD_PASS_MEMORY.update(card_limit=None, limit_reached=False)
        seen = self.guard_for((5, 15))
        self.assertNotIn('error', seen)
        self.assertTrue(seen['allowed'])

    def test_unreadable_shelf_blocks(self):
        ld.HOLD_PASS_MEMORY.update(card_limit=None, limit_reached=False)
        seen = self.guard_for(None)
        self.assertNotIn('error', seen)
        self.assertFalse(seen['allowed'])


if __name__ == '__main__':
    unittest.main()
