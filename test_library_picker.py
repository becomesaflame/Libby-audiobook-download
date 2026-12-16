"""Issue #5: sign-in continues when Libby does not show the "Where do you use your library card?" page.

The fake page copies the real Libby layout seen on 2026-12-16:
- the footer Shelf tab (#footer-nav-shelf) is visible on the sign-in screens too;
- the card-number form shows the card field and, next to it, the PIN field, which is
  visible but disabled until the card number is entered and Next is clicked.
"""
import contextlib
import io
import os
import unittest
from unittest.mock import patch

import libby_download as ld
import test_support  # noqa: F401

CARD = '29999012345678'
PIN = '4321'
CFG = {'LIBRARY': 'Boston Public Library', 'LIBRARY_CARD_NUMBER': CARD, 'LIBBY_PASSWORD': PIN,
       'LIBRARY_SEARCH_RESULT_INDEX': 0, 'LIBRARY_CARD_USAGE_OPTION_INDEX': 0}

LIB_INPUT = '#shibui-form-input-control-0001'
LIB_RESULT = 'button.library-autocomplete-result'
SIGN_IN_CARD = 'button[role="button"]:has-text("Sign In With My Card")'
NEXT = 'button[role="button"]:has-text("Next")'
SIGN_IN = 'button[role="button"]:has-text("Sign In")'
TILES = '.title-list-tiles'


class Loc:
    def __init__(self, page, selector, index=None):
        self.page, self.selector, self.index = page, selector, index

    @property
    def first(self):
        return Loc(self.page, self.selector, 0)

    def nth(self, i):
        return Loc(self.page, self.selector, i)

    def count(self):
        if self.selector == LIB_RESULT:
            return 1
        if self.selector == '.title-list-tiles .title-tile':
            return 3 if self.page.visible(TILES) else 0
        return 1 if self.page.visible(self.selector) else 0

    def is_visible(self):
        return self.page.visible(self.selector)

    def is_enabled(self):
        return self.page.enabled(self.selector)

    def is_editable(self):
        return self.page.visible(self.selector) and self.page.enabled(self.selector)

    def all(self):
        if self.selector == LIB_RESULT:
            return [Loc(self.page, self.selector, 0)]
        if self.selector == ld.CARD_USAGE_PICKER_SELECTOR and self.page.visible(self.selector):
            return [Loc(self.page, self.selector, 0)]
        return []

    def locator(self, _sel):
        return self

    def text_content(self):
        return 'Boston Public Library'

    def inner_text(self, **_kw):
        if self.selector == 'body':
            return 'Loans 3 Holds 2' if self.page.screen in ('shelf', 'done') else 'Sign in'
        return 'Boston Public Library Patrons\nRecommended choice.'

    def click(self, **_kw):
        self.page.click(self.selector)


class SignInPage:
    """Scripted Libby sign-in. after is the screen shown after "Sign In With My Card"."""

    def __init__(self, after):
        self.screen = 'start'
        self.after = after   # 'picker', 'card', 'pin', 'shelf', 'nothing', 'picker_then_pin'
        self.clicks = []
        self.filled = {}
        self.frames = []

    def visible(self, selector):
        s = self.screen
        if selector == ld.CARD_USAGE_PICKER_SELECTOR:
            return s == 'picker'
        if selector == ld.CARD_NUMBER_FIELD_SELECTOR:
            return s == 'card'
        if selector == ld.PIN_FIELD_SELECTOR:
            # Real layout: the PIN field is also shown (disabled) on the card-number form.
            return s in ('card', 'pin')
        if selector == ld.SHELF_NAV_SELECTOR:
            # Real layout: the footer Shelf tab is visible during sign-in as well.
            return True
        if selector == TILES:
            return s in ('shelf', 'done')
        return False

    def enabled(self, selector):
        if selector == ld.PIN_FIELD_SELECTOR:
            return self.screen == 'pin'
        return True

    def goto(self, _url, **_kw):
        pass

    def wait_for_load_state(self, *_a, **_kw):
        pass

    def wait_for_selector(self, selector, **_kw):
        if selector == LIB_RESULT:
            return
        if not self.visible(selector):
            raise ld.PlaywrightTimeoutError(f'Timeout waiting for {selector}')

    def locator(self, selector):
        return Loc(self, selector)

    def fill(self, selector, value):
        if selector == LIB_INPUT:
            self.filled[selector] = value
            return
        if not self.visible(selector) or not self.enabled(selector):
            raise ld.PlaywrightTimeoutError(f'Timeout waiting for {selector} to be editable')
        self.filled[selector] = value

    def click(self, selector, **_kw):
        self.clicks.append(selector)
        if selector == SIGN_IN_CARD:
            self.screen = 'picker' if self.after == 'picker_then_pin' else self.after
        elif selector == ld.CARD_USAGE_PICKER_SELECTOR:
            self.screen = 'pin' if self.after == 'picker_then_pin' else 'card'
        elif selector == NEXT and self.screen == 'card':
            self.screen = 'pin'
        elif selector == SIGN_IN and self.screen == 'pin':
            self.screen = 'shelf'
        elif selector == ld.SHELF_NAV_SELECTOR and self.screen == 'shelf':
            self.screen = 'done'
        elif selector in (NEXT, SIGN_IN):
            raise ld.PlaywrightTimeoutError(f'Timeout clicking {selector} on {self.screen}')
        # Clicking the footer Shelf tab elsewhere does nothing useful.

    def screenshot(self, path=None, **_kw):
        pass

    def content(self):
        return '<html></html>'


