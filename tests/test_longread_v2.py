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
            dict(paragraphs=[TEXT, "Магазин изменил тарифы доставки, но не указал стоимость для каждого адреса."]),
            dict(
                paragraphs=[
                    "По одному адресу нельзя определить условия доставки для всех магазинов.",
                    "Неясно, какие тарифы действуют в каждом магазине и где проходит граница зоны обслуживания.",
                ]
            ),
        ]
    )
    return facts, plan, copy


class V2Tests(IsolatedAsyncioTestCase):
    def test_sizes_and_stop_words(self):
        self.assertEqual(len(EXAMPLES), 7)
        self.assertEqual([profile(n)[2] for n in (100, 800, 1500, 5000)], [2, 3, 4, 5])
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

    def test_numeric_evidence_and_currency(self):
        from app.ai.longread_evidence import supporting_context, unit_errors

        source = "Сплит занимает 52%. Долями занимает 20%. Вместе лидеры собирают 82% продаж."
        claim = "Долями занимает 20%. Вместе лидеры собирают 82% продаж."
        context = supporting_context(claim, "Сплит занимает 52%.", source)
        self.assertIn("Долями занимает 20%.", context)
        self.assertNotIn(
            "number", {e.type for e in local_issues(TITLE, [("Доли сервисов", [claim])], [TITLE, context])}
        )
        self.assertTrue(list(unit_errors("Оборот 731,5 тыс. рублей.", "Оборот 731,5 тыс. TON.")))
        self.assertFalse(list(unit_errors("Выплаты 845 миллионов долларов.", "Выплаты $845 млн.")))
        self.assertTrue(list(unit_errors("Объём 400 литров.", "Вес 400 кг.")))

    def test_planned_expenses_and_unconfirmed_details(self):
        for claim, source in [
            ("VK потратила 61 млн рублей.", "VK готова потратить до 61 млн рублей."),
            ("Мошенники просят перейти по ссылке.", "Мошенники требуют оплатить сбор."),
            ("Второе место делят два сервиса.", "Второе место занял один сервис."),
        ]:
            self.assertIn(
                "evidence", {e.type for e in local_issues(TITLE, [("Что известно", [claim])], [TITLE, source])}
            )

    async def test_short_copy_and_unused_history(self):
        facts, plan, copy = fixtures()
        copy["sections"][0]["paragraphs"][0] = "Таким образом, " + copy["sections"][0]["paragraphs"][0]
        client = Mock()
        related = dict(
            matches=[dict(id="S2", quote=TEXT), dict(id="S3", quote="Несуществующая выдержка из прошлого материала.")]
        )
        client.complete.side_effect = list(map(json.dumps, [facts, related, plan, copy, OK]))
        history = [dict(SOURCE, id=id, date="2026-12-01", excerpt=TEXT * 10) for id in ["S2", "S3"]]
        with patch("app.ai.longread_v2.research", return_value=[SOURCE, *history]):
            article, sources, report = await compose(None, None, client, STORY, Counter(), 30000, 5)
        self.assertLess(len(article.body), 600)
        self.assertEqual(len(sources), 1)
        self.assertEqual(report["target"], [300, 600])
        self.assertTrue(report["checks"][-1]["approved"])
        self.assertEqual({e["type"] for e in report["checks"][-1]["warnings"]}, {"style"})
        self.assertNotIn("S3", json.loads(client.complete.call_args_list[2].args[1])["previous"])

    async def test_worse_repair_rolled_back_then_retried(self):
        issue = dict(section=1, fragment="магазин", type="fact", problem="нет данных", action="убрать")
        rejected = dict(approved=False, errors=[issue], style_score=6)
        broken = dict(heading="Условия доставки", paragraphs=["Магазин доставляет за 777 рублей и"])
        fixed = dict(heading="Кто доставит заказ", paragraphs=fixtures()[2]["sections"][0]["paragraphs"])
        client = Mock()
        client.complete.side_effect = list(map(json.dumps, [*fixtures(), rejected, broken, OK, fixed, OK]))
        with patch("app.ai.longread_v2.research", return_value=[SOURCE]):
            article, _, report = await compose(None, None, client, STORY, Counter(), 30000, 5)
        self.assertTrue(report["checks"][-1]["approved"])
        self.assertNotIn("777", article.body)
        self.assertEqual(article.subheadings[0], fixed["heading"])
        self.assertNotIn("777", str(json.loads(client.complete.call_args_list[6].args[1])["original"]))

    async def test_failed_repair_keeps_original_for_editor(self):
        issue = dict(section=1, fragment="магазин", type="fact", problem="нет данных", action="убрать")
        rejected = dict(approved=False, errors=[issue], style_score=6)
        bad = dict(heading="Сломанная правка", paragraphs=[" "])
        client = Mock()
        client.complete.side_effect = list(map(json.dumps, [*fixtures(), rejected, bad, bad]))
        with patch("app.ai.longread_v2.research", return_value=[SOURCE]):
            article, _, report = await compose(None, None, client, STORY, Counter(), 30000, 5)
        self.assertFalse(report["checks"][-1]["approved"])
        self.assertEqual(article.subheadings[0], "Кому привезут заказ")

    def test_percentage_metric_must_match(self):
        from app.ai.longread_evidence import metric_errors

        source = "Суммы сделок по шапкам выросли на 50%, по носкам — на 44%."
        self.assertTrue(list(metric_errors("Носки стали популярнее на 44%.", source)))
        self.assertTrue(list(metric_errors("Продажи шапок выросли на 50%.", source)))
        self.assertFalse(list(metric_errors("Суммы сделок по носкам выросли на 44%.", source)))

    async def test_flat_verdict_on_incomplete_response(self):
        from app.ai.gigachat_client import GigaChatResponseError

        client = Mock()
        client.complete.side_effect = [
            *map(json.dumps, fixtures()),
            GigaChatResponseError("empty"),
            json.dumps(dict(approved=True, section=0, fragment="", problem="", style_score=8)),
        ]
        with patch("app.ai.longread_v2.research", return_value=[SOURCE]):
            _, _, report = await compose(None, None, client, STORY, Counter(), 30000, 5)
        self.assertTrue(report["checks"][-1]["approved"])
        self.assertEqual(client.complete.call_args.kwargs["schema"]["title"], "Verdict")

    def test_short_story_unsupported_conclusions(self):
        from app.ai.longread_v2 import brief_issues

        context = "Мошенники требуют оплатить несуществующий технологический сбор."
        parts = [("Требование об оплате", ["В письме указан срок оплаты и сумма сбора, однако эти данные фиктивны."])]
        self.assertTrue(brief_issues(parts, [context, context]))
        self.assertTrue(
            local_issues(
                TITLE,
                [("Доля сервиса", ["Концентрация в 82% означает высокую конкуренцию и риски ухода клиентов."])],
                [TITLE, "Доля сервиса 82%."],
            )
        )

    def test_ranking_and_rephrased_totals(self):
        source = (
            "Турция вошла в число крупнейших покупателей шоколада. "
            "Больше всего шоколада у России за январь-октябрь приобрел Казахстан. "
            "Россия увеличила экспорт шоколада на 3%, поставив 169 тысяч тонн на 796 миллионов долларов."
        )
        parts = [
            ("Новый лидер среди покупателей", ["Турция неожиданно стала крупнейшим покупателем шоколада."]),
            (
                "Экспорт шоколада",
                ["Россия увеличила экспорт шоколада на 3%, поставив 169 тысяч тонн на 796 млн долларов."],
            ),
            (
                "Динамика экспорта",
                ["Экспорт шоколада из России вырос на 3%. Отправлено 169 тыс. тонн на 796 миллионов долларов."],
            ),
        ]
        issues = local_issues("Турция стала крупнейшим покупателем шоколада.", parts, [source] * 4)
        self.assertEqual({e.section for e in issues if e.type == "ranking"}, {0, 1})
        self.assertEqual([e.section for e in issues if e.type == "repeat"], [3])
        for title in ["Казахстан стал крупнейшим покупателем шоколада.", "Турция вошла в топ-15 покупателей."]:
            self.assertFalse([e for e in local_issues(title, [], [source]) if e.type == "ranking"])

    def test_group_and_leader_in_same_sentence(self):
        source = "Турция вошла в топ-15, а Казахстан занял первое место."
        issues = local_issues("Турция заняла первое место.", [], [source])
        self.assertIn("ranking", {e.type for e in issues})

    async def test_untrusted_post_and_omitted_leader(self):
        story = dict(
            STORY,
            post="Турция стала крупнейшим покупателем шоколада.",
            header="Турция вошла в число крупнейших покупателей шоколада.",
            article=TEXT + " Больше всего шоколада приобрел Казахстан.",
        )
        client = Mock()
        client.complete.side_effect = list(map(json.dumps, [*fixtures(), OK]))
        with patch("app.ai.longread_v2.research", return_value=[SOURCE]):
            article, _, _ = await compose(None, None, client, story, Counter(), 30000, 5)
        self.assertEqual(article.ecom_title, story["header"])
        check = json.loads(client.complete.call_args.args[1])
        self.assertIn("Больше всего шоколада приобрел Казахстан.", check["ranking_evidence"])
        self.assertNotIn(story["post"], str(client.complete.call_args_list))
