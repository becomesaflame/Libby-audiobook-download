"""Unit tests for Goodreads shelf parsing and harvest decisions."""
import os
import unittest

from goodreads_shelf import (
    GoodreadsFeedError,
    cmd_list_goodreads,
    format_shelf_report,
    goodreads_settings_from_config,
    normalize_goodreads_user_id,
    parse_goodreads_rss,
    parse_goodreads_shelf_count,
    parse_goodreads_widget,
    fetch_goodreads_shelf,
    fetch_want_to_read,
)


FIXTURES = os.path.join(os.path.dirname(__file__), 'fixtures')


def _read(name):
    with open(os.path.join(FIXTURES, name), 'r', encoding='utf-8') as handle:
        return handle.read()


def _widget_js(books, widget_id='t'):
    chunks = []
    for book in books:
        title = book['title']
        review_id = book['review_id']
        author = book.get('author', '')
        book_id = book.get('book_id', '1')
        chunks.append(
            f'<div class="gr_custom_each_container_{widget_id}">'
            f'<div class="gr_custom_title_{widget_id}">'
            f'<a href="https://www.goodreads.com/review/show/{review_id}">{title}</a>'
            f'</div>'
            f'<div class="gr_custom_author_{widget_id}">'
            f'by <a href="https://www.goodreads.com/author/show/1">{author}</a>'
            f'</div>'
            f'<img src="https://i.gr-assets.com/images/books/1l/{book_id}._SY75_.jpg" />'
            f'</div>'
        )
    html = '<div>' + ''.join(chunks) + '</div>'
    escaped = (
        html.replace('\\', '\\\\')
        .replace("'", "\\'")
        .replace('\n', '\\n')
    )
    return "var widget_code = '" + escaped + "'\n"


class TestSettings(unittest.TestCase):
    def test_defaults(self):
        settings = goodreads_settings_from_config({})
        self.assertEqual(settings['method'], 'widget')
        self.assertEqual(settings['shelf'], 'to-read')
        self.assertEqual(settings['user_id'], '')

    def test_user_id_from_profile_url(self):
        settings = goodreads_settings_from_config({
            'GOODREADS_USER_ID': 'https://www.goodreads.com/user/show/42-example',
            'GOODREADS_SHELF': 'to-read',
            'GOODREADS_METHOD': 'RSS',
        })
        self.assertEqual(settings['user_id'], '42')
        self.assertEqual(settings['method'], 'rss')

    def test_rejects_non_numeric_id(self):
        with self.assertRaises(GoodreadsFeedError):
            normalize_goodreads_user_id('not-a-user')


class TestRssFixture(unittest.TestCase):
    def test_parses_title_and_author(self):
        books = parse_goodreads_rss(_read('goodreads_to_read.rss'))
        self.assertEqual(len(books), 2)
        self.assertEqual(books[0]['title'], 'The Left Hand of Darkness')
        self.assertEqual(books[0]['author'], 'Ursula K. Le Guin')
        self.assertEqual(books[0]['book_id'], '18423')
        self.assertEqual(books[1]['title'], 'Dune')
        self.assertEqual(books[1]['author'], 'Frank Herbert')

    def test_html_is_not_a_feed(self):
        with self.assertRaises(GoodreadsFeedError):
            parse_goodreads_rss('<!DOCTYPE html><html><title>Page not found</title></html>')


class TestWidgetFixture(unittest.TestCase):
    def test_decodes_goodreads_js_escapes(self):
        books = parse_goodreads_widget(_read('goodreads_widget_sample.js'))
        self.assertEqual(
            [(book['title'], book['author'], book['review_id'], book['book_id']) for book in books],
            [
                ('Dune', 'Frank Herbert', '111', '44767458'),
                ("Wizard's First Rule", 'Terry Goodkind', '222', '53'),
            ],
        )


class TestProfileCount(unittest.TestCase):
    def test_shelf_count_not_confused_with_another_shelf(self):
        html = _read('goodreads_profile_snippet.html')
        self.assertEqual(parse_goodreads_shelf_count(html, '42', 'to-read'), 871)
        self.assertEqual(parse_goodreads_shelf_count(html, '42', 'read'), 1663)
        self.assertIsNone(parse_goodreads_shelf_count(html, '42', 'currently-reading'))


