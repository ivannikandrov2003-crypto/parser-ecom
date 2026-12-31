"""Bind numeric claims to source sentences, preserving units and currency."""

import re
from .longread_generator import numbers

AMOUNT = re.compile(
    r"(?P<prefix>[$€₽])?\s*(?P<amount>\d+(?:[ \u00a0\u202f]\d{3})*(?:[.,]\d+)?"
    r"(?:\s*(?:тыс\b\.?|тысяч\w*|млн\b|миллион\w*|млрд\b|миллиард\w*))?)"
    r"\s*(?P<unit>[$€₽]|(?:руб\w*|доллар\w*|евро|ton|usd|eur|rub|кг|килограмм\w*|литр\w*|л|заказ\w*|сделок|сделки)\b)",
    re.I,
)
PREFIX = re.compile(
    r"([$€₽])\s*(\d+(?:[ \u00a0\u202f]\d{3})*(?:[.,]\d+)?(?:\s*(?:тыс\b|млн\b|млрд\b|миллион\w*|миллиард\w*))?)", re.I
)
UNITS = {"rub": "₽", "руб": "₽", "usd": "$", "дол": "$", "eur": "€", "евр": "€", "кил": "кг", "лит": "л"}


def quantities(text):
    pairs = set()
    for match in AMOUNT.finditer(text):
        unit = match["unit"].casefold()[:3]
        pairs.add((next(iter(numbers(match["amount"]))), UNITS.get(unit, unit)))
    for symbol, amount in PREFIX.findall(text):
        pairs.add((next(iter(numbers(amount))), symbol))
    return pairs


def supporting_context(text, context, primary):
    # Recover the exact source sentence for the checker, never allow a bare
    # number just because it occurs somewhere else in the article.
    missing = numbers(text) - numbers(context)
    units = quantities(text) - quantities(context)
    if not missing and not units:
        return context
    extra = []
    for line in re.split(r"\n+|(?<=[.!?])\s+(?=[А-ЯA-Z«])", primary):
        if line and (numbers(line) & missing or quantities(line) & units):
            extra.append(line)
    return "\n".join([context, *dict.fromkeys(extra)])


def unit_errors(text, context):
    supported = quantities(context)
    for value, unit in quantities(text) - supported:
        if any(n == value for n, _ in supported):
            yield f"{value} {unit}"


# Compare explicit metrics, leaving ambiguous wording to the editorial review.
METRICS = {
    "сумма сделок": r"сумм\w* сделок|оборот\w* торгов|денежн\w+ выражени\w*",
    "число сделок": r"(?:числ\w*|количеств\w*) (?:сделок|операци\w*)",
    "продажи": r"продаж\w*",
    "интерес": r"популярн\w*|интерес\w*",
    "цена": r"цен[ауыое]|цене|стоимост\w*|подорожа\w*",
    "доля просмотров": r"дол\w* (?:рекламн\w+ )?просмотр\w*",
    "покупатели": r"покупател\w*|клиент\w*",
}


def percentage_metrics(text):
    result = {}
    for sentence in re.split(r"\n+|(?<=[.!?])\s+", text.casefold()):
        for match in re.finditer(r"\d+(?:[.,]\d+)?\s*%", sentence):
            before = sentence[: match.start()]
            after = sentence[match.end() :].lstrip()
            if re.match(r"(?:покупател|клиент)", after):
                metric = "покупатели"
            else:
                found = [
                    (m.start(), label)
                    for label, pattern in METRICS.items()
                    if label != "покупатели"
                    for m in re.finditer(r"\b(?:" + pattern + r")", before)
                ]
                if not found:
                    continue
                metric = max(found)[1]
            value = match.group().replace(",", ".").replace(" ", "")
            result.setdefault(value, set()).add(metric)
    return result


def metric_errors(text, context):
    known = percentage_metrics(context)
    for value, metrics in percentage_metrics(text).items():
        if value in known:
            for metric in metrics - known[value]:
                yield f"{value} — {metric}, в источнике: {', '.join(sorted(known[value]))}"
