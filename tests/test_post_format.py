import unittest
from unittest.mock import Mock

from app.ai.gigachat_client import GigaChatResponseError, generate_checked
from app.ai.post_format import format_errors

VALID = "Покупатели «Перекрёстка» оценили кассы самообслуживания и умные весы."


class PostFormatTests(unittest.TestCase):
    def test_short_limits(self):
        for bad in ("– Первый пункт", "1) Первый пункт", "А\nБ", "А\n\nБ\n\nВ",
                    "А" * 400, VALID + " #новости", VALID + " https://example.org",
                    "🚀 " + VALID + " ✨", "Текст 🚀 в середине. Ещё фраза."):
            with self.subTest(bad=bad):
                self.assertTrue(format_errors(bad, "short", "author_1"))
        self.assertFalse(format_errors("А" * 399, "short", "author_1"))
        for emoji in ("🇷🇺", "👩🏽‍💻", "1️⃣", "⭐"):
            self.assertFalse(format_errors(emoji + VALID, "short", "author_1"))
            self.assertTrue(format_errors(emoji + VALID, "short"))

    def test_medium_title(self):
        body = "Покупатели оценили сервис. " * 20
        self.assertFalse(format_errors("Опрос покупателей\n\n" + body, "medium", "author_2"))
        self.assertTrue(format_errors("Опрос покупателей.\n\n" + body, "medium", "author_2"))

    def test_regenerate_author_post_with_feedback(self):
        draft = Mock()
        draft.side_effect = ["\n".join(e + " " + VALID for e in "🚀📈⏳🔧✨"), VALID]
        self.assertEqual(generate_checked(draft, "author_1", "short"), VALID)
        self.assertEqual(draft.call_count, 2)
        self.assertIn("получено 5", draft.call_args.args[0])

    def test_repeated_failures_never_return_invalid_post(self):
        draft = Mock()
        draft.return_value = "🚀📈 " + VALID
        with self.assertRaises(GigaChatResponseError):
            generate_checked(draft, "author_1", "short")
        self.assertEqual(draft.call_count, 3)