class TestHarvest(unittest.TestCase):
    def test_small_shelf_stops_after_one_widget_window(self):
        calls = []

        def get(url):
            calls.append(url)
            if '/user/show/' in url:
                return 200, _read('goodreads_profile_snippet.html').replace('(871)', '(2)')
            return 200, _widget_js([
                {'title': 'Dune', 'author': 'Frank Herbert', 'review_id': '1'},
                {'title': 'Wicked', 'author': 'Gregory Maguire', 'review_id': '2'},
            ])

        result = fetch_goodreads_shelf('42', get=get, pause_seconds=0, max_requests=10)
        self.assertTrue(result['complete'])
        self.assertEqual(result['shelf_count'], 2)
        self.assertEqual([book['title'] for book in result['books']], ['Dune', 'Wicked'])
        widget_calls = [url for url in calls if 'custom_widget' in url]
        self.assertEqual(len(widget_calls), 1)
        self.assertIn('shelf=to-read', widget_calls[0])
        self.assertIn('show_author=1', widget_calls[0])
        self.assertIn('widget_id=', widget_calls[0])

    def test_large_shelf_walks_sorts_and_dedupes(self):
        def get(url):
            if '/user/show/' in url:
                return 200, '<a href="/review/list/7?shelf=to-read">to-read (3)</a>'
            if 'sort=date_added' in url and 'order=d' in url:
                return 200, _widget_js([
                    {'title': 'Dune', 'author': 'Frank Herbert', 'review_id': '1'},
                    {'title': 'Dune', 'author': 'Frank Herbert', 'review_id': '1'},
                ])
            if 'sort=date_added' in url and 'order=a' in url:
                return 200, _widget_js([
                    {'title': 'Dune', 'author': 'Frank Herbert', 'review_id': '1'},
                    {'title': 'Kindred', 'author': 'Octavia E. Butler', 'review_id': '9'},
                ])
            return 200, _widget_js([
                {'title': 'Wicked', 'author': 'Gregory Maguire', 'review_id': '4'},
            ])

        result = fetch_goodreads_shelf('7', get=get, pause_seconds=0, max_requests=10)
        self.assertEqual(
            [book['title'] for book in result['books']],
            ['Dune', 'Kindred', 'Wicked'],
        )
        self.assertTrue(result['complete'])
        self.assertEqual(result['shelf_count'], 3)

    def test_incomplete_when_budget_runs_out(self):
        def get(url):
            if '/user/show/' in url:
                return 200, '<a href="/review/list/7?shelf=to-read">to-read (50)</a>'
            return 200, _widget_js([
                {'title': 'Only One', 'author': 'A', 'review_id': '1'},
            ])

        result = fetch_goodreads_shelf('7', get=get, pause_seconds=0, max_requests=2)
        self.assertFalse(result['complete'])
        self.assertEqual(len(result['books']), 1)

    def test_rss_404_explains_the_widget_fallback(self):
        def get(url):
            return 404, '<!DOCTYPE html><html><title>Page not found</title></html>'

        with self.assertRaises(GoodreadsFeedError) as caught:
            fetch_goodreads_shelf('42', method='rss', get=get, pause_seconds=0)
        self.assertIn('widget', str(caught.exception))
        self.assertIn('2020', str(caught.exception))

    def test_rss_pagination_with_fixture_pages(self):
        page_one = _read('goodreads_to_read.rss')
        page_two = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel>
          <item><title>Kindred</title><author_name>Octavia E. Butler</author_name><book_id>60931</book_id></item>
        </channel></rss>"""
        # Force a full page so the client asks for page 2. Pad the fixture.
        items = []
        for i in range(98):
            items.append(
                f'<item><title>Extra {i}</title><author_name>Author {i}</author_name>'
                f'<book_id>{1000 + i}</book_id></item>'
            )
        split_at = page_one.rfind('</channel>')
        page_one_full = page_one[:split_at] + ''.join(items) + page_one[split_at:]

        def get(url):
            # Match the page query param, not the "page" inside per_page=100.
            if 'page=2&' in url or url.endswith('page=2'):
                return 200, page_two
            if 'page=1&' in url or url.endswith('page=1'):
                return 200, page_one_full
            return 200, '<rss version="2.0"><channel></channel></rss>'

        result = fetch_goodreads_shelf('42', method='rss', get=get, pause_seconds=0)
        titles = [book['title'] for book in result['books']]
        self.assertIn('The Left Hand of Darkness', titles)
        self.assertIn('Kindred', titles)
        self.assertTrue(result['complete'])

    def test_missing_user_id(self):
        with self.assertRaises(GoodreadsFeedError):
            fetch_want_to_read({}, get=lambda url: (200, ''), pause_seconds=0)


class TestListCommand(unittest.TestCase):
    def test_missing_user_id_is_exit_3(self):
        text, code = cmd_list_goodreads({})
        self.assertEqual(code, 3)
        self.assertIn('GOODREADS_USER_ID', text)

    def test_uses_injected_fetch(self):
        def fetch(_config):
            return {
                'books': [{'title': 'Dune', 'author': 'Frank Herbert'}],
                'shelf_count': 1,
                'complete': True,
                'method': 'widget',
            }

        text, code = cmd_list_goodreads({'GOODREADS_USER_ID': '1'}, fetch=fetch)
        self.assertEqual(code, 0)
        self.assertIn('Dune — Frank Herbert', text)


class TestReport(unittest.TestCase):
    def test_incomplete_exit_code(self):
        text, code = format_shelf_report({
            'books': [{'title': 'Dune', 'author': 'Frank Herbert'}],
            'shelf_count': 10,
            'complete': False,
            'method': 'widget',
        })
        self.assertEqual(code, 4)
        self.assertIn('Dune — Frank Herbert', text)
        self.assertIn('incomplete', text)

    def test_complete_exit_code(self):
        _text, code = format_shelf_report({
            'books': [],
            'shelf_count': 0,
            'complete': True,
            'method': 'widget',
        })
        self.assertEqual(code, 0)


if __name__ == '__main__':
    unittest.main()
