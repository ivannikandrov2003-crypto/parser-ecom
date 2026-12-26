import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon import errors

from app.backend import telegram_worker as worker
from app.backend.mtproxy import parse_mtproxy

SECRET = "12" * 16
LINK = f"https://t.me/proxy?server=proxy.example.org&port=8443&secret=dd{SECRET}"


class LinkTests(unittest.TestCase):
    def test_proxy_types(self):
        for url in (LINK, LINK.replace("https://t.me/proxy", "tg://proxy"), LINK.replace("dd", "")):
            self.assertEqual(parse_mtproxy(url), ("proxy.example.org", 8443, "dd" + SECRET))
        for url in (None, "http://localhost:3128", "socks5://localhost:1080"):
            self.assertIsNone(parse_mtproxy(url))

    def test_invalid_link_does_not_fall_back_or_disclose_secret(self):
        for url in (LINK + "&port=80", LINK.replace("8443", "0"), LINK[:-1], LINK.replace("dd", "ee")):
            with self.assertRaises(SystemExit) as caught:
                parse_mtproxy(url)
            self.assertNotIn(SECRET[:12], str(caught.exception))

    @patch.dict("os.environ", {}, clear=True)
    @patch.object(worker, "TELEGRAM_PROXY", LINK)
    def test_missing_credentials(self):
        with self.assertRaisesRegex(SystemExit, "API_ID"):
            worker.create_bot("123:test")


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", API_ID="123", API_HASH="a" * 32))
        self.enterContext(patch.object(worker, "TELEGRAM_PROXY", LINK))
        factory = self.enterContext(patch("app.backend.mtproxy.TelegramClient"))
        self.bot = worker.create_bot("123:test")
        self.assertEqual(factory.call_args.kwargs["proxy"], parse_mtproxy(LINK))
        self.client = factory.return_value
        self.client.is_connected.return_value = False
        self.client.connect = AsyncMock()
        self.client.disconnect = AsyncMock()
        self.client.sign_in = AsyncMock(return_value=SimpleNamespace(bot=True, id=123))
        self.client.get_input_entity = AsyncMock(return_value="peer")
        self.client.send_message = AsyncMock(return_value=SimpleNamespace(id=42))
        self.db = AsyncMock()
        self.enterContext(patch.object(worker, "claim", return_value={"id": 7, "text": "Открылась новая площадка", "keywords": []}))
        self.enterContext(patch.object(worker, "format_post", return_value="<b>Новость</b>"))

    async def test_confirmation(self):
        async with self.bot:
            await worker.publish_next(self.db, self.bot, "@channel")
        self.client.sign_in.assert_awaited_once_with(bot_token="123:test")
        self.client.send_message.assert_awaited_once_with(
            "peer", "<b>Новость</b>", parse_mode="html", link_preview=False)
        self.assertEqual(self.db.execute.await_args.args[1], (42, 7))
        self.client.disconnect.assert_awaited_once()

    async def test_failure_before_send(self):
        self.client.connect.side_effect = TimeoutError
        await worker.publish_next(self.db, self.bot, "@channel")
        self.client.send_message.assert_not_awaited()
        self.assertEqual(self.db.execute.await_args.args[1], (60, 7))

    async def test_rate_limit(self):
        self.client.send_message.side_effect = errors.FloodWaitError(request=None, capture=91)
        await worker.publish_next(self.db, self.bot, "@channel")
        self.assertEqual(self.db.execute.await_args.args[1], (91, 7))

    async def test_unconfirmed_send_is_not_retried(self):
        self.client.send_message.side_effect = TimeoutError
        await worker.publish_next(self.db, self.bot, "@channel")
        self.db.execute.assert_not_awaited()
