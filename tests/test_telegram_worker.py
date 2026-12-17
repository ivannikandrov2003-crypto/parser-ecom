import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from app import telegram_worker as worker


@patch.dict("os.environ", TELEGRAM_VPN_MODE="off")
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
            with patch.object(worker, "claim", return_value={"id": 7}), \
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
