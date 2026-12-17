"""Select a public SOCKS5 endpoint before acquiring the publication lock."""

import asyncio
import logging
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
REFRESH_SECONDS = 1800
RETRY_SECONDS = 60
BATCH_SIZE = 4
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


async def probe(url):
    # Check the HTTPS endpoint without involving the actual bot or posting anything.
    try:
        async with Bot("123:invalid", session=ProxySession(proxy=url, timeout=7)) as bot:
            await bot.get_me()
    except TelegramUnauthorizedError:
        return True  # Expected Bot API response to an invalid token.
    except CONNECTION_ERRORS:
        pass
    return False


class PoolUnavailable(Exception):
    def __init__(self, reason, delay=RETRY_SECONDS):
        super().__init__(reason)
        self.delay = max(1, delay)


class ProxyPool:
    def __init__(self, token):
        self.token = token
        self.urls = []
        self.refresh_at = 0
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

    async def refresh(self):
        if monotonic() < self.refresh_at:
            return
        try:
            self.urls = await download()
        except (OSError, ValueError, asyncio.TimeoutError, ClientError) as error:
            self.refresh_at = monotonic() + RETRY_SECONDS
            logger.warning("Не удалось обновить socks5.txt (%s), в памяти %s адресов",
                           error_chain(error), len(self.urls))
            return
        self.refresh_at = monotonic() + REFRESH_SECONDS
        logger.info("Загружено %s SOCKS5-прокси из socks5.txt", len(self.urls))

    async def ready(self, stop=None):
        await self.refresh()
        failed = None
        if self.active:
            url = self.active.session.proxy
            if self.active.session.needs_check or url not in self.urls:
                failed = url
                await self.discard()
            elif monotonic() - self.checked_at < RETRY_SECONDS:
                return self.active
            elif await self.check_active():
                return self.active
            else:
                failed = url

        candidates = [url for url in self.urls if url != failed]
        for start in range(0, len(candidates), BATCH_SIZE):
            if stop and stop.is_set():
                break
            if start and start % 20 == 0:
                logger.info("Проверено %s из %s SOCKS5-прокси, поиск продолжается", start, len(candidates))
            batch = candidates[start:start + BATCH_SIZE]
            results = await asyncio.gather(*(probe(url) for url in batch))
            for url, ok in zip(batch, results):
                if stop and stop.is_set():
                    break
                if not ok:
                    continue
                self.active = Bot(self.token, session=ProxySession(proxy=url, timeout=15))
                if await self.check_active():
                    logger.info("Выбран SOCKS5 %s, Telegram getMe выполнен", url)
                    return self.active
        self.refresh_at = 0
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
