"""Синхронный клиент GigaChat Lite для классификации новостей."""

import logging
from base64 import b64encode
from re import fullmatch
from threading import Lock
from time import time
from typing import Any
from uuid import uuid4

import requests
from pydantic import BaseModel, ConfigDict, ValidationError, model_validator
from tenacity import before_sleep_log, retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from ..shared.news_quality import usable_summary
from . import prompts
from .post_format import format_errors
from .settings import (
    GIGACHAT_CA_BUNDLE,
    GIGACHAT_CHAT_MODEL,
    GIGACHAT_CLIENT_ID,
    GIGACHAT_CLIENT_SECRET,
    GIGACHAT_SCOPE,
    NEWS_MAX_KEYWORDS,
)

logger = logging.getLogger(__name__)

OAUTH_URL = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"
API_URL = "https://api.giga.chat/v1"
TOKEN_REFRESH_MARGIN = 30


class GigaChatError(RuntimeError):
    """Ошибка настройки, запроса или ответа GigaChat."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class GigaChatResponseError(GigaChatError):
    """Ответ модели не соответствует контракту классификации."""


def generate_checked(draft, style, kind, retry="", *, attempts=3):
    """Повторяет авторскую генерацию с описанием ошибок предыдущей попытки."""
    if attempts < 1:
        raise ValueError("Нужна хотя бы одна попытка")
    for _ in range(attempts):
        text = draft(retry)
        errors = format_errors(text, kind, style)
        if not errors:
            return text
        retry = "Перепиши текст. Исправь ошибки: " + ". ".join(errors)
    raise GigaChatResponseError(f"Формат {kind} не прошёл проверку: {'; '.join(errors)}")


class _TemporaryGigaChatError(GigaChatError):
    """Сбой GigaChat, при котором запрос можно повторить."""


class Classification(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    is_ecom: bool
    text: str | None
    keywords: list[str]

    @model_validator(mode="after")
    def validate_result(self):
        if not self.is_ecom:
            if self.text is not None or self.keywords:
                raise ValueError("Для нерелевантной новости ожидаются null и пустой список")
            return self
        if not self.text or not self.text.strip() or not 1 <= len(self.keywords) <= NEWS_MAX_KEYWORDS:
            raise ValueError("Для e-commerce нужны выжимка и ключевые слова")
        self.text = self.text.strip()
        terms = {}
        for value in self.keywords:
            term = " ".join(value.split())
            if not term or len(term) > 120:
                raise ValueError("Некорректное ключевое слово")
            terms.setdefault(term.casefold(), term)
        self.keywords = list(terms.values())
        return self


CLASSIFICATION_RESPONSE_FORMAT = {
    "type": "json_schema",
    "schema": Classification.model_json_schema(),
    "strict": True,
}


class GigaChatClient:
    """Кэширует токен OAuth на время жизни клиента."""

    def __init__(self) -> None:
        if not GIGACHAT_CLIENT_ID.strip() or not GIGACHAT_CLIENT_SECRET.strip():
            raise GigaChatError("Укажите GIGACHAT_CLIENT_ID и GIGACHAT_CLIENT_SECRET в .env")
        if not GIGACHAT_SCOPE.strip():
            raise GigaChatError("Укажите GIGACHAT_SCOPE в .env")

        credentials = f"{GIGACHAT_CLIENT_ID}:{GIGACHAT_CLIENT_SECRET}".encode()
        self._basic_token = b64encode(credentials).decode("ascii")
        self._session = requests.Session()
        self._token_lock = Lock()
        self._access_token = ""
        self._expires_at = 0.0

    def close(self) -> None:
        """Закрывает HTTP-сессию клиента."""
        self._session.close()

    def complete(
        self,
        system: str,
        message: str,
        max_tokens: int = 1800,
        temperature: float = 0.4,
        *,
        model=GIGACHAT_CHAT_MODEL,
        schema=None,
        usage=None,
    ) -> str:
        payload = {
            "model": model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": message}],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if schema:
            payload["response_format"] = {"type": "json_schema", "schema": schema, "strict": True}
        response = self._authorized_post("chat/completions", payload)
        if usage is not None:
            for field in ("prompt_tokens", "completion_tokens"):
                usage[field] += int((response.get("usage") or {}).get(field, 0))
        try:
            choice = response["choices"][0]
            content = choice["message"]["content"]
            if choice["finish_reason"] == "stop" and isinstance(content, str) and content.strip():
                return content.strip()
        except KeyError, TypeError, IndexError:
            pass
        raise GigaChatResponseError("GigaChat не вернул законченный текст")

    def classify(
        self, title: str, text: str, *, is_feed_excerpt: bool = False, system: str | None = None
    ) -> Classification:
        feedback = ""
        for _ in range(2):
            result = self._classify(title, text, is_feed_excerpt, feedback, system=system)
            if not result.is_ecom:
                return result
            errors = format_errors(result.text, "short")
            if not usable_summary(result.text, result.keywords):
                errors.append("напиши полное предложение о событии с действием и объектом")
            if not errors:
                return result
            feedback = ". ".join(errors)
        raise GigaChatResponseError(f"Выжимка не прошла проверку после двух попыток: {feedback}")

    def _classify(self, title, text, is_feed_excerpt, feedback, system=None):
        message = prompts.user_prompt(title, text, is_feed_excerpt=is_feed_excerpt, feedback=feedback)
        # Lite получает запрос со схемой результата, без параметров reasoning.
        response = self._authorized_post(
            "chat/completions",
            {
                "model": GIGACHAT_CHAT_MODEL,
                "messages": [
                    {"role": "system", "content": system if system is not None else prompts.system_prompt()},
                    {"role": "user", "content": message},
                ],
                "temperature": 0.1,
                "max_tokens": 700,
                "response_format": CLASSIFICATION_RESPONSE_FORMAT,
            },
        )
        try:
            choice = response["choices"][0]
        except KeyError, IndexError, TypeError:
            choice = None
        if not isinstance(choice, dict):
            raise GigaChatResponseError("Ответ GigaChat не содержит классификацию")

        finish_reason = choice.get("finish_reason")
        if finish_reason not in ("stop", "length", "blacklist", "error", "function_call"):
            finish_reason = "unknown"
        usage = response.get("usage")
        total_tokens = usage.get("total_tokens") if isinstance(usage, dict) else None
        diagnostics = (
            f"finish_reason={finish_reason}, total_tokens={total_tokens if type(total_tokens) is int else 'unknown'}"
        )
        if finish_reason in ("length", "blacklist", "error"):
            raise GigaChatResponseError(f"GigaChat прервал генерацию ({diagnostics})")
        try:
            content = choice["message"]["content"]
            if isinstance(content, str):
                fenced = fullmatch(r"```(?:json)?\s*([\s\S]*?)\s*```", content.strip())
                if fenced:
                    content = fenced.group(1)
            return Classification.model_validate_json(content)
        except ValidationError as error:
            reasons = ", ".join(item["type"] for item in error.errors(include_input=False))
            raise GigaChatResponseError(
                f"GigaChat вернул некорректную классификацию ({reasons}, {diagnostics})"
            ) from None
        except KeyError, TypeError:
            raise GigaChatResponseError(f"Ответ GigaChat не содержит классификацию ({diagnostics})") from None

    def _get_token(self, rejected_token: str | None = None) -> str:
        """Обновляет токен перед истечением срока или после отказа API."""
        with self._token_lock:
            if (
                self._access_token
                and self._access_token != rejected_token
                and time() + TOKEN_REFRESH_MARGIN < self._expires_at
            ):
                return self._access_token

            self._access_token = ""
            response = self._post(OAUTH_URL, f"Basic {self._basic_token}", form={"scope": GIGACHAT_SCOPE})
            token = response.get("access_token")
            expires_at = response.get("expires_at")
            if not isinstance(token, str) or not token.strip() or type(expires_at) is not int:
                raise GigaChatError("GigaChat OAuth вернул некорректный токен или срок действия")
            # OAuth может сообщать Unix-время в секундах или миллисекундах.
            if expires_at >= 10**12:
                expires_at_seconds = expires_at / 1000
            else:
                expires_at_seconds = float(expires_at)
            if expires_at_seconds <= time():
                raise GigaChatError("GigaChat OAuth вернул просроченный токен")
            self._access_token = token
            self._expires_at = expires_at_seconds
            return token

    def _authorized_post(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Повторяет запрос с новым токеном один раз после HTTP 401."""
        url = f"{API_URL}/{endpoint}"
        token = self._get_token()
        try:
            return self._post(url, f"Bearer {token}", payload=payload)
        except GigaChatError as error:
            if error.status_code != 401:
                raise
        token = self._get_token(rejected_token=token)
        return self._post(url, f"Bearer {token}", payload=payload)

    @retry(
        retry=retry_if_exception_type(_TemporaryGigaChatError),
        stop=stop_after_attempt(3),
        wait=wait_exponential(min=1, max=4),
        before_sleep=before_sleep_log(logger, logging.WARNING),
        reraise=True,
    )
    def _post(
        self,
        url: str,
        authorization: str,
        *,
        form: dict[str, str] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Отправляет запрос GigaChat и повторяет временные сбои."""
        headers = {"Authorization": authorization, "Accept": "application/json"}
        if form is not None:
            headers["RqUID"] = str(uuid4())
        try:
            response = self._session.post(
                url,
                headers=headers,
                data=form,
                json=payload,
                timeout=(5, 45),
                verify=GIGACHAT_CA_BUNDLE or True,
                allow_redirects=False,
            )
        except requests.exceptions.SSLError:
            raise GigaChatError("Не удалось проверить TLS GigaChat. Проверьте GIGACHAT_CA_BUNDLE") from None
        except requests.Timeout, requests.ConnectionError:
            raise _TemporaryGigaChatError(f"Сетевой сбой при запросе GigaChat к {url}") from None
        except requests.RequestException:
            raise GigaChatError(f"Не удалось отправить запрос GigaChat к {url}") from None
        except OSError:
            raise GigaChatError("Не удалось прочитать сертификаты GigaChat. Проверьте GIGACHAT_CA_BUNDLE") from None

        status = response.status_code
        if status in {408, 429} or 500 <= status < 600:
            raise _TemporaryGigaChatError(f"GigaChat ответил HTTP {status} на запрос к {url}", status)
        if url == OAUTH_URL and status in {400, 401, 403}:
            raise GigaChatError(f"GigaChat OAuth ответил HTTP {status}. Проверьте ключи и scope в .env", status)
        if status == 402 and payload is not None:
            model = payload["model"]
            raise GigaChatError(f"Для модели {model} недоступны токены. Проверьте лимит в кабинете GigaChat.", status)
        if not 200 <= status < 300:
            raise GigaChatError(f"GigaChat ответил HTTP {status} на запрос к {url}", status)
        response_error = GigaChatResponseError if payload is not None else GigaChatError
        try:
            result = response.json()
        except ValueError:
            raise response_error(f"GigaChat вернул некорректный JSON для {url}") from None
        if not isinstance(result, dict):
            raise response_error(f"GigaChat вернул неожиданный формат ответа для {url}")
        return result
