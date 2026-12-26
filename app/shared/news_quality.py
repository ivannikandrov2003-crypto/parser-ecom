"""Проверки текста до добавления в ленту и перед отправкой в Telegram."""

import re


def normalized_words(text):
    return re.findall(r"[^\W_]+", text.casefold().replace("ё", "е"))


def usable_summary(text, keywords=()):
    words = normalized_words(text or "")
    # Одно название иногда приходит даже с корректным набором ключей и точкой.
    return (
        len(words) >= 3
        and sum(any(c.isalpha() for c in word) for word in words) >= 2
        and all(words != normalized_words(term) for term in keywords)
    )
