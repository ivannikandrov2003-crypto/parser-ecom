import asyncio
import os
import tempfile
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramRetryAfter, TelegramUnauthorizedError
from aiogram.methods import GetMe

from app.backend import telegram_proxy_pool as pool
from app.backend import telegram_worker as worker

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
        self.rank = self.enterContext(patch.object(pool, "rank_proxies", side_effect=lambda urls, stop: list(urls)))
        self.me = self.enterContext(patch.object(pool.Bot, "get_me", new_callable=AsyncMock))
        self.manager = worker.create_bot("123:test")
        self.addAsyncCleanup(self.manager.discard)

    async def test_skips_bad_and_reuses_working_proxy(self):
        self.rank.side_effect = [[SECOND]]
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
        await self.manager.ready()
        await self.manager.end_batch()
        self.download.side_effect = [OSError(), [SECOND]]
        self.assertEqual((await self.manager.ready()).session.proxy, FIRST)
        await self.manager.end_batch()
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

    async def test_empty_queue_and_two_batches(self):
        db = AsyncMock()
        db.execute.return_value.fetchone.side_effect = [None, True, True, None, None, True]
        self.rank.side_effect = [[SECOND, FIRST], [FIRST, SECOND]]
        stop = asyncio.Event()
        with patch.object(worker, "publish_next", return_value=0) as publish:
            await worker.publish_auto(db, self.manager, "@test", stop)
            self.download.assert_not_awaited()
            for _ in range(5):
                await worker.publish_auto(db, self.manager, "@test", stop)
            self.assertEqual([call.args[1].session.proxy for call in publish.await_args_list],
                             [SECOND, SECOND, FIRST])
            self.assertEqual(self.rank.await_count, 2)
            self.assertEqual(self.download.await_count, 2)

    async def test_no_working_proxy_does_not_claim(self):
        self.rank.side_effect = [[]]
        with patch.object(worker, "claim") as claim, self.assertRaises(pool.PoolUnavailable):
            await worker.publish_auto(AsyncMock(), self.manager, "@test", asyncio.Event())
        claim.assert_not_awaited()
        self.me.assert_not_awaited()


class ScriptTests(unittest.IsolatedAsyncioTestCase):
    async def test_bash_excludes_tls_failure_and_sorts_by_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            curl = Path(tmp) / "curl"
            curl.write_text("""#!/bin/bash
[[ -z $TELEGRAM_BOT_TOKEN ]] || exit 1
while (($#)); do
    case $1 in
        --proxy) proxy=$2 ;;
        -o) output=$2 ;;
    esac
    shift
done
echo '{"ok":false,"error_code":401}' > "$output"
case $proxy in
    *1.1.1.1*) echo '401 1.23' ;;
    *8.8.8.8*) echo '401 0.32' ;;
    *) exit 60 ;;
esac
""")
            curl.chmod(0o700)
            with patch.dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"], TELEGRAM_BOT_TOKEN="secret"):
                urls = await pool.rank_proxies([FIRST, SECOND, "socks5://9.9.9.9:1080"])
            self.assertEqual(urls, [SECOND, FIRST])
