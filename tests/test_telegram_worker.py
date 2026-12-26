import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from app.backend import telegram_worker as worker


@patch.dict("os.environ", TELEGRAM_VPN_MODE="off")
@patch.object(worker, "TELEGRAM_PUBLISH_ENABLED", True)
class TelegramProxyTests(unittest.TestCase):
    @patch.object(worker, "TELEGRAM_BOT_TOKEN", "123:test")
    @patch.object(worker, "TELEGRAM_CHANNEL_ID", "@test")
    def test_session_proxy(self):
        for proxy in (None, "socks5://user:pass@localhost:1080", "http://localhost:8080"):
            with self.subTest(proxy=proxy), patch.object(worker, "TELEGRAM_PROXY", proxy), \
                    patch.object(worker, "run", new_callable=AsyncMock) as run:
                worker.main()
                bot, _ = run.await_args.args
                self.assertEqual(bot.session.proxy, proxy)

    @patch.object(worker, "TELEGRAM_BOT_TOKEN", "123:test")
    @patch.object(worker, "TELEGRAM_CHANNEL_ID", "@test")
    @patch.object(worker, "TELEGRAM_PROXY", "http://user:secret@localhost:invalid")
    def test_invalid_proxy(self):
        with self.assertRaises(SystemExit) as error:
            worker.main()
        self.assertIn("TELEGRAM_PROXY", str(error.exception))
        self.assertNotIn("secret", str(error.exception))


class TelegramPublishTests(unittest.IsolatedAsyncioTestCase):
    async def test_proxy_rejection_defers_publication(self):
        requests = []

        async def reject(reader, writer):
            requests.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(reject, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        session = worker.AiohttpSession(proxy=f"http://127.0.0.1:{port}", timeout=3)
        db = AsyncMock()
        async with server, worker.Bot("123:test", session=session) as bot:
            with patch.object(worker, "claim", return_value={"id": 7, "text": "Открылась новая площадка", "keywords": []}), \
                    patch.object(worker, "format_post", return_value="test"), \
                    self.assertLogs(worker.logger, level="WARNING"):
                delay = await worker.publish_next(db, bot, "@test")
        self.assertTrue(requests[0].startswith(b"CONNECT api.telegram.org:443 "))
        self.assertEqual(delay, worker.RETRY_SECONDS)
        db.execute.assert_awaited_once()
        self.assertEqual(db.execute.await_args.args[1], (worker.RETRY_SECONDS, 7))


class DatabaseRestartTests(unittest.IsolatedAsyncioTestCase):
    async def test_shutdown_retries_without_claiming(self):
        error = worker.OperationalError("FATAL:  the database system is shutting down")
        stop = asyncio.Event()

        async def finish(delay):
            self.assertEqual(delay, worker.POLL_SECONDS)
            stop.set()
            return True

        async def wait(coro, delay):
            coro.close()
            return await finish(delay)

        with patch.object(worker, "connect_async", side_effect=error), \
                patch.object(worker.asyncio, "Event", return_value=stop), \
                patch.object(worker.asyncio, "wait_for", side_effect=wait), \
                patch.object(asyncio.get_running_loop(), "add_signal_handler"), \
                patch.object(worker, "claim") as claim, self.assertLogs(worker.logger, level="WARNING") as logs:
            await worker.run(AsyncMock(), "@test")
        claim.assert_not_awaited()
        self.assertEqual(logs.records[0].levelname, "WARNING")


class ProxyProgressTests(unittest.IsolatedAsyncioTestCase):
    async def test_bad_proxy_leaves_queue_untouched(self):
        async def reject(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(reject, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        with patch.object(worker, "TELEGRAM_PROXY", f"http://127.0.0.1:{port}"), \
                patch.object(worker, "claim") as claim:
            async with server, worker.create_bot("123:test") as bot:
                delay = await worker.publish_next(AsyncMock(), bot, "@test")
                self.assertEqual(delay, worker.RETRY_SECONDS)
                self.assertTrue(bot.session.needs_check)
                claim.assert_not_awaited()

    async def test_timeout_before_send_is_retryable(self):
        async def stall(reader, writer):
            await reader.read()
            writer.close()

        server = await asyncio.start_server(stall, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        session = worker.ProxySession(proxy=f"socks5://127.0.0.1:{port}", timeout=0.2)
        session.needs_check = False
        session.started = True  # Previous successful getMe.
        db = AsyncMock()
        async with server, worker.Bot("123:test", session=session) as bot:
            with patch.object(worker, "claim", return_value={"id": 36, "text": "Открылась новая площадка", "keywords": []}), \
                    patch.object(worker, "format_post", return_value="test"), \
                    self.assertLogs(worker.logger, level="WARNING") as logs:
                await worker.publish_next(db, bot, "@test")
        self.assertFalse(session.started)
        self.assertTrue(session.needs_check)
        self.assertEqual(db.execute.await_args.args[1], (worker.RETRY_SECONDS, 36))
        self.assertIn("TimeoutError", logs.output[0])
        self.assertNotIn("123:test", logs.output[0])

    async def test_disconnect_after_headers_requires_review(self):
        from aiogram.client.telegram import TelegramAPIServer

        async def disconnect(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            writer.close()

        server = await asyncio.start_server(disconnect, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        api = TelegramAPIServer.from_base(f"http://127.0.0.1:{port}")
        session = worker.ProxySession(api=api, timeout=2)
        session.needs_check = False
        db = AsyncMock()
        async with server, worker.Bot("123:test", session=session) as bot:
            with patch.object(worker, "claim", return_value={"id": 37, "text": "Открылась новая площадка", "keywords": []}) as claim, \
                    patch.object(worker, "format_post", return_value="test"), \
                    self.assertLogs(worker.logger, level="WARNING") as logs:
                await worker.publish_next(db, bot, "@test")
                self.assertTrue(session.started)
                self.assertTrue(session.needs_check)
                await worker.publish_next(db, bot, "@test")
                claim.assert_awaited_once()
        db.execute.assert_not_awaited()
        self.assertIn("TelegramNetworkError ->", logs.output[0])
        self.assertNotIn("123:test", logs.output[0])


class PublicationGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_incomplete_post_stays_for_review(self):
        bot = AsyncMock()
        for text in ("Яндекс Такси", "Сбер2В.", "«Почта России»", "Банк Санкт-Петербург"):
            row = {"id": 8, "text": text, "keywords": ["Банк Санкт-Петербург"]}
            with patch.object(worker, "claim", return_value=row), self.assertLogs(worker.logger, "WARNING"):
                self.assertEqual(await worker.publish_next(AsyncMock(), bot, "@test"), 0)
        bot.send_message.assert_not_awaited()

    @patch.object(worker, "TELEGRAM_PUBLISH_ENABLED", False)
    def test_disabled_publisher(self):
        with patch.object(worker, "run") as run:
            worker.main()
            run.assert_not_called()
