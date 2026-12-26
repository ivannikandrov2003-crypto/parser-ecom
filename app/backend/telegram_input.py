"""Read public Telegram channels using TDLib or their public web previews."""

import json
import os
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from getpass import getpass
from pathlib import Path
from threading import Lock
from time import monotonic

from bs4 import BeautifulSoup

from .parser import FeedArticle, FetchError, fetch_page, parse_date

CLIENT_LOCK = Lock()


class TDLib:
    def __init__(self, api_id, api_hash, directory):
        import tdjson

        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.api = tdjson
        self.api.td_execute(b'{"@type":"setLogVerbosityLevel","new_verbosity_level":0}')
        self.id = tdjson.td_create_client_id()
        self.lock = Lock()
        self.sequence = 0
        self.state = {}
        self.parameters = {
            "database_directory": str(directory),
            "files_directory": str(directory / "files"),
            "use_message_database": True,
            "api_id": api_id,
            "api_hash": api_hash,
            "system_language_code": "ru",
            "device_model": "parser-ecom",
            "application_version": "1.0",
        }

    def send(self, method, **params):
        self.sequence += 1
        self.api.td_send(self.id, json.dumps({
            "@type": method, "@extra": self.sequence, **params,
        }).encode())
        return self.sequence

    def receive(self, deadline):
        while (remaining := deadline - monotonic()) > 0:
            payload = self.api.td_receive(remaining)
            if not payload:
                break
            message = json.loads(payload)
            if message.get("@client_id") != self.id:
                continue
            if message["@type"] == "updateAuthorizationState":
                self.state = message["authorization_state"]
            return message
        raise FetchError("TDLib: истекло время ожидания ответа")

    def request(self, method, **params):
        request_id = self.send(method, **params)
        deadline = monotonic() + 10
        while True:
            result = self.receive(deadline)
            if result.get("@extra") == request_id:
                if result["@type"] == "error":
                    code = result.get("code")
                    retry = None
                    if code == 429:
                        retry = datetime.now(timezone.utc) + timedelta(minutes=30)
                    raise FetchError(f"TDLib: {method}, код {code}", retry_at=retry)
                return result

    def authorize(self, *, interactive=False):
        if not self.state:
            self.state = self.request("getAuthorizationState")
        while True:
            state = self.state.get("@type")
            if state == "authorizationStateReady":
                return
            if state == "authorizationStateWaitTdlibParameters":
                self.request("setTdlibParameters", **self.parameters)
            elif not interactive:
                raise FetchError("TDLib: требуется авторизация командой python -m app.backend.telegram_input")
            elif state == "authorizationStateWaitPhoneNumber":
                self.request("setAuthenticationPhoneNumber", phone_number=input("Телефон Telegram: ").strip())
            elif state == "authorizationStateWaitCode":
                self.request("checkAuthenticationCode", code=getpass("Код Telegram: ").strip())
            elif state == "authorizationStateWaitPassword":
                self.request("checkAuthenticationPassword", password=getpass("Пароль Telegram: "))
            elif state == "authorizationStateWaitEmailAddress":
                self.request("setAuthenticationEmailAddress", email_address=input("E-mail Telegram: ").strip())
            elif state == "authorizationStateWaitEmailCode":
                self.request("checkAuthenticationEmailCode",
                             code={"@type": "emailAddressAuthenticationCode", "code": getpass("Код из письма: ")})
            else:
                raise FetchError(f"TDLib: требуется вход через поддерживаемый способ ({state})")
            deadline = monotonic() + 15
            while self.state.get("@type") == state:
                self.receive(deadline)

    def articles(self, source, channel, cutoff):
        with self.lock:
            self.authorize()
            chat = self.request("searchPublicChat", username=channel)
            chat_id = chat["id"]
            articles = []
            offset = 0
            for _ in range(5):
                history = self.request("getChatHistory", chat_id=chat_id, from_message_id=offset, limit=30)
                messages = [message for message in history["messages"] if message["id"] != offset]
                if not messages:
                    break
                for message in messages:
                    date = datetime.fromtimestamp(message["date"], timezone.utc)
                    if date < cutoff:
                        return articles
                    body = telegram_message_text(message)
                    if body:
                        link = self.request("getMessageLink", chat_id=chat_id, message_id=message["id"])
                        articles.append(post(source, link["link"], date, body))
                offset = messages[-1]["id"]
            return articles


def telegram_message_text(message):
    content = message.get("content", {})
    return (content.get("text") or content.get("caption") or {}).get("text", "").strip()


def post(source, url, date, body):
    title = next(line.strip() for line in body.splitlines() if line.strip())
    return FeedArticle(source, title[:200], url, date, body=body)


def preview_articles(source, channel, content):
    soup = BeautifulSoup(content, "html.parser")
    articles = []
    for message in soup.select(".tgme_widget_message[data-post]"):
        text = message.select_one(".tgme_widget_message_text")
        time = message.select_one("time[datetime]")
        path = message["data-post"].split("/")
        if not text or not time or len(path) != 2 or path[0].casefold() != channel.casefold() or not path[1].isdigit():
            continue
        for line_break in text.find_all("br"):
            line_break.replace_with("\n")
        body = text.get_text().strip()
        date = parse_date(time["datetime"])
        if body and date:
            articles.append(post(source, f"https://t.me/{channel}/{path[1]}", date, body))
    if not articles:
        raise FetchError("Telegram: в публичной ленте нет доступных текстовых постов")
    return articles[::-1]


@lru_cache(maxsize=1)
def client():
    api_id = os.getenv("TDLIB_API_ID", "").strip()
    api_hash = os.getenv("TDLIB_API_HASH", "").strip()
    if not api_id and not api_hash:
        return None
    if not api_id.isdecimal() or not api_hash:
        raise FetchError("TDLib: заполните TDLIB_API_ID и TDLIB_API_HASH")
    directory = Path(os.getenv("TDLIB_SESSION_DIR") or Path.home() / ".local/state/parser-ecom/tdlib")
    try:
        return TDLib(int(api_id), api_hash, directory)
    except (ImportError, OSError):
        raise FetchError("TDLib: не удалось загрузить библиотеку или открыть каталог сессии") from None


def get_telegram_updates(source, channel, cutoff, *, preview=False):
    if not preview:
        with CLIENT_LOCK:
            telegram = client()
        if telegram is None:
            raise FetchError("TDLib: отсутствуют TDLIB_API_ID и TDLIB_API_HASH")
        return telegram.articles(source, channel, cutoff or datetime.now(timezone.utc) - timedelta(hours=24))
    page = fetch_page(f"https://t.me/s/{channel}")
    return preview_articles(source, channel, page.content)


def main():
    try:
        telegram = client()
        if telegram is None:
            raise FetchError("Заполните TDLIB_API_ID и TDLIB_API_HASH")
        try:
            telegram.authorize(interactive=True)
            print("Сессия TDLib готова.")
        finally:
            telegram.request("close")
            deadline = monotonic() + 10
            while telegram.state.get("@type") != "authorizationStateClosed":
                telegram.receive(deadline)
    except FetchError as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
