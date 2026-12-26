"""Загрузка промптов из md-файлов и сборка пользовательских сообщений для GigaChat."""

from pathlib import Path
from re import findall

from config import ECOM_TOPIC_KEYWORDS
from .settings import NEWS_MAX_KEYWORDS

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"

ARTICLE_INPUT_CHARS = 24_000


def _normalized_words(text: str) -> str:
    return " ".join(findall(r"[^\W_]+", text.casefold().replace("ё", "е")))


ECOM_HINTS = [(term, f" {_normalized_words(term)} ") for term in ECOM_TOPIC_KEYWORDS]


def topic_hints(title: str, text: str) -> str:
    normalized_title = f" {_normalized_words(title)} "
    normalized_text = f" {_normalized_words(text)} "
    title_matches = [term for term, pattern in ECOM_HINTS if pattern in normalized_title]
    text_matches = [term for term, pattern in ECOM_HINTS if pattern in normalized_text and term not in title_matches]
    return ", ".join((title_matches + text_matches)[:12])


def _prompt_text(*parts: str) -> str:
    """Читает md-файл промпта; переносы строк и отступы считаются косметическими."""
    return " ".join(PROMPTS_DIR.joinpath(*parts).read_text(encoding="utf-8").split())


def system_prompt() -> str:
    role = _prompt_text("01-system-role", "news-analyst.md")
    extraction = _prompt_text("02-extraction-routing", "news-classification.md")
    return f"{role} {extraction}".replace("{NEWS_MAX_KEYWORDS}", str(NEWS_MAX_KEYWORDS))


def user_prompt(title: str, text: str, *, is_feed_excerpt: bool = False, feedback: str = "") -> str:
    article = text[:ARTICLE_INPUT_CHARS]
    hints = topic_hints(title, article)
    if is_feed_excerpt:
        message = (
            f"Заголовок: {title}\n\nАнонс из RSS: {article}\n\n"
            "Для этой записи доступен только анонс. Ограничь выжимку фактами из заголовка и анонса."
        )
    else:
        message = f"Заголовок: {title}\n\nТекст: {article}"
    if hints:
        message = f"Найденные признаки тематики: {hints}\n\n{message}"
    if feedback:
        message += f"\nПерепиши выжимку с учётом ошибок: {feedback}."
    return message
