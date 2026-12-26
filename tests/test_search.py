import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from app.backend.search import find_duplicate, index_document


def article(header, summary, raw_id=58):
    return dict(raw_news_id=raw_id, header=header, ai_summary=summary,
                published_at=datetime.now(timezone.utc), keywords=[])


class DuplicateTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = AsyncMock()
        self.elastic = AsyncMock()
        self.cursor = self.db.execute.return_value

    async def test_same_title_without_matching_keywords(self):
        self.cursor.fetchall.return_value = [
            dict(id=12, header="X5 закупит серверы Nvidia для развития ИИ", ai_summary="Закупка серверов")
        ]
        candidate = article("«X5» закупит серверы NVIDIA для развития ИИ!", "Развитие ИИ")
        self.assertEqual(await find_duplicate(self.db, self.elastic, candidate), (12, 1.0))
        self.elastic.search.assert_not_awaited()

    async def test_alice_in_both_orders(self):
        first = article("«Яндекс» добавил в «Алису AI» для бизнеса режим маркетолога",
                        "Яндекс запустил режим маркетолога в Алисе AI", 18)
        second = article("В «Алисе AI для бизнеса» появился режим маркетолога",
                         "Нейросеть Алиса AI для бизнеса получила режим маркетолога")
        for previous, current in [(first, second), (second, first)]:
            self.cursor.fetchall.return_value = [dict(previous, id=5)]
            result = await find_duplicate(self.db, self.elastic, current)
            self.assertEqual(result[0], 5)

    async def test_different_events(self):
        self.cursor.fetchall.return_value = [
            dict(id=1, header="Ozon открыл 10 новых пунктов выдачи заказов", ai_summary="Ozon открыл пункты")
        ]
        for header in ("Ozon открыл 20 новых пунктов выдачи заказов",
                       "Ozon не открыл 10 новых пунктов выдачи заказов",
                       "Ozon изменил тарифы для пунктов выдачи заказов"):
            self.assertIsNone(await find_duplicate(self.db, self.elastic, article(header, header)))

    async def test_retry_checks_summary_before_indexing(self):
        self.cursor.fetchone.side_effect = [None, dict(article("Другой заголовок", "Та же выжимка"), news_id=9)]
        self.cursor.fetchall.return_value = [dict(id=4, header="Первый заголовок", ai_summary="Та же выжимка")]
        with patch("app.backend.search.mark_duplicate") as mark:
            await index_document(self.db, self.elastic, dict(news_id=9, operation="index"), fresh=False)
            mark.assert_awaited_once_with(self.db, 58, (4, 1.0), news_id=9)
        self.elastic.index.assert_not_awaited()

    async def test_same_event_in_both_orders(self):
        max_text = ("Брендам потребуется почти вдвое больше публикаций для набора миллиона "
                    "просмотров в MAX по сравнению с Telegram")
        pairs = [
            (article("Тестирование покупок в чате",
                     "Сбер запустил тестирование ИИ-агентов для заказа товаров в интернете и оплаты через SberPay."),
             article("Оплата онлайн",
                     "Сбербанк запустил оплату покупок через SberPay с помощью ИИ-агентов, "
                     "позволяющих совершать покупки прямо в чате, без перехода на сайт.")),
            (article("Как сравнили охваты двух платформ", max_text + ", выяснили аналитики E-Promo."),
             article("Сколько постов нужно для миллиона просмотров", max_text + ".")),
            (article("Сбер внедрил оплату через SberPay",
                     "«Сбер» запустил оплату покупок через SberPay с помощью ИИ-агентов, "
                     "которые находят товары и оформляют заказы в интернет-магазинах."),
             article("Сбербанк научил ИИ-агентов покупать товары",
                     "Сбербанк запустил сервис покупки товаров через ИИ-агентов, способных самостоятельно "
                     "оплачивать заказы. Пользователь контролирует процесс и устанавливает лимиты. "
                     "Первый онлайн-покупатель через ИИ-агента — Яндекс.")),
        ]
        for a, b in pairs:
            for prev, current in [(a, b), (b, a)]:
                self.cursor.fetchall.return_value = [dict(prev, id=7)]
                self.assertEqual(await find_duplicate(self.db, self.elastic, current), (7, 1.0))
        self.elastic.search.assert_not_awaited()

    async def test_unrelated_launches(self):
        text = "Сбер запустил оплату покупок с помощью ИИ-агентов"
        self.cursor.fetchall.return_value = [dict(id=1, header="Новая услуга", ai_summary=text)]
        for other in (text.replace("Сбер", "Яндекс"), text.replace("оплату", "поиск"),
                      text.replace("запустил", "не запустил"), text + " в 2027 году"):
            self.assertIsNone(await find_duplicate(self.db, self.elastic, article("Другая услуга", other)))
