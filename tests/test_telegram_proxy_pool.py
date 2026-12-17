import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramRetryAfter, TelegramUnauthorizedError
from aiogram.methods import GetMe

from app import telegram_proxy_pool as pool
from app import telegram_worker as worker

FIRST = "socks5://1.1.1.1:1080"
SECOND = "socks5://8.8.8.8:1080"


class ListTests(unittest.TestCase):
    def test_public_addresses_only(self):
        text = """# SOCKS5 (100)
# Updated: today

tg://socks?server=1.1.1.1&port=1080
tg://socks?port=1080&server=1.1.1.1
tg://socks?server=127.0.0.1&port=1080
tg://socks?server=10.1.1.1&port=1080
tg://socks?server=169.254.169.254&port=80
tg://socks?server=224.0.0.1&port=1080
tg://socks?server=localhost&port=1080
tg://socks?server=8.8.8.8&port=65536
tg://socks?server=8.8.8.8&port=500&port=1080
tg://proxy?server=8.8.8.8&port=1080
tg://socks?server=8.8.8.8&port=1080"""
        self.assertEqual(pool.parse_list(text), [FIRST, SECOND])


class PoolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(worker, "TELEGRAM_PROXY", "auto"))
        self.download = self.enterContext(patch.object(pool, "download", return_value=[FIRST, SECOND]))
        self.probe = self.enterContext(patch.object(pool, "probe", return_value=True))
        self.me = self.enterContext(patch.object(pool.Bot, "get_me", new_callable=AsyncMock))
        self.manager = worker.create_bot("123:test")
        self.addAsyncCleanup(self.manager.discard)

    async def test_skips_bad_and_reuses_working_proxy(self):
        self.probe.side_effect = [False, True]
        bot = await self.manager.ready()
        self.assertEqual(bot.session.proxy, SECOND)
        self.assertFalse(bot.session.needs_check)
        self.assertIs(await self.manager.ready(), bot)
        self.download.assert_awaited_once()
        self.me.assert_awaited_once()

    async def test_replaces_proxy_after_send_failure(self):
        bot = await self.manager.ready()
        bot.session.needs_check = True
        with patch.object(bot.session, "close", new_callable=AsyncMock) as close:
            replacement = await self.manager.ready()
            close.assert_awaited_once()
        self.assertEqual(replacement.session.proxy, SECOND)

    async def test_rechecks_and_switches_on_timeout(self):
        self.me.side_effect = [True, TimeoutError(), True]
        await self.manager.ready()
        self.manager.checked_at -= 61
        self.assertEqual((await self.manager.ready()).session.proxy, SECOND)

    async def test_cache_survives_download_failure_then_refreshes(self):
        bot = await self.manager.ready()
        self.manager.refresh_at = 0
        self.download.side_effect = [OSError(), [SECOND]]
        self.assertIs(await self.manager.ready(), bot)
        self.manager.refresh_at = 0
        self.assertEqual((await self.manager.ready()).session.proxy, SECOND)

    async def test_rate_limit_and_token_failure_do_not_rotate(self):
        for error, delay in [(TelegramRetryAfter(method=GetMe(), message="wait", retry_after=88), 88),
                             (TelegramUnauthorizedError(method=GetMe(), message="invalid"), 60)]:
            self.me.reset_mock()
            self.me.side_effect = error
            with self.assertRaises(pool.PoolUnavailable) as caught:
                await self.manager.ready()
            self.assertEqual(caught.exception.delay, delay)
            self.me.assert_awaited_once()
            self.assertIsNone(self.manager.active)

    async def test_no_working_proxy_does_not_claim_or_connect_to_db(self):
        self.probe.return_value = False
        stop = asyncio.Event()

        async def wait(coro, delay):
            coro.close()
            self.assertEqual(delay, 60)
            stop.set()

        with patch.object(worker, "connect_async") as connect, patch.object(worker, "claim") as claim, \
                patch.object(asyncio, "Event", return_value=stop), patch.object(asyncio, "wait_for", side_effect=wait), \
                patch.object(asyncio.get_running_loop(), "add_signal_handler"):
            await worker.run(self.manager, "@test")
        connect.assert_not_called()
        claim.assert_not_awaited()
        self.me.assert_not_awaited()
