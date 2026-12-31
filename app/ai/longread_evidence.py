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


# Group membership ("среди крупнейших") is deliberately absent.
FIRST_PLACE = re.compile(
    r"\b(?:крупнейш(?:ий|ая|ее|им|ей|его|ему|ую)|лидер(?:ом|а|у)?|лидирующ\w* позиц\w*|"
    r"перв(?:ое место|ом месте|ую строчку)|возглавил[аи]?|больше всех|больше всего|наибольш\w+ показатель\w*)\b",
    re.I,
)
RANKING = re.compile(r"\b(?:крупнейш\w+|топ[- ]?\d+|лидер\w*|мест[оеа])\b", re.I)


def ranking_quotes(lines):
    return [s for s in lines if FIRST_PLACE.search(s) or RANKING.search(s)]


def ranking_errors(text, quotes):
    """Require an explicit first-place statement about the same named subject."""
    leaders = [
        clause
        for quote in quotes
        for clause in re.split(r";\s*|,\s+(?:а|но|тогда как|в то время как)\s+", quote)
        if FIRST_PLACE.search(clause)
        and not re.search(r"\bне (?:стал[аи]? |является |занял[аи]? )?(?:лидер|крупнейш|перв)", clause, re.I)
    ]
    for line in re.split(r"\n+|(?<=[.!?])\s+", text):
        if not FIRST_PLACE.search(line) or any(line.rstrip(".") == s.rstrip(".") for s in leaders):
            continue
        # A shared product, sum or supplier is insufficient. Ambiguous phrases
        # without an identifiable subject go back to the editor.
        subject = re.match(r'^[«"]?([А-ЯЁA-Z][\w-]+)\b', line)
        if subject and subject[1] not in {"Новый", "Новая", "Первое", "На", "В", "По", "За", "Среди", "Больше"}:
            name = re.escape(subject[1])
            pattern = rf'^(?:[-–—]\s*)?[«"]?{name}\b|\b(?:приобрел[аи]?|купил[аи]?|стал[аи]?|занял[аи]?)\s+{name}\b'
            if any(re.search(pattern, s.replace("ё", "е")) for s in leaders):
                continue
        yield line[:160]
