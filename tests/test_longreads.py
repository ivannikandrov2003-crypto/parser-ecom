from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

from app.longreads import clean, expand_next, generate, paragraphs, usable_full
from app.backend.routes import render_news

BODY = "Заголовок\n\n" + "\n\n".join(["Полный текст. " * 25] * 4)


class LongreadTests(TestCase):
    def test_body(self):
        self.assertTrue(usable_full(BODY, "", "author_2"))
        for suffix in (" 17%", " https://test.example", " 😃😃😃"):
            self.assertFalse(usable_full(BODY + suffix, "", "author_1"))
        self.assertFalse(usable_full("Кратко", "", "author_1"))
        self.assertEqual(paragraphs(clean("### **Тема**\n\nСтрока\nещё")), ["Тема", "Строка\nещё"])

    def test_examples_are_scoped(self):
        client = Mock()
        client.complete.return_value = BODY
        generate(client, "Заголовок", "Источник", "author_2", "long")
        system = client.complete.call_args.args[0]
        self.assertIn("author_2 long", system)
        self.assertNotIn("https://t.me/hikollegi/", system)
        self.assertNotIn("{{", system)

    @patch("app.backend.routes.NEWS_AUTHOR_STYLE", "off")
    def test_hidden_full_text(self):
        row = render_news(dict(text="Кратко", full_text="Подробности", source_footnotes=[]))
        self.assertIsNone(row["full_text"])
        self.assertEqual(row["text"], "Кратко")

    @patch("app.backend.routes.NEWS_AUTHOR_STYLE", "author_1")
    def test_notes_do_not_leak(self):
        row = render_news(
            dict(
                text="Коротко",
                full_text="Сервис",
                source_footnotes=[dict(marker="*", text="Примечание", terms=["Сервис"])],
            )
        )
        self.assertEqual(row["footnotes"], [])
        self.assertEqual(row["full_text"], "Сервис*")
        self.assertTrue(row["full_footnotes"])


class QueueTests(IsolatedAsyncioTestCase):
    async def test_verification_required(self):
        for answer, calls in [("YES", 2), ("NO", 1), ("", 1)]:
            db = AsyncMock()
            db.execute.return_value.fetchone.return_value = dict(
                id=1, header="Заголовок", text="Источник", full_attempts=1
            )
            client = Mock()
            client.complete.side_effect = [BODY, answer]
            self.assertTrue(await expand_next(db, client, "author_1"))
            self.assertEqual(db.execute.await_count, calls)
