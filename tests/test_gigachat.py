import unittest
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from app.ai.ai_worker import classify_next
from app.ai.gigachat_client import Classification, GigaChatClient, GigaChatResponseError


class ClassificationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        with (
            patch("app.ai.gigachat_client.GIGACHAT_CLIENT_ID", "test-id"),
            patch("app.ai.gigachat_client.GIGACHAT_CLIENT_SECRET", "test-secret"),
            patch("app.ai.gigachat_client.GIGACHAT_SCOPE", "GIGACHAT_API_PERS"),
        ):
            self.client = GigaChatClient()
        self.addCleanup(self.client.close)

    def test_requests_schema_and_accepts_classification(self):
        response = {
            "choices": [{
                "message": {"content": '{"is_ecom":false,"text":null,"keywords":[]}'},
                "finish_reason": "stop",
            }],
        }
        with patch.object(self.client, "_authorized_post", return_value=response) as post:
            result = self.client.classify("Заголовок", "Статья")

        self.assertFalse(result.is_ecom)
        post.assert_called_once()
        response_format = post.call_args.args[1]["response_format"]
        self.assertEqual(response_format["type"], "json_schema")
        self.assertIs(response_format["strict"], True)
        self.assertEqual(set(response_format["schema"]["required"]), {"is_ecom", "text", "keywords"})

    def test_reports_reason_and_token_usage_for_incomplete_generation(self):
        response = {
            "choices": [{"message": {"content": '{"is_ecom":'}, "finish_reason": "length"}],
            "usage": {"total_tokens": 1200},
        }
        with patch.object(self.client, "_authorized_post", return_value=response) as post:
            with self.assertRaisesRegex(GigaChatResponseError, "finish_reason=length, total_tokens=1200"):
                self.client.classify("Заголовок", "Статья")
        post.assert_called_once()

    async def test_invalid_json_marks_first_attempt_for_review(self):
        article = {
            "id": 917, "attempts": 1, "claim_token": uuid4(),
            "header": "Заголовок", "text": "Статья", "is_feed_excerpt": False,
        }
        db = Mock(execute=AsyncMock())
        db.execute.return_value.fetchone = AsyncMock(return_value={"classification_failed_at": True})
        response = {"choices": [{"message": {"content": "Не JSON"}, "finish_reason": "stop"}]}

        with (
            patch("app.ai.ai_worker.claim", return_value=article),
            patch.object(self.client, "_authorized_post", return_value=response) as post,
            self.assertLogs("app.ai.ai_worker", level="WARNING") as logs,
        ):
            self.assertTrue(await classify_next(db, self.client))

        post.assert_called_once()
        db.execute.assert_awaited_once()
        params = db.execute.call_args.args[1]
        self.assertEqual(params[1:], (1, True, article["id"], article["claim_token"]))
        self.assertIn("json_invalid", logs.output[0])
        self.assertIn("требует проверки", logs.output[1])

    def test_incomplete_summary_retried_once(self):
        def answer(text):
            return {"choices": [{"finish_reason": "stop", "message": {"content":
                    '{"is_ecom":true,"text":"' + text + '","keywords":["Яндекс Такси"]}'}}]}
        valid = "Яндекс Такси запустил доставку заказов."
        with patch.object(self.client, "_authorized_post", side_effect=[answer("Яндекс Такси."), answer(valid)]) as post:
            self.assertEqual(self.client.classify("Заголовок", "Статья").text, valid)
            self.assertEqual(post.call_count, 2)
        with patch.object(self.client, "_authorized_post", return_value=answer("Сбер2В")) as post:
            with self.assertRaises(GigaChatResponseError):
                self.client.classify("Заголовок", "Статья")
            self.assertEqual(post.call_count, 2)

    def test_telegram_retries_format_errors(self):
        valid = "Покупатели оценили кассы самообслуживания и умные весы."

        def result(text):
            return Classification(is_ecom=True, text=text, keywords=["Перекрёсток"])

        for draft, reason in [("🚀 " + valid, "эмодзи: 0"), ("Опрос покупателей\n\n" + valid, "заголовок"),
                              (valid * 10, "399"), ("– " + valid, "списков")]:
            with self.subTest(reason=reason), patch.object(
                self.client, "_classify", side_effect=[result(draft), result(valid)]
            ) as call:
                self.assertEqual(self.client.classify("Опрос", valid).text, valid)
                self.assertIn(reason, call.call_args.args[-1])
