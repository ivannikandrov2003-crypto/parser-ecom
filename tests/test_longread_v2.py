from collections import Counter
import json
from datetime import datetime, timezone
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, patch

from app.ai.longread_v2 import compose, profile, local_issues, MODEL, EXAMPLES

TITLE = "Магазин изменил тарифы доставки."
TEXT = "Условия доставки зависят от адреса и выбранного магазина."
STORY = dict(
    header=TITLE,
    post=TITLE,
    source="https://example.org/a",
    source_name="Газета",
    published_at=datetime.now(timezone.utc),
    article=TEXT,
    is_feed_excerpt=True,
    keywords=["доставка"],
)
SOURCE = dict(id="S1", title=TITLE, excerpt=TEXT)
OK = dict(approved=True, errors=[], style_score=9)


def fixtures():
    facts = dict(
        company="Магазин",
        event="доставка",
        facts=[dict(sentence=2, metric="условия", period="", comparison="", unit="")],
    )
    plan = dict(
        sections=[dict(heading=h, facts=[2], previous=[]) for h in ["Кому привезут заказ", "Что зависит от адреса"]]
    )
    copy = dict(
        sections=[
            dict(paragraphs=[str(c) + " " + TEXT + " " + "р" * 245 + "." for c in chars]) for chars in ["АБ", "ВГ"]
        ]
    )
    return facts, plan, copy


class V2Tests(IsolatedAsyncioTestCase):
    def test_sizes_and_stop_words(self):
        self.assertEqual(len(EXAMPLES), 7)
        self.assertEqual([profile(n)[2] for n in (100, 800, 2300, 5000)], [2, 3, 4, 5])
        self.assertEqual(
            local_issues(
                TITLE, [("Как изменился магазин", ["Таким образом, магазин открыл 12 точек."])], [TITLE, TITLE]
            )[0].type,
            "number",
        )
        self.assertTrue(
            any(
                e.type == "style"
                for e in local_issues(TITLE, [("Как работает магазин", ["Время покажет"])], [TITLE, TITLE])
            )
        )

    async def test_only_flagged_section_rewritten(self):
        client = Mock()
        issue = dict(section=1, fragment="тариф", type="fact", problem="нет данных", action="убрать")
        answers = [
            *fixtures(),
            dict(approved=False, errors=[issue], style_score=6),
            dict(heading="Кто доставит заказ", paragraphs=fixtures()[2]["sections"][0]["paragraphs"]),
            OK,
        ]
        client.complete.side_effect = list(map(json.dumps, answers))
        with patch("app.ai.longread_v2.research", return_value=[SOURCE]):
            article, _, report = await compose(None, None, client, STORY, Counter(), 30000, 5)
        self.assertEqual(article.subheadings, ["Кто доставит заказ", "Что зависит от адреса"])
        self.assertEqual(report["facts"][0]["quote"], TEXT)
        self.assertEqual(len(report["checks"]), 2)
        self.assertEqual(client.complete.call_count, 6)
        self.assertTrue(all(c.kwargs["model"] == MODEL == "GigaChat-2" for c in client.complete.call_args_list))

    async def test_empty_check_never_approved(self):
        from app.ai.gigachat_client import GigaChatResponseError

        client = Mock()
        client.complete.side_effect = [
            *map(json.dumps, fixtures()),
            GigaChatResponseError("empty"),
            GigaChatResponseError("empty"),
        ]
        with patch("app.ai.longread_v2.research", return_value=[SOURCE]):
            _, _, report = await compose(None, None, client, STORY, Counter(), 30000, 5)
        self.assertFalse(report["checks"][-1]["approved"])
        self.assertEqual(report["checks"][-1]["errors"][0]["type"], "check")

    def test_unsubstantiated_claims(self):
        for source, claim in [
            ("С апреля по октябрь продажи выросли на 41%.", "За последний год интерес вырос на 41%."),
            ("Ставка составит 8262 рубля.", "Ранее существовала единая ставка 8262 рубля."),
            ("Правительство изменило сборы.", "Причина — инфляция и санкции."),
            ("Бренды оплачивают показ.", "Робот получит комиссию."),
        ]:
            with self.subTest(claim=claim):
                issues = local_issues(TITLE, [("Что изменилось", [claim])], [TITLE, source])
                self.assertIn("evidence", {issue.type for issue in issues})
                self.assertFalse(local_issues(TITLE, [("Что изменилось", [claim])], [TITLE, claim]))

    def test_number_from_another_section(self):
        issues = local_issues(
            TITLE,
            [("Стоимость доставки", ["Доставка стоит 400 рублей."])],
            ["Заказ стоит 400 рублей.", "Доставка платная."],
        )
        self.assertIn("number", {issue.type for issue in issues})
