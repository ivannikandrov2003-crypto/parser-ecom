from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from elasticsearch import ConnectionError

from app.backend.feed_search import fallback_filter, fallback_groups, search_ids, sync_batch


class FallbackTests(TestCase):
    def test_brands_and_phrases(self):
        for left, right in [
            ("ОЗОН", "Ozon"),
            ("Озона", "ozon"),
            ("WB", "ВБ"),
            ("Вайлдберриз", "Wildberries"),
            ("Яндекс.Маркет", "Yandex Market"),
            ("пвз", "пункт выдачи заказов"),
            ("ИИ", "AI"),
            ("Пятёрочка", "пятерочка"),
        ]:
            with self.subTest(left=left):
                self.assertEqual(list(fallback_groups(left)), list(fallback_groups(right)))

    def test_all_concepts_required_and_input_is_parameterized(self):
        sql, params = fallback_filter("Озон | доставка!")
        self.assertNotIn("озон", sql)
        self.assertIn("ozon", params[0])
        self.assertIn(" & (доставка)", params[0])
        self.assertEqual(fallback_filter("..."), (" AND FALSE", []))

    def test_hidden_longreads_are_not_searched(self):
        with patch("app.backend.feed_search.NEWS_AUTHOR_STYLE", "off"):
            self.assertNotIn("full_text", fallback_filter("новость")[0])


def response(total, *ids):
    return {"timed_out": False, "hits": {"total": {"value": total}, "hits": [{"_id": str(i)} for i in ids]}}


class FeedSearchTests(IsolatedAsyncioTestCase):
    async def test_typo_only_when_no_exact_results(self):
        es = AsyncMock()
        es.search.side_effect = [response(0), response(1, 123)]
        self.assertEqual(await search_ids(es, "Wildberies", None, None, 13), [123])
        exact, fuzzy = [next(iter(c.kwargs["query"]["match"].values())) for c in es.search.await_args_list]
        self.assertEqual(exact["operator"], "and")
        self.assertNotIn("fuzziness", exact)
        self.assertIn("fuzziness", fuzzy)

    async def test_exhausted_page_does_not_restart_with_fuzzy_results(self):
        es = AsyncMock()
        es.search.return_value = response(1)
        self.assertEqual(await search_ids(es, "ozon", 123, "https://example.org", 13), [])
        es.search.assert_awaited_once()
        self.assertEqual(es.search.await_args.kwargs["search_after"], [123, "https://example.org"])

    async def test_unavailable_or_partial_results_use_postgres(self):
        es = AsyncMock()
        es.search.side_effect = [ConnectionError("offline"), {"timed_out": True}]
        for _ in range(2):
            self.assertIsNone(await search_ids(es, "Озон", None, None, 13))

    async def test_bulk_acknowledges_only_successful_revisions(self):
        es, db = AsyncMock(), AsyncMock()
        db.execute.return_value.fetchall.return_value = [
            {
                "news_id": 8,
                "revision": 3,
                "checked": True,
                "title": "Title",
                "text": "Text",
                "source_name": "Name",
                "source": "https://example.org",
                "published_at": 123,
                "keywords": ["key"],
                "full_text": "Long",
            },
            {"news_id": 9, "revision": 1, "checked": None},
            {"news_id": 10, "revision": 2, "checked": False},
        ]
        es.bulk.return_value = {
            "items": [
                {"index": {"status": 201}},
                {"delete": {"status": 404, "result": "not_found"}},
                {"delete": {"status": 429}},
            ]
        }
        self.assertFalse(await sync_batch(db, es))
        ops = es.bulk.await_args.kwargs["operations"]
        self.assertEqual(ops[1]["content"], ["Title", "Text", "Name", "key"])
        self.assertEqual(ops[2], {"delete": {"_id": "9"}})
        self.assertEqual(db.execute.await_args.args[1], ([8, 9], [3, 1]))
