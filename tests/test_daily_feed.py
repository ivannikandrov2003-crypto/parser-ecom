from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.backend.main import app
from app.backend.routes import PAGE_SIZE


def article(i, when):
    return dict(
        id=i, published_at=when, source=f"https://example.org/{i}", source_name="Источник",
        header="Заголовок", text="Новость для проверки ленты.", likes=0, dislikes=0,
        is_feed_excerpt=False, source_footnotes=[],
    )


class DailyFeedTests(TestCase):
    # Полночь 25 декабря по Москве.
    midnight = datetime(2026, 12, 24, 21, tzinfo=timezone.utc)

    def feed(self, rows, url="/"):
        db = AsyncMock()
        db.execute.return_value.fetchall.return_value = rows
        with patch("app.backend.routes.connect_async", new_callable=AsyncMock) as connect:
            connect.return_value.__aenter__.return_value = db
            response = TestClient(app).get(url)
        self.assertEqual(response.status_code, 200)
        return response

    def test_midnight_and_cursor(self):
        rows = [article(1, self.midnight), article(2, self.midnight - timedelta(milliseconds=1))]
        page = self.feed(rows)
        self.assertIn("Новости 25.12.2026", page.text)
        self.assertIn("Новости 24.12.2026", page.text)
        self.assertNotIn("data-auto", page.text)
        self.assertNotIn('id="news-2"', page.text)
        self.assertIn("before_url=https%3A%2F%2Fexample.org%2F1", page.context["next_page_url"])
        last = self.feed(rows[1:], page.context["next_page_url"])
        self.assertIn('id="news-2"', last.text)
        self.assertIsNone(last.context["next_page_url"])

    def test_full_batch_only_loads_automatically_within_day(self):
        rows = [article(i, self.midnight) for i in range(PAGE_SIZE)]
        same = self.feed(rows + [article(100, self.midnight)])
        self.assertIn("data-auto", same.text)
        self.assertEqual(len(same.context["cards"]), PAGE_SIZE)
        older = self.feed(rows + [article(100, self.midnight - timedelta(days=3))])
        self.assertNotIn("data-auto", older.text)
        self.assertIn("Новости 22.12.2026", older.text)
        self.assertEqual(len(older.context["cards"]), PAGE_SIZE)

    def test_search_spans_dates(self):
        rows = [article(1, self.midnight), article(2, self.midnight - timedelta(days=3))]
        page = self.feed(rows, "/?q=новость")
        self.assertEqual(len(page.context["cards"]), 2)
        self.assertNotIn("day-navigation", page.text)
