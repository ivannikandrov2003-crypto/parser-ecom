"""Публикация свежих обработанных новостей в Telegram."""

import asyncio
import logging
import os
import signal
from contextlib import AsyncExitStack
from html import escape
from re import fullmatch

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import (
    ClientDecodeError,
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.types import LinkPreviewOptions
from aiogram.utils.token import TokenValidationError, validate_token
from aiohttp import ClientConnectorError
from aiohttp_socks import ProxyConnectionError, ProxyError, ProxyTimeoutError
from psycopg import Error, OperationalError

from config import (
    LOG_LEVEL, TELEGRAM_BOT_TOKEN, TELEGRAM_CHANNEL_ID, TELEGRAM_CHANNEL_NAME,
    TELEGRAM_CHANNEL_URL, TELEGRAM_PROXY, TELEGRAM_PUBLISH_ENABLED,
)

from ..database import connect_async, try_lock_async
from ..shared.footnotes import attach_footnotes
from ..shared.news_quality import usable_summary
from .mtproxy import MTProxyBot, RetryDelivery, parse_mtproxy
from .telegram_http import ProxySession, error_chain
from .telegram_proxy_pool import PoolUnavailable, ProxyPool

logger = logging.getLogger(__name__)
TELEGRAM_LOCK = 51004
POLL_SECONDS = 5
PUBLISH_FROM = os.getenv("TELEGRAM_PUBLISH_FROM") or "-infinity"
RETRY_SECONDS = 60


def format_post(row):
    text, notes = attach_footnotes(row["text"], row["source_footnotes"])
    source = f'<a href="{escape(row["source"])}">{escape(row["source_name"])}</a>'
    name = escape(TELEGRAM_CHANNEL_NAME)
    if TELEGRAM_CHANNEL_URL:
        name = f'<a href="{escape(TELEGRAM_CHANNEL_URL)}">{name}</a>'
    paragraphs = [f"{escape(text.rstrip('.'))}, — {source}."]
    if notes:
        paragraphs.append("\n".join(f'{escape(note["marker"])} {escape(note["text"])}' for note in notes))
    paragraphs.append(f"⚡️ {name}")
    return "\n\n".join(paragraphs)


async def has_pending(db):
    # Preserve the existing freshness policy at admission, even across a long VPN outage.
    await db.execute(
        """
        UPDATE news n SET telegram_vpn_pending = true FROM raw_news r
        WHERE r.id = n.raw_news_id AND r.checked AND r.is_ecom AND NOT n.is_posted
          AND NOT n.telegram_vpn_pending AND n.telegram_next_attempt_at <= now()
          AND r.published_at BETWEEN greatest(now() - interval '24 hours', %s::timestamptz) AND now()
        """,
        (PUBLISH_FROM,),
    )
    cursor = await db.execute(
        """
        SELECT 1 FROM news n JOIN raw_news r ON r.id = n.raw_news_id
        WHERE r.checked AND r.is_ecom AND NOT n.is_posted
          AND n.telegram_vpn_pending AND n.telegram_next_attempt_at <= now() LIMIT 1
        """
    )
    return await cursor.fetchone() is not None


# The read-only batch check and the atomic claim must see the same eligible rows.
READY_FILTER = """
    WHERE r.checked AND r.is_ecom AND NOT n.is_posted
      AND n.telegram_next_attempt_at <= now()
      AND n.telegram_vpn_pending = %s
      AND (n.telegram_vpn_pending OR r.published_at BETWEEN greatest(now() - interval '24 hours', %s::timestamptz) AND now())
"""


async def publish_auto(db, pool, channel, stop):
    cursor = await db.execute(
        f"SELECT 1 FROM news n JOIN raw_news r ON r.id = n.raw_news_id {READY_FILTER} LIMIT 1",
        (False, PUBLISH_FROM),
    )
    if await cursor.fetchone() is None:
        await pool.end_batch()
        return POLL_SECONDS
    # No row has been claimed yet. Recheck eligibility atomically after the scan.
    bot = await pool.ready(stop)
    if stop.is_set():
        return POLL_SECONDS
    return await publish_next(db, bot, channel)


async def claim(db, via_vpn=False):
    cursor = await db.execute(
        f"""
        WITH candidate AS (
            SELECT n.id, n.text, r.keywords, r.source, r.source_name, r.source_footnotes
            FROM news n JOIN raw_news r ON r.id = n.raw_news_id
            {READY_FILTER}
            ORDER BY n.id LIMIT 1 FOR UPDATE OF n SKIP LOCKED
        )
        UPDATE news n SET telegram_next_attempt_at = NULL
        FROM candidate c WHERE n.id = c.id RETURNING c.*
        """,
        (via_vpn, PUBLISH_FROM),
    )
    return await cursor.fetchone()


async def defer(db, news_id, delay):
    await db.execute(
        "UPDATE news SET telegram_next_attempt_at = now() + make_interval(secs => %s) WHERE id = %s",
        (delay, news_id),
    )
    return delay


async def publish_next(db, bot, channel, vpn=None):
    session = getattr(bot, "session", None)
    proxy = session if isinstance(session, ProxySession) else None
    if proxy and proxy.needs_check:
        try:
            await bot.get_me()
        except (TelegramAPIError, ClientDecodeError, OSError, ProxyConnectionError, ProxyTimeoutError, ProxyError) as error:
            delay = max(1, error.retry_after) if isinstance(error, TelegramRetryAfter) else RETRY_SECONDS
            logger.warning("Проверка Telegram getMe через прокси не прошла (%s). "
                           "Очередь не изменена. Повтор через %s с.", error_chain(error), delay)
            return delay
        proxy.needs_check = False

    row = await claim(db, via_vpn=vpn is not None)
    if row is None:
        return POLL_SECONDS

    news_id = row["id"]
    if not usable_summary(row["text"], row["keywords"] or ()):
        logger.warning("Неполный текст news_id=%s. Запись оставлена на проверку.", news_id)
        return 0
    try:
        message = await bot.send_message(
            chat_id=channel,
            text=format_post(row),
            parse_mode="HTML",
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    except RetryDelivery as error:
        logger.warning("%s для news_id=%s. Повтор через %s с.", error, news_id, error.seconds)
        return await defer(db, news_id, error.seconds)
    except (ProxyConnectionError, ProxyTimeoutError, ProxyError) as error:
        if proxy:
            proxy.needs_check = True
        if vpn:
            vpn.invalidate()
        delay = POLL_SECONDS if vpn else RETRY_SECONDS
        logger.warning("Ошибка подключения к прокси Telegram для news_id=%s (%s). Повтор через %s с.",
                       news_id, type(error).__name__, delay)
        return await defer(db, news_id, delay)
    except TelegramRetryAfter as error:
        logger.warning("Telegram ограничил частоту отправки для news_id=%s", news_id)
        return await defer(db, news_id, max(1, error.retry_after))
    except (TelegramUnauthorizedError, TelegramForbiddenError, TelegramNotFound):
        logger.warning("Telegram отклонил доступ. Проверьте токен, канал и права бота на публикацию.")
        return await defer(db, news_id, RETRY_SECONDS)
    except TelegramBadRequest as error:
        if "chat not found" in error.message.lower():
            logger.warning("Telegram не нашёл канал. Проверьте TELEGRAM_CHANNEL_ID и доступ бота.")
            return await defer(db, news_id, RETRY_SECONDS)
        logger.warning("Telegram отклонил публикацию news_id=%s. Запись требует проверки.", news_id)
        return 0
    except (TelegramAPIError, ClientDecodeError, OSError) as error:
        if proxy:
            proxy.needs_check = True
            if not proxy.started and isinstance(error, (TelegramNetworkError, OSError)):
                logger.warning("Сбой до отправки news_id=%s через прокси (%s). Повтор через %s с.",
                               news_id, error_chain(error), RETRY_SECONDS)
                return await defer(db, news_id, RETRY_SECONDS)
        if vpn and isinstance(error, (TelegramNetworkError, ClientDecodeError, OSError)):
            vpn.invalidate()
            if not bot.session.started:
                logger.warning("Обрыв VPN до отправки news_id=%s (%s)", news_id, type(error).__name__)
                return await defer(db, news_id, POLL_SECONDS)
        if not proxy and isinstance(error, TelegramNetworkError) and isinstance(error.__cause__, ClientConnectorError):
            logger.warning("Не удалось подключиться к Telegram для news_id=%s", news_id)
            return await defer(db, news_id, RETRY_SECONDS)
        logger.warning("Исход отправки news_id=%s неизвестен (%s). Запись требует проверки.",
                       news_id, error_chain(error))
        return RETRY_SECONDS if proxy else POLL_SECONDS

    logger.info("Telegram подтвердил news_id=%s, message_id=%s", news_id, message.message_id)
    await db.execute(
        "UPDATE news SET is_posted = true, telegram_vpn_pending = false, telegram_message_id = %s WHERE id = %s",
        (message.message_id, news_id),
    )
    return 0


async def publish_via_vpn(db, vpn, channel):
    if not await has_pending(db):
        return POLL_SECONDS
    async with vpn.lease() as bot:
        if bot is None:
            return POLL_SECONDS
        return await publish_next(db, bot, channel, vpn)


async def run(bot, channel, vpn=None):
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    async with AsyncExitStack() as stack:
        if vpn:
            stack.push_async_callback(vpn.close)
        else:
            await stack.enter_async_context(bot)
        while not stop.is_set():
            delay = POLL_SECONDS
            try:
                async with await connect_async() as db:
                    if stop.is_set():
                        break
                    async with try_lock_async(db, TELEGRAM_LOCK) as acquired:
                        if acquired:
                            if vpn:
                                delay = await publish_via_vpn(db, vpn, channel)
                            elif isinstance(bot, ProxyPool):
                                delay = await publish_auto(db, bot, channel, stop)
                            else:
                                delay = await publish_next(db, bot, channel)
            except PoolUnavailable as error:
                delay = error.delay
                logger.warning("%s. Очередь не изменена. Повтор через %s с.", error, delay)
            except OperationalError as error:
                if stop.is_set():
                    break
                if error.sqlstate in ("57P01", "57P02", "57P03") or "the database system is shutting down" in str(error):
                    logger.warning("PostgreSQL перезапускается. Повтор через %s с", POLL_SECONDS)
                else:
                    logger.exception("Ошибка подключения к PostgreSQL при публикации в Telegram")
            except Error:
                logger.exception("Ошибка PostgreSQL при публикации в Telegram")
            try:
                await asyncio.wait_for(stop.wait(), delay)
            except TimeoutError:
                pass


def vpn_enabled():
    mode = os.getenv("TELEGRAM_VPN_MODE", "").strip().lower() or "off"
    if mode not in ("off", "on_demand"):
        raise SystemExit("TELEGRAM_VPN_MODE должен быть off или on_demand")
    return mode == "on_demand"


def create_bot(token):
    proxy = parse_mtproxy(TELEGRAM_PROXY)
    if proxy or TELEGRAM_PROXY == "auto":
        try:
            validate_token(token)
        except TokenValidationError:
            raise SystemExit("Некорректный формат TELEGRAM_BOT_TOKEN.") from None
        if TELEGRAM_PROXY == "auto":
            return ProxyPool(token)
        logger.info("Для публикации в Telegram включён MTProxy.")
        return MTProxyBot(token, proxy)
    try:
        session = ProxySession(timeout=15, proxy=TELEGRAM_PROXY) if TELEGRAM_PROXY else AiohttpSession(timeout=15)
    except ValueError:
        raise SystemExit("Проверьте PROXY_URL или TELEGRAM_PROXY. Пример формата — socks5://host:1080") from None
    if TELEGRAM_PROXY:
        logger.info("Для публикации в Telegram включён прокси.")
    try:
        return Bot(token, session=session)
    except TokenValidationError:
        raise SystemExit("Некорректный формат TELEGRAM_BOT_TOKEN.") from None


def main():
    logging.basicConfig(level=LOG_LEVEL)
    if not TELEGRAM_PUBLISH_ENABLED:
        logger.info("Публикация в Telegram отключена для этого окружения.")
        return
    if not TELEGRAM_BOT_TOKEN and not TELEGRAM_CHANNEL_ID:
        logger.info("Для публикации задайте TELEGRAM_BOT_TOKEN и TELEGRAM_CHANNEL_ID.")
        return
    if not TELEGRAM_BOT_TOKEN or not fullmatch(r"@[a-zA-Z0-9_]{1,32}|-[1-9][0-9]{0,15}", TELEGRAM_CHANNEL_ID):
        raise SystemExit("Укажите токен бота и TELEGRAM_CHANNEL_ID в формате @username или отрицательного ID.")
    channel = int(TELEGRAM_CHANNEL_ID) if TELEGRAM_CHANNEL_ID.startswith("-") else TELEGRAM_CHANNEL_ID
    if vpn_enabled():
        from .telegram_vpn import Settings, VPN, profiles

        try:
            validate_token(TELEGRAM_BOT_TOKEN)
        except TokenValidationError:
            raise SystemExit("Некорректный формат TELEGRAM_BOT_TOKEN.") from None
        vpn = VPN(Settings.from_env(), profiles(), TELEGRAM_BOT_TOKEN)
        asyncio.run(run(None, channel, vpn))
        return
    asyncio.run(run(create_bot(TELEGRAM_BOT_TOKEN), channel))


if __name__ == "__main__":
    main()