class PickerCase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, ld, 'config', ld.config)
        ld.config = dict(CFG)
        env = patch.dict(os.environ, {})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('LIBBY_DEBUG', None)
        for target, value in (('PLAYWRIGHT_TIMEOUT_MS', 50), ('CARD_USAGE_DETECT_TIMEOUT_MS', 50)):
            p = patch.object(ld, target, value)
            p.start()
            self.addCleanup(p.stop)
        for target in ('libby_download.time.sleep', 'libby_download.save_config'):
            p = patch(target)
            p.start()
            self.addCleanup(p.stop)

    def sign_in(self, after):
        page = SignInPage(after)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ok = ld.sign_in_to_libby(page)
        return ok, page, out.getvalue()


class TestDetectStage(PickerCase):
    def stage(self, screen):
        page = SignInPage(screen)
        page.screen = screen
        return ld.detect_card_usage_stage(page, timeout_ms=20, poll_s=0)

    def test_each_stage(self):
        self.assertEqual(self.stage('picker'), 'picker')
        self.assertEqual(self.stage('card'), 'card')
        self.assertEqual(self.stage('pin'), 'pin')
        self.assertEqual(self.stage('shelf'), 'shelf')

    def test_shelf_tab_alone_is_not_signed_in(self):
        # Only the footer Shelf tab is showing: no sign-in form, but no shelf content either.
        self.assertEqual(self.stage('nothing'), 'unknown')

    def test_disabled_pin_next_to_card_field_is_card_stage(self):
        page = SignInPage('card')
        page.screen = 'card'
        self.assertTrue(ld._visible_now(page, ld.PIN_FIELD_SELECTOR))
        self.assertEqual(ld.detect_card_usage_stage(page, timeout_ms=20, poll_s=0), 'card')

    def test_unreadable_page_is_unknown(self):
        class Broken:
            def locator(self, _s):
                raise RuntimeError('closed')
        self.assertEqual(ld.detect_card_usage_stage(Broken(), timeout_ms=0), 'unknown')
        self.assertFalse(ld._visible_now(Broken(), '#x'))


class TestSignInWithoutPicker(PickerCase):
    def test_picker_present_is_used_as_before(self):
        # Regression for the 2026-12-16 live failure: the PIN field is visible but disabled
        # beside the card field, so the card number must still be entered.
        ok, page, out = self.sign_in('picker')
        self.assertTrue(ok, out)
        self.assertIn(ld.CARD_USAGE_PICKER_SELECTOR, page.clicks)
        self.assertIn("Using saved library card usage option: Boston Public Library Patrons", out)
        self.assertEqual(page.filled.get(ld.CARD_NUMBER_FIELD_SELECTOR), CARD)
        self.assertEqual(page.filled.get(ld.PIN_FIELD_SELECTOR), PIN)
        self.assertEqual(page.screen, 'done')

    def test_card_form_directly_after_sign_in_with_card(self):
        ok, page, out = self.sign_in('card')
        self.assertTrue(ok, out)
        self.assertNotIn(ld.CARD_USAGE_PICKER_SELECTOR, page.clicks)
        self.assertIn('went straight to the card number form', out)
        self.assertEqual(page.filled.get(ld.CARD_NUMBER_FIELD_SELECTOR), CARD)
        self.assertEqual(page.filled.get(ld.PIN_FIELD_SELECTOR), PIN)
        self.assertEqual(page.screen, 'done')

    def test_pin_form_directly_skips_card_number(self):
        ok, page, out = self.sign_in('pin')
        self.assertTrue(ok, out)
        self.assertIn('asking for the PIN', out)
        self.assertNotIn(ld.CARD_NUMBER_FIELD_SELECTOR, page.filled)
        self.assertEqual(page.filled.get(ld.PIN_FIELD_SELECTOR), PIN)
        self.assertEqual(page.screen, 'done')

    def test_already_signed_in_goes_to_the_shelf(self):
        ok, page, out = self.sign_in('shelf')
        self.assertTrue(ok, out)
        self.assertIn('already signed in', out)
        self.assertEqual(set(page.filled), {LIB_INPUT})
        self.assertEqual(page.screen, 'done')

    def test_nothing_recognised_still_tries_card_sign_in(self):
        ok, page, out = self.sign_in('nothing')
        # The card form never shows, so sign-in fails at the card field with its own error,
        # not at the picker step, and the footer Shelf tab is not taken as signed in.
        self.assertFalse(ok)
        self.assertIn('No \'Where do you use your library card?\' page appeared. Continuing', out)
        self.assertIn('Could not find or fill the library card number field', out)
        self.assertNotIn('already signed in', out)
        self.assertNotIn('library card usage option', out)

    def test_picker_leading_straight_to_pin_without_next(self):
        ok, page, out = self.sign_in('picker_then_pin')
        self.assertTrue(ok, out)
        self.assertEqual(page.filled.get(ld.PIN_FIELD_SELECTOR), PIN)
        self.assertEqual(page.screen, 'done')

    def test_no_card_or_pin_in_output(self):
        for after in ('picker', 'card', 'pin', 'shelf', 'nothing'):
            _, _, out = self.sign_in(after)
            self.assertNotIn(CARD, out)
            self.assertNotIn(PIN, out.split())


if __name__ == '__main__':
    unittest.main()
