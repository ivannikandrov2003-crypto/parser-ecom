"""On-demand Telegram VPN. Only a checked, leased Bot may be used for publication."""

import asyncio
import json
import logging
import os
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from .telegram_http import error_chain
from .vpn_transport import Tunnel

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Settings:
    idle: int = 60
    connect: int = 20
    health: int = 30
    retries: int = 3
    cooldown: int = 120

    @classmethod
    def from_env(cls):
        if os.getenv("TELEGRAM_VPN_FAIL_CLOSED", "true").lower() != "true":
            raise SystemExit("Режим on_demand требует TELEGRAM_VPN_FAIL_CLOSED=true")
        values = []
        for name, default in (("IDLE_TIMEOUT", 60), ("CONNECT_TIMEOUT", 20),
                              ("HEALTHCHECK_INTERVAL", 30), ("MAX_RETRIES", 3), ("COOLDOWN", 120)):
            value = os.getenv("TELEGRAM_VPN_" + name, str(default))
            if not value.isdecimal() or int(value) < 1:
                raise SystemExit(f"TELEGRAM_VPN_{name} должен быть положительным целым числом")
            values.append(int(value))
        return cls(*values)


@dataclass
class Profile:
    path: Path
    priority: int
    failures: int = 0
    retry_at: float = 0
    latency: float = 0
    setup: float = 0

    def rank(self):
        return self.failures, self.priority, self.latency + self.setup / 10


def profiles(directory=Path("/vpn")):
    try:
        manifest = directory / "profiles.json"
        if not manifest.is_file():
            logger.error("Нет /vpn/profiles.json. Отправка заблокирована до настройки и перезапуска.")
            return []
        entries = json.loads(manifest.read_text())
        if not isinstance(entries, list):
            raise ValueError
        result = []
        for item in entries:
            name = item["file"]
            priority = item.get("priority", 100)
            if not name or Path(name).name != name or type(priority) is not int:
                raise ValueError
            result.append(Profile(directory / name, priority))
        if len({p.path for p in result}) != len(result):
            raise ValueError
        if not result:
            logger.error("Список VPN пуст. Отправка заблокирована до настройки и перезапуска.")
        return result
    except (OSError, KeyError, ValueError, TypeError, AttributeError):
        raise SystemExit("Проверьте /vpn/profiles.json и уникальность имён профилей") from None


class VPN:
    def __init__(self, settings, candidates, token):
        self.settings = settings
        self.candidates = candidates
        self.token = token
        self.lock = asyncio.Lock()
        self.active = None
        self.idle_task = None
        self.closed = False
        self.broken = False

    async def disconnect(self, failed=False):
        if self.active:
            profile, tunnel, stack = self.active
            self.active = None
            if failed:
                profile.failures += 1
                profile.retry_at = monotonic() + self.settings.cooldown
            await stack.aclose()
            logger.info("VPN отключён (%s)", profile.path.name)

    async def expire(self):
        await asyncio.sleep(self.settings.idle)
        async with self.lock:
            self.idle_task = None
            await self.disconnect()

    async def close(self):
        async with self.lock:
            self.closed = True
            if self.idle_task:
                self.idle_task.cancel()
                self.idle_task = None
            await self.disconnect()

    def invalidate(self):
        # Called inside the lease when delivery failed at the transport layer.
        self.broken = True

    async def ready(self):
        for _ in range(self.settings.retries):
            if self.active:
                profile, tunnel, _stack = self.active
                if tunnel.alive() and monotonic() - self.checked < self.settings.health:
                    return tunnel.bot
            else:
                available = [p for p in self.candidates if monotonic() >= p.retry_at]
                if not available:
                    break
                profile = min(available, key=Profile.rank)
                tunnel = Tunnel(profile.path, self.token)
                self.active = profile, tunnel, AsyncExitStack()
            stage = "запуск туннеля"
            try:
                async with asyncio.timeout(self.settings.connect):
                    if tunnel.bot is None:
                        start = monotonic()
                        await self.active[2].enter_async_context(tunnel.open())
                        profile.setup = monotonic() - start
                    if not tunnel.alive():
                        raise ConnectionError
                    start = monotonic()
                    stage = "Telegram getMe"
                    await tunnel.bot.get_me()
                    self.checked = monotonic()
                    profile.latency = self.checked - start
                    profile.failures = max(0, profile.failures - 1)
                    logger.info("VPN %s, запуск %.2f с, Telegram getMe %.2f с",
                                profile.path.name, profile.setup, profile.latency)
                    return tunnel.bot
            except asyncio.CancelledError:
                await self.disconnect()
                raise
            except Exception as error:
                status = await tunnel.handshake_status() if profile.path.suffix == ".conf" else ""
                logger.warning("VPN %s недоступен на этапе %s (%s%s)",
                               profile.path.name, stage, error_chain(error), status)
                await self.disconnect(failed=True)
        return None

    @asynccontextmanager
    async def lease(self):
        # PostgreSQL serializes publication. Keep the same invariant for local callers,
        # including the idle timer, shutdown and a second concurrent send.
        async with self.lock:
            if self.closed:
                raise RuntimeError("VPN закрыт")
            if self.idle_task:
                self.idle_task.cancel()
                self.idle_task = None
            self.broken = False
            try:
                yield await self.ready()
            finally:
                if self.broken:
                    await self.disconnect(failed=True)
                elif self.active:
                    self.idle_task = asyncio.create_task(self.expire())


async def check_connection():
    from config import LOG_LEVEL, TELEGRAM_BOT_TOKEN

    logging.basicConfig(level=LOG_LEVEL)
    if not TELEGRAM_BOT_TOKEN:
        raise SystemExit("Задайте TELEGRAM_BOT_TOKEN")
    from .telegram_worker import create_bot, vpn_enabled
    from .telegram_proxy_pool import PoolUnavailable, ProxyPool

    if not vpn_enabled():
        async with create_bot(TELEGRAM_BOT_TOKEN) as bot:
            try:
                if isinstance(bot, ProxyPool):
                    await bot.ready()
                else:
                    await bot.get_me()
            except PoolUnavailable as error:
                raise SystemExit(str(error)) from None
            except Exception as error:
                raise SystemExit(f"Telegram getMe не пройден ({error_chain(error)})") from None
        logger.info("Telegram getMe выполнен, VPN выключен")
        return

    vpn = VPN(Settings.from_env(), profiles(), TELEGRAM_BOT_TOKEN)
    try:
        async with vpn.lease() as bot:
            if bot is None:
                raise SystemExit("Проверка VPN не пройдена")
    finally:
        await vpn.close()


if __name__ == "__main__":
    asyncio.run(check_connection())
