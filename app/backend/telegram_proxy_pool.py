"""Select a verified SOCKS5 endpoint for each batch of Telegram posts."""

import asyncio
import logging
import os
import signal
from pathlib import Path
from ipaddress import IPv4Address
from time import monotonic
from urllib.parse import parse_qs, urlsplit

from aiogram import Bot
from aiogram.exceptions import ClientDecodeError, TelegramAPIError, TelegramRetryAfter, TelegramUnauthorizedError
from aiohttp import ClientError, ClientSession, ClientTimeout
from aiohttp_socks import ProxyConnectionError, ProxyError, ProxyTimeoutError

from .telegram_http import ProxySession, error_chain

logger = logging.getLogger(__name__)
SOURCE = "https://raw.githubusercontent.com/kort0881/telegram-proxy-collector/main/socks5.txt"
RETRY_SECONDS = 60
CHECK_SCRIPT = Path(__file__).with_name("check_telegram_socks5.sh")
MAX_BYTES = 256 * 1024
CONNECTION_ERRORS = (TelegramAPIError, ClientDecodeError, ClientError, OSError,
                     ProxyConnectionError, ProxyTimeoutError, ProxyError)


def parse_list(text):
    """Only accept public IPv4 literals from the untrusted list. Never resolve hostnames."""
    urls = {}
    for line in text.splitlines():
        if not line.startswith("tg://socks?"):
            continue
        try:
            params = parse_qs(urlsplit(line).query, strict_parsing=True, keep_blank_values=True)
            if set(params) != {"server", "port"}:
                continue
            host, = params["server"]
            port, = params["port"]
            ip = IPv4Address(host)
            if not ip.is_global or ip.is_multicast or ip.is_reserved:
                continue
            if port.isascii() and port.isdecimal() and 1 <= int(port) <= 65535:
                urls[f"socks5://{ip}:{int(port)}"] = None
        except ValueError:
            continue
    return list(urls)


async def download():
    async with ClientSession(timeout=ClientTimeout(total=10)) as http:
        async with http.get(SOURCE, allow_redirects=False) as response:
            if response.status != 200:
                raise ValueError("Unexpected proxy list response")
            data = bytearray()
            async for chunk in response.content.iter_chunked(8192):
                data.extend(chunk)
                if len(data) > MAX_BYTES:
                    raise ValueError("Proxy list too large")
    urls = parse_list(data.decode("utf-8-sig"))
    if not urls:
        raise ValueError("No valid SOCKS5 entries")
    return urls


async def rank_proxies(urls, stop=None):
    if not urls:
        return []
    # The checker needs neither bot credentials nor database access.
    proc = await asyncio.create_subprocess_exec(
        "bash", str(CHECK_SCRIPT), env={"PATH": os.environ.get("PATH", os.defpath)},
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, start_new_session=True,
    )
    task = asyncio.create_task(proc.communicate(("\n".join(urls) + "\n").encode()))
    interrupted = asyncio.create_task(stop.wait()) if stop is not None else None
    try:
        tasks = [task, interrupted] if interrupted else [task]
        done, _ = await asyncio.wait(tasks, timeout=240, return_when=asyncio.FIRST_COMPLETED)
        if task not in done:
            raise PoolUnavailable("Проверка SOCKS5 остановлена или превышен тайм-аут")
        output, _ = task.result()
        if proc.returncode:
            raise PoolUnavailable("Скрипт проверки SOCKS5 завершился с ошибкой")
        allowed = set(urls)
        return [url for url in output.decode().splitlines() if url in allowed]
    finally:
        if interrupted:
            interrupted.cancel()
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        await asyncio.gather(*tasks, return_exceptions=True)


class PoolUnavailable(Exception):
    def __init__(self, reason, delay=RETRY_SECONDS):
        super().__init__(reason)
        self.delay = max(1, delay)


class ProxyPool:
    def __init__(self, token):
        self.token = token
        self.urls = []
        self.ranked = []
        self.checked_at = 0
        self.active = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.discard()

    async def discard(self):
        if self.active:
            await self.active.session.close()
            self.active = None

    async def end_batch(self):
        await self.discard()
        self.ranked = []

    async def start_batch(self, stop):
        try:
            self.urls = await download()
        except (OSError, ValueError, ClientError) as error:
            logger.warning("Не удалось обновить socks5.txt (%s), в памяти %s адресов",
                           error_chain(error), len(self.urls))
        if stop and stop.is_set():
            return
        logger.info("Начало рассылки. Проверяем %s SOCKS5-прокси", len(self.urls))
        try:
            self.ranked = await rank_proxies(self.urls, stop)
        except OSError as error:
            raise PoolUnavailable(f"Ошибка запуска проверки SOCKS5 ({error_chain(error)})") from None
        logger.info("Проверку Telegram API прошли %s из %s прокси", len(self.ranked), len(self.urls))

    async def ready(self, stop=None):
        if self.active:
            if self.active.session.needs_check:
                await self.discard()
            elif monotonic() - self.checked_at < RETRY_SECONDS or await self.check_active():
                return self.active
        if not self.ranked:
            await self.start_batch(stop)
        while self.ranked and not (stop and stop.is_set()):
            url = self.ranked.pop(0)
            self.active = Bot(self.token, session=ProxySession(proxy=url, timeout=15))
            if await self.check_active():
                logger.info("Выбран SOCKS5 %s, Telegram getMe выполнен", url)
                return self.active
        raise PoolUnavailable("Нет рабочего SOCKS5-прокси")

    async def check_active(self):
        try:
            await self.active.get_me()
        except TelegramRetryAfter as error:
            await self.discard()
            raise PoolUnavailable("Telegram ограничил частоту запросов", error.retry_after) from None
        except TelegramUnauthorizedError:
            await self.discard()
            raise PoolUnavailable("Telegram отклонил токен бота") from None
        except CONNECTION_ERRORS as error:
            logger.warning("Проверка SOCKS5 не прошла (%s)", error_chain(error))
            await self.discard()
            return False
        self.checked_at = monotonic()
        self.active.session.needs_check = False
        return True
