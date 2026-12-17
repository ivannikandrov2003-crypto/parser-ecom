"""Telegram bot transport for MTProxy links. Never fall back to a direct connection."""

import asyncio
import os
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

from telethon import TelegramClient, connection, errors
from telethon.sessions import MemorySession


def parse_mtproxy(url):
    if not url or not url.lower().startswith(("https://", "http://", "tg://")):
        return None
    try:
        link = urlsplit(url)
        if link.scheme == "tg":
            if link.netloc.lower() != "proxy" or link.path not in ("", "/"):
                raise ValueError
        elif link.hostname not in ("t.me", "telegram.me"):
            return None
        elif link.netloc.lower() != link.hostname or link.path.rstrip("/") != "/proxy":
            raise ValueError
        params = parse_qs(link.query, keep_blank_values=True, strict_parsing=True)
        server, = params["server"]
        port, = params["port"]
        secret, = params["secret"]
        if not re.fullmatch(r"[a-zA-Z0-9.-]+", server) or not port.isascii() or not port.isdecimal():
            raise ValueError
        if not 1 <= int(port) <= 65535 or not re.fullmatch(r"(?:dd)?[a-f0-9]{32}", secret.lower()):
            raise ValueError
        # Telethon strips a lowercase dd/ee prefix even from a bare 16-byte secret.
        secret = "dd" + secret[-32:].lower()
        return server, int(port), secret
    except (KeyError, ValueError):
        raise SystemExit("Check the MTProxy link in PROXY_URL (server, port, secret hex or dd).") from None


class RetryDelivery(Exception):
    def __init__(self, reason, seconds=60):
        super().__init__(reason)
        self.seconds = max(1, seconds)


@dataclass(frozen=True)
class Receipt:
    message_id: int


class MTProxyBot:
    def __init__(self, token, proxy):
        api_id = os.getenv("API_ID", "").strip()
        api_hash = os.getenv("API_HASH", "").strip()
        if not api_id and not api_hash:
            api_id = os.getenv("TDLIB_API_ID", "").strip()
            api_hash = os.getenv("TDLIB_API_HASH", "").strip()
        if not re.fullmatch(r"[1-9][0-9]{0,9}", api_id) or int(api_id) > 2147483647 or not re.fullmatch(
            r"[0-9a-fA-F]{32}", api_hash
        ):
            raise SystemExit("For MTProxy set API_ID and API_HASH (or TDLIB_API_ID and TDLIB_API_HASH).")
        self.token = token
        self.client = TelegramClient(
            MemorySession(), int(api_id), api_hash, proxy=proxy,
            connection=connection.ConnectionTcpMTProxyRandomizedIntermediate,
            receive_updates=False, auto_reconnect=False, connection_retries=1,
            request_retries=2, flood_sleep_threshold=0, timeout=10,
        )
        self.authorized = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.client.disconnect()

    async def get_me(self):
        async with asyncio.timeout(30):
            if not self.client.is_connected():
                self.authorized = False
                await self.client.connect()
            me = await self.client.sign_in(bot_token=self.token)
            if not me or not me.bot or str(me.id) != self.token.split(":", 1)[0]:
                raise ConnectionError("Telegram did not confirm the bot")
            self.authorized = True
            return me

    async def send_message(self, *, chat_id, text, parse_mode, link_preview_options):
        sending = False
        try:
            if not self.authorized or not self.client.is_connected():
                await self.get_me()
            async with asyncio.timeout(20):
                peer = await self.client.get_input_entity(chat_id)
                sending = True
                message = await self.client.send_message(
                    peer, text, parse_mode=parse_mode.lower(),
                    link_preview=not link_preview_options.is_disabled,
                )
                if not message or not message.id:
                    raise OSError
                return Receipt(message.id)
        except (errors.FloodWaitError, errors.SlowModeWaitError, errors.FloodPremiumWaitError) as error:
            raise RetryDelivery("Telegram rate limit", error.seconds) from None
        except (errors.UnauthorizedError, errors.ForbiddenError, errors.ChatAdminRequiredError,
                errors.ChannelPrivateError, errors.ChatWriteForbiddenError):
            self.authorized = False
            raise RetryDelivery("Check the token, channel and bot permissions") from None
        except Exception as error:
            if not sending:
                raise RetryDelivery(f"MTProxy connection or channel lookup ({type(error).__name__})") from None
            # Once the RPC has started there is no guarantee the post did not go through.
            raise OSError("Telegram did not confirm delivery via MTProxy") from None
