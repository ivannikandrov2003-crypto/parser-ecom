import os
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest.mock import AsyncMock, MagicMock, patch

from app.backend.collection import CollectionResult, collect_route, collect_source
from app.backend.source_input import SourceRoute, prepare_article, read_source, source_routes
from app.backend.telegram_input import TDLib, preview_articles, telegram_message_text
from app.backend.web_sources import html_date, html_entries
from app.backend.parser import FeedArticle, FeedResponse, FetchError


DATE = datetime(2026, 12, 9, 15, tzinfo=timezone.utc)
ARTICLE_URL = "https://news.example/press/release"
FEED = SourceRoute("rss", "https://news.example/rss")
HTML = SourceRoute("html", "https://news.example/press", r"^/press/[^/]+$")
PAGE = FeedResponse(b"""
    <script type="application/ld+json">
      {"@graph": [{"@type": "NewsArticle", "datePublished": "2026-12-09T18:00:00+03:00",
        "articleBody": "Public release text.", "headline": "New release"}]}
    </script><h1>New release</h1>
    """, ARTICLE_URL)


class SourceInputTest(unittest.TestCase):
    def test_includes_all_sources_and_orders_fallbacks(self):
        routes = source_routes()
        self.assertEqual(len(routes), 35)
        self.assertEqual([r.method for r in routes["ВкусВилл"]], ["tdlib", "telegram-web"])
        self.assertEqual([r.method for r in routes["Т–Ж"]], ["rss", "html", "playwright"])
        self.assertEqual([r.method for r in routes["Магнит"]], ["html", "playwright"])

    def test_html_list_uses_only_article_links_from_the_site(self):
        response = FeedResponse("""
            <nav><a href="/press">Новости</a></nav>
            <article><a href="/press/release#top">Первый релиз</a><time>9 декабря 2026 г. в 18:00</time></article>
            <li><a href="/press/next">Второй релиз</a></li>
            <a href="/press/release">Дубликат</a>
            <a href="https://other.example/press/release">Посторонняя ссылка</a>
            """.encode(), HTML.url)
        first, second = html_entries("Пример", response, HTML.argument)
        self.assertEqual((first.title, first.url, first.published_at), ("Первый релиз", ARTICLE_URL, DATE))
        self.assertIsNone(second.published_at)

    def test_press_center_dates_may_use_a_two_digit_year(self):
        self.assertEqual(html_date("09.12.26, 18:00"), DATE)

    def test_prefers_full_article_and_reads_date_from_article_metadata(self):
        entry = FeedArticle("New Retail", "New release", ARTICLE_URL, None, "A shorter text")
        with patch("app.backend.source_input.fetch_page", return_value=PAGE):
            article = prepare_article(entry)
        self.assertEqual((article.text, article.published_at, article.is_excerpt), ("Public release text.", DATE, False))

    def test_rss_excerpt_only_after_article_failure(self):
        with patch("app.backend.source_input.fetch_page", side_effect=FetchError("HTTP 503", status=503)):
            entry = FeedArticle("New Retail", "Заголовок", ARTICLE_URL, DATE, "Текст анонса со страницы RSS")
            article = prepare_article(entry)
            self.assertTrue(article.is_excerpt)
            self.assertEqual(article.text, entry.excerpt)
            title_only = FeedArticle("New Retail", "Заголовок", ARTICLE_URL, DATE, " заголовок ")
            with self.assertRaises(FetchError):
                prepare_article(title_only)
            with self.assertRaises(FetchError):
                prepare_article(FeedArticle("Прочий источник", entry.title, entry.url, DATE, entry.excerpt))

    def test_reads_real_rss_xml_before_using_its_excerpt(self):
        xml = """<rss version="2.0"><channel><item><title>New release</title>
          <link>https://news.example/press/release</link><pubDate>Wed, 09 Dec 2026 15:00:00 GMT</pubDate>
          <description><![CDATA[<p>A public excerpt.</p>]]></description></item></channel></rss>"""
        with patch("app.backend.parser.fetch_page", return_value=FeedResponse(xml.encode(), FEED.url)):
            entry, = read_source("New Retail", FEED)
        self.assertEqual((entry.published_at, entry.excerpt), (DATE, "A public excerpt."))

    def test_reads_telegram_preview_without_fetching_post_as_an_article(self):
        entries = preview_articles("RWB", "rwb_press_service", """
            <div class="tgme_widget_message" data-post="rwb_press_service/123">
              <div class="tgme_widget_message_text">Новость RWB<br>Текст сообщения</div>
              <time datetime="2026-12-09T15:00:00+00:00"></time>
            </div>
            <div class="tgme_widget_message" data-post="wrong_channel/123">
              <div class="tgme_widget_message_text">Чужой пост</div>
              <time datetime="2026-12-09T15:00:00+00:00"></time>
            </div>
            """)
        entry, = entries
        self.assertEqual((entry.title, entry.url), ("Новость RWB", "https://t.me/rwb_press_service/123"))
        with patch("app.backend.source_input.fetch_page") as fetch:
            article = prepare_article(entry)
        fetch.assert_not_called()
        self.assertEqual((article.published_at, article.text), (DATE, "Новость RWB\nТекст сообщения"))

    def test_tdlib_reads_history_and_fetches_stable_message_link(self):
        client = TDLib.__new__(TDLib)
        client.lock = MagicMock()
        client.authorize = MagicMock()
        message = {"id": 123, "date": int(DATE.timestamp()), "content": {"caption": {"text": "Новость\nТекст"}}}
        old = {**message, "id": 122, "date": int((DATE - timedelta(days=2)).timestamp())}
        client.request = MagicMock(side_effect=[
            {"id": -100}, {"messages": [message, old]}, {"link": "https://t.me/rwb_press_service/123"},
        ])
        entry, = client.articles("RWB", "rwb_press_service", DATE - timedelta(days=1))
        self.assertEqual((entry.url, entry.published_at, entry.body),
                         ("https://t.me/rwb_press_service/123", DATE, "Новость\nТекст"))
        self.assertEqual(telegram_message_text({"content": {"@type": "messagePhoto"}}), "")

    @unittest.skipUnless(os.getenv("RUN_PLAYWRIGHT_TEST"), "RUN_PLAYWRIGHT_TEST включает тест Chromium")
    def test_real_playwright_renders_dynamically_added_links(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b"""<body><script>
                    setTimeout(() => {
                        document.body.insertAdjacentHTML('beforeend', '<a href="/press/release">Release</a>');
                    }, 300);
                    </script></body>""")

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/press"
                route = SourceRoute("playwright", url, HTML.argument)
                entry, = read_source("Example", route)
                self.assertEqual(entry.url, url + "/release")
                self.assertEqual(entry.title, "Release")
            finally:
                server.shutdown()
                thread.join()


