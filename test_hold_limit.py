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


def _cards_read(home_holds, home_limit=10, partners=None):
    cards = {'bpl': {'library': 'Boston Public Library', 'key': 'bpl', 'residency': 'home',
                     'holds': home_holds, 'limit': home_limit, 'titles': []}}
    for key, (name, holds, limit) in (partners or {}).items():
        cards[key] = {'library': name, 'key': key, 'residency': 'visitor',
                      'holds': holds, 'limit': limit, 'titles': []}
    ld.HOLD_CARD_STATE.update(attempted=True, read_ok=True, cards=cards, home='bpl')


def _cards_unread(last_known=None):
    ld.HOLD_CARD_STATE.update(attempted=True, read_ok=False, cards={}, home=None,
                              last_known=dict(last_known or {}))


class TestHoldBudget(unittest.TestCase):
    def setUp(self):
        ld.HOLD_PASS_MEMORY.update(card_limit=None, limit_reached=False)
        _cards_unread()

    def test_stops_at_limit_minus_reserve(self):
        with redirect_stdout(io.StringIO()):
            _cards_read(13, 15)
            self.assertTrue(ld.HoldBudget(13, 15, 1)())
            for n in (14, 17, 19):
                _cards_read(n, 15)
                self.assertFalse(ld.HoldBudget(n, 15, 1)())

    def test_unknown_count_does_not_place(self):
        with redirect_stdout(io.StringIO()) as out:
            self.assertFalse(ld.HoldBudget(None, 15, 1)())
        self.assertIn('not known', out.getvalue())

    def test_card_limit_is_the_lower_limit(self):
        _cards_read(8, 15)
        b = ld.HoldBudget(8, 15, 1)
        b.note_card_counts((8, 10))
        with redirect_stdout(io.StringIO()):
            self.assertTrue(b())
            b.note_card_counts((9, 10))
            self.assertFalse(b())
        # Remembered for later books in the same pass.
        self.assertEqual(ld.HoldBudget(9, 15, 1).limit, 10)

    def test_placed_holds_raise_the_count(self):
        _cards_read(12, 15)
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
        _cards_read(5)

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
        _cards_read(17, 15)
        page = HoldSheetPage(None)
        self.assertEqual(self.confirm(page, ld.HoldBudget(17, 15, 1)), ld.CIRC_HOLD_RESERVED)

    def test_unknown_everywhere_does_not_confirm(self):
        _cards_unread()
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
        _cards_read(5, 15)
        seen = self.guard_for((5, 15))
        self.assertNotIn('error', seen)
        self.assertTrue(seen['allowed'])

    def test_unreadable_shelf_blocks(self):
        _cards_unread()
        ld.HOLD_PASS_MEMORY.update(card_limit=None, limit_reached=False)
        seen = self.guard_for(None)
        self.assertNotIn('error', seen)
        self.assertFalse(seen['allowed'])


class ScreenPage:
    """A hold screen: BPL confirm sheet, partner Checking screen, or partner hold sheet."""

    def __init__(self, kind='bpl', partner='CW MARS', holds=None):
        self.kind = kind
        self.partner = partner
        self.holds = holds
        self.clicks = []

    def value_for(self, selector):
        if 'library-card-spoken-counts' in selector:
            return f'3 of 10 loans {self.holds}' if self.holds else ''
        if 'circ-confirm-button' in selector:
            return self.kind in ('bpl', 'partner_sheet')
        if 'Continue' in selector:
            return self.kind == 'partner_checking'
        if selector == 'body':
            if self.kind == 'partner_checking':
                return (f'Checking A Book Back This title is at {self.partner} . You can request it with your '
                        'Boston Public Library card! Continue')
            if self.kind == 'partner_sheet':
                return (f'Placing a hold A Book Loading… Back {self.partner} Access to this title is provided in '
                        'partnership with Boston Public Library. Place Hold')
            return f'Placing a hold A Book Boston Public Library {self.holds or ""}'
        return None

    def locator(self, selector):
        return FakeLocator(self, selector)

    def wait_for_load_state(self, *a, **k):
        pass


