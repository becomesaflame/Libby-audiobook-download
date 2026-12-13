"""navigate_to_shelf from screens that have no footer (hold / borrow confirmation)."""
import unittest
from unittest.mock import patch

import libby_download as ld


class _Loc:
    def __init__(self, page, name):
        self.page, self.name = page, name

    @property
    def first(self):
        return self

    def count(self):
        return 1 if self.name in self.page.present else 0

    def is_visible(self):
        return self.name in self.page.present

    def click(self, timeout=None):
        self.page.clicked.append(self.name)
        if self.name in self.page.on_click_goes_to_shelf:
            self.page.shelf = True

    def scroll_into_view_if_needed(self):
        pass


class FakePage:
    def __init__(self, present=(), shelf=False, click_reaches_shelf=()):
        self.present = set(present)
        self.shelf = shelf
        self.clicked = []
        self.visited = []
        self.on_click_goes_to_shelf = set(click_reaches_shelf)

    def locator(self, selector):
        return _Loc(self, selector)

    def goto(self, url, **kwargs):
        self.visited.append(url)
        self.shelf = True

    def wait_for_load_state(self, *a, **k):
        pass


def _run(page, key='bpl'):
    with patch.object(ld, 'close_audiobook_player', return_value=False), \
            patch.object(ld, 'wait_for_shelf_ready', side_effect=lambda p, **k: p.shelf), \
            patch.object(ld, 'save_debug_screenshot'), patch.object(ld, 'save_snapshot'), \
            patch.object(ld, 'current_library_key', return_value=key), \
            patch.object(ld.time, 'sleep'):
        return ld.navigate_to_shelf(page)


class TestNavigateToShelf(unittest.TestCase):
    def test_footer_tab_when_present(self):
        page = FakePage(present={'#footer-nav-shelf'}, click_reaches_shelf={'#footer-nav-shelf'})
        self.assertTrue(_run(page))
        self.assertEqual(page.clicked, ['#footer-nav-shelf'])
        self.assertEqual(page.visited, [])

    def test_go_to_shelf_link_on_confirmation_screen(self):
        sel = 'button:text-is("Go To Shelf")'
        page = FakePage(present={sel}, click_reaches_shelf={sel})
        self.assertTrue(_run(page))
        self.assertEqual(page.clicked, [sel])
        self.assertEqual(page.visited, [])

    def test_direct_url_when_nothing_to_click(self):
        page = FakePage()
        self.assertTrue(_run(page))
        self.assertEqual(page.visited, ['https://libbyapp.com/shelf/bpl'])

    def test_direct_url_without_key(self):
        page = FakePage()
        self.assertTrue(_run(page, key=''))
        self.assertEqual(page.visited, ['https://libbyapp.com/shelf'])

    def test_click_that_does_not_reach_shelf_falls_back_to_url(self):
        page = FakePage(present={'#footer-nav-shelf'})  # click does nothing
        self.assertTrue(_run(page))
        self.assertEqual(page.visited, ['https://libbyapp.com/shelf/bpl'])


if __name__ == '__main__':
    unittest.main()
