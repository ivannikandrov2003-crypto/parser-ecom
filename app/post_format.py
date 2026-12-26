"""Проверки сгенерированного текста до добавления источника и подписи."""

import re

import regex

LIMITS = {"short": (1, 399, 1, 2, 1), "medium": (400, 1200, 2, 5, 2), "long": (1201, 2400, 4, 9, 2)}
# Составные эмодзи (семьи, флаги, оттенки кожи) считаем одной графемой.
EMOJI = regex.compile(r"(?=\p{Extended_Pictographic}|\p{Regional_Indicator}|[0-9#*]\uFE0F?\u20E3)\X")
BULLET = regex.compile(r"(?m)^\h*(?:[–—•▪●*-]|\d+[.)])\h+")
FORBIDDEN = re.compile(
    r"https?://|www\.|t\.me/|@\w|БАЗАР ТУТ|Из коммерса в е-коммерса|INSUFFICIENT|"
    r"```|\*\*|__|(?:^|\s)#(?:\w|#|\s)|</?[a-z]+(?:\s[^>]*)?>", re.I
)


def paragraphs(text):
    return [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]


def format_errors(text, kind, style=None):
    """Без авторского стиля действуют более строгие правила Telegram."""
    lo, hi, min_parts, max_parts, max_emoji = LIMITS[kind]
    text = text.strip()
    parts = paragraphs(text)
    errors = []
    if not lo <= len(text) <= hi:
        errors.append(f"нужно {lo}–{hi} знаков, получено {len(text)}")
    if not min_parts <= len(parts) <= max_parts:
        errors.append(f"нужно {min_parts}–{max_parts} абзацев через пустую строку")
    if kind == "short" and (BULLET.search(text) or any("\n" in p for p in parts)):
        errors.append("напиши связный текст без списков и одиночных переносов строк")
    if kind == "short" and len(parts) == 2 and len(parts[0]) <= 110 and not parts[0].endswith(
        (".", "!", "?", "…", "»", '"')
    ):
        errors.append("убери отдельный заголовок и начни с события")
    if FORBIDDEN.search(text):
        errors.append("убери ссылки, подписи, разметку и хештеги")
    emoji = list(EMOJI.finditer(text))
    if not style:
        max_emoji = 0
    if len(emoji) > max_emoji:
        errors.append(f"допустимо эмодзи: {max_emoji}, получено {len(emoji)}")
    elif emoji:
        # Допускаем эмодзи в начале или в последней фразе.
        last_phrase = max((m.end() for m in re.finditer(r"(?:[.!?…]|\n)\s+", text)), default=0)
        if any(m.start() != 0 and (not last_phrase or m.start() < last_phrase)
               and m.end() != len(text) for m in emoji):
            errors.append("оставь эмодзи только в начале или в финальной реплике")
    if style == "author_2" and kind != "short" and parts:
        first = parts[0]
        if len(first) > 110 or "\n" in first or first.endswith((".", ",", "…")):
            errors.append("нужен отдельный заголовок до 110 знаков без точки")
    return errors