class TestCardLimits(unittest.TestCase):
    def setUp(self):
        ld.HOLD_PASS_MEMORY.update(card_limit=None, limit_reached=False)
        _cards_unread()

    def confirm(self, page, guard):
        with patch('libby_download.time.sleep', _no_sleep), redirect_stdout(io.StringIO()):
            return ld._confirm_circ_action(page, 'hold', hold_guard=guard)

    # -- fallback when the card data cannot be read --
    def test_fallback_uses_last_known_limit_minus_one(self):
        _cards_unread({'bpl': {'library': 'Boston Public Library', 'limit': 10, 'residency': 'home'}})
        with redirect_stdout(io.StringIO()):
            self.assertTrue(ld.HoldBudget(8, 15, 1)())
            self.assertFalse(ld.HoldBudget(9, 15, 1)())
            self.assertFalse(ld.HoldBudget(10, 15, 1)())

    def test_fallback_never_uses_the_config_limit_alone(self):
        # Configured 15, but the card's real limit is unknown and nothing saved: no hold.
        _cards_unread()
        with redirect_stdout(io.StringIO()):
            self.assertFalse(ld.HoldBudget(0, 15, 1)())

    def test_read_card_count_beats_inflated_shelf_count(self):
        _cards_read(5, 10)
        with redirect_stdout(io.StringIO()):
            self.assertTrue(ld.HoldBudget(17, 15, 1)())
        _cards_read(9, 10)
        with redirect_stdout(io.StringIO()):
            self.assertFalse(ld.HoldBudget(3, 15, 1)())

    def test_config_limit_still_caps_a_larger_card_limit(self):
        _cards_read(14, 20)
        with redirect_stdout(io.StringIO()):
            self.assertFalse(ld.HoldBudget(14, 15, 1)())

    # -- opening the hold screen --
    def test_full_home_card_still_opens_the_hold_screen(self):
        _cards_read(10, 10)
        b = ld.HoldBudget(10, 15, 1)
        with redirect_stdout(io.StringIO()):
            self.assertFalse(b())
            self.assertTrue(b.may_open_hold())

    def test_already_held_tile_is_not_clicked(self):
        _cards_read(3, 10)
        b = ld.HoldBudget(3, 15, 1)
        b.already_held = True
        with redirect_stdout(io.StringIO()):
            self.assertFalse(b.may_open_hold())

    # -- home card confirm --
    def test_bpl_confirm_blocked_when_home_card_full(self):
        _cards_read(10, 10)
        page = ScreenPage('bpl', holds='10 of 10 holds')
        self.assertEqual(self.confirm(page, ld.HoldBudget(10, 15, 1)), ld.CIRC_HOLD_RESERVED)
        self.assertNotIn('circ-confirm-button', page.clicks)

    # -- partner library holds use the partner card's own counts --
    def test_partner_continue_allowed_when_bpl_full_and_partner_has_room(self):
        _cards_read(10, 10, {'cwmars': ('CW MARS', 1, 10)})
        page = ScreenPage('partner_checking', 'CW MARS')
        self.assertEqual(self.confirm(page, ld.HoldBudget(10, 15, 1)), ld.CIRC_NO_CONFIRM)
        self.assertTrue(any('Continue' in c for c in page.clicks))

    def test_partner_continue_blocked_when_partner_card_full(self):
        _cards_read(2, 10, {'cwmars': ('CW MARS', 9, 10)})
        page = ScreenPage('partner_checking', 'CW MARS')
        self.assertEqual(self.confirm(page, ld.HoldBudget(2, 15, 1)), ld.CIRC_HOLD_RESERVED)
        self.assertEqual(page.clicks, [])

    def test_partner_sheet_confirm_uses_partner_counts(self):
        _cards_read(10, 10, {'minuteman': ('Minuteman Library Network', 2, 5)})
        page = ScreenPage('partner_sheet', 'Minuteman Library Network')
        self.assertEqual(self.confirm(page, ld.HoldBudget(10, 15, 1)), ld.CIRC_CONFIRMED)
        _cards_read(1, 10, {'minuteman': ('Minuteman Library Network', 4, 5)})
        page = ScreenPage('partner_sheet', 'Minuteman Library Network')
        self.assertEqual(self.confirm(page, ld.HoldBudget(1, 15, 1)), ld.CIRC_HOLD_RESERVED)
        self.assertEqual(page.clicks, [])

    def test_partner_without_known_card_is_not_continued(self):
        _cards_read(1, 10)
        page = ScreenPage('partner_checking', 'SAILS Library Network')
        self.assertEqual(self.confirm(page, ld.HoldBudget(1, 15, 1)), ld.CIRC_HOLD_RESERVED)
        self.assertEqual(page.clicks, [])

    def test_partner_placed_hold_raises_partner_count_only(self):
        _cards_read(5, 10, {'cwmars': ('CW MARS', 1, 10)})
        b = ld.HoldBudget(5, 15, 1)
        b.pending = ('partner', 'CW MARS')
        b.note_placed()
        self.assertEqual(ld.HOLD_CARD_STATE['cards']['cwmars']['holds'], 2)
        self.assertEqual(ld.HOLD_CARD_STATE['cards']['bpl']['holds'], 5)

    # -- reading the card data --
    def test_read_card_hold_limits_parses_home_and_visitor_cards(self):
        class Page:
            def evaluate(self, _js):
                return {'library': 'bpl', 'cards': [
                    {'residency': 'home', 'library': 'Boston Public Library', 'key': 'bpl',
                     'count': 10, 'limit': 10, 'titles': ['A']},
                    {'residency': 'visitor', 'library': 'CW MARS', 'key': 'cwmars',
                     'count': None, 'limit': 8, 'titles': ['B', 'C']},
                ]}
        result = ld.read_card_hold_limits(Page())
        self.assertEqual(result['home'], 'bpl')
        self.assertEqual(result['cards']['bpl']['limit'], 10)
        self.assertEqual(result['cards']['cwmars']['holds'], 2)

    def test_read_card_hold_limits_none_when_unavailable(self):
        class Page:
            def evaluate(self, _js):
                return {'error': 'no patron data'}
        self.assertIsNone(ld.read_card_hold_limits(Page()))
        self.assertIsNone(ld.read_card_hold_limits(object()))

    def test_learned_limits_are_saved_once_per_pass(self):
        class Page:
            calls = 0

            def evaluate(self, _js):
                Page.calls += 1
                return {'library': 'bpl', 'cards': [
                    {'residency': 'home', 'library': 'Boston Public Library', 'key': 'bpl',
                     'count': 10, 'limit': 10, 'titles': []}]}
        ld.begin_hold_pass({})
        with redirect_stdout(io.StringIO()):
            learned = ld.ensure_card_hold_limits(Page(), 10)
            again = ld.ensure_card_hold_limits(Page(), 10)
        self.assertEqual(learned['bpl']['limit'], 10)
        self.assertIsNone(again)
        self.assertEqual(Page.calls, 1)
        self.assertTrue(ld.HOLD_CARD_STATE['read_ok'])


class TestRetryPassesGuard(unittest.TestCase):
    def test_retry_confirm_gets_the_hold_guard(self):
        seen = {}

        def confirm(page, verb, hold_guard=None):
            seen['guard'] = hold_guard
            return ld.CIRC_HOLD_RESERVED

        class Page:
            pass
        guard = ld.HoldBudget(1, 15, 1)
        with patch('libby_download.circ_error_visible', return_value=True), \
                patch('libby_download._first_visible', return_value=FakeLocator(HoldSheetPage(), 'x')), \
                patch('libby_download._settle'), \
                patch('libby_download._confirm_circ_action', side_effect=confirm), \
                redirect_stdout(io.StringIO()):
            result = ld.retry_after_circ_error(Page(), 'hold', 2, hold_guard=guard)
        self.assertIs(seen['guard'], guard)
        self.assertEqual(result, ld.CIRC_HOLD_RESERVED)


if __name__ == '__main__':
    unittest.main()