class CollectionRoutesTest(unittest.IsolatedAsyncioTestCase):
    async def test_switches_to_backup_route_and_counts_logical_source_once(self):
        backup = SourceRoute("telegram-web", "https://t.me/s/channel", "channel")
        with patch("app.backend.collection.collect_route", new_callable=AsyncMock) as collect:
            collect.side_effect = [CollectionResult(failed_sources=1), CollectionResult(collected=1)]
            result = await collect_source(None, "Пример", [FEED, backup], DATE)
        self.assertEqual((result.collected, result.failed_sources), (1, 0))

    async def test_inserts_an_article_with_a_date_discovered_on_the_article_page(self):
        entry = FeedArticle("Пример", "Заголовок", ARTICLE_URL, None)
        db = AsyncMock()
        cursor = AsyncMock()
        cursor.fetchone.return_value = None
        cursor.rowcount = 1
        db.execute.return_value = cursor
        with patch("app.backend.collection.read_source", return_value=[entry]), \
             patch("app.backend.source_input.fetch_page", return_value=PAGE):
            result = await collect_route(db, entry.source, HTML, DATE + timedelta(minutes=5))
        self.assertEqual(result.collected, 1)
        sql, params = db.execute.call_args.args
        self.assertIn("INSERT INTO raw_news", sql)
        self.assertEqual(params[1:6], ("Public release text.", ARTICLE_URL, entry.source, DATE, False))


if __name__ == "__main__":
    unittest.main()
