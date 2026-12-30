"""Grounded editorial pipeline. All passes use the same Lite deployment."""

import asyncio
from .gigachat_client import GigaChatResponseError
import json
import re
from collections import Counter
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .longread_generator import numbers, roots
from .longread_schema import Article, PROMPTS, short_post
from .research import research, document

MODEL = "GigaChat-2"
VERSION = "ecom-2"
DIR = PROMPTS / "v2"
EXAMPLES = json.loads((DIR / "examples.json").read_text())
STOP = (DIR / "stop.txt").read_text().strip().splitlines()


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Evidence(Strict):
    sentence: int
    metric: str
    period: str
    comparison: str
    unit: str


class Facts(Strict):
    company: str
    event: str
    facts: list[Evidence] = Field(min_length=1, max_length=10)


class Topic(Strict):
    heading: str = Field(min_length=5, max_length=120)
    facts: list[int] = Field(min_length=1, max_length=6)
    previous: list[str] = Field(max_length=2)


class Issue(Strict):
    section: int
    fragment: str
    type: str
    problem: str
    action: str


class Review(Strict):
    approved: bool
    errors: list[Issue] = Field(max_length=10)
    style_score: int = Field(ge=1, le=10)


class Fix(Strict):
    heading: str
    paragraphs: list[str]


def profile(size):
    if size < 600:
        return 1200, 1800, 2
    if size < 1600:
        return 1800, 2800, 3
    if size < 3500:
        return 2800, 4500, 4
    return 4500, 7000, 5


def example(story):
    topic = roots(story["post"] + " " + story["header"] + " " + " ".join(story["keywords"] or []))
    return max(EXAMPLES, key=lambda x: (len(topic & roots(x["tags"] + " " + x["sample"])), x["news_id"] == 365))


def sentences(source):
    text = source["title"] + "\n" + source["excerpt"]
    units = re.split(r"\n+|(?<=[.!?])\s+(?=[А-ЯA-Z«])", text)
    return {i: s.strip()[:750] for i, s in enumerate(dict.fromkeys(units), 1) if len(s.strip()) >= 18}


def evidence(selection, units):
    result = {}
    for f in selection.facts:
        if f.sentence in units:
            result[f.sentence] = dict(f.model_dump(), quote=units[f.sentence])
    if not result:
        raise ValueError("Нет проверяемых ссылок на исходник")
    return result


def ask(client, stage, data, schema, usage, budget, limit=1200):
    system = (DIR / f"{stage}.md").read_text()
    if stage in ("write", "repair"):
        system += "\nСтоп-лист: " + ", ".join(STOP)
    message = json.dumps(data, ensure_ascii=False)
    if sum(usage.values()) + len(system + message) // 2 + limit > budget:
        raise ValueError("Недостаточно бюджета для этапа " + stage)
    raw = client.complete(
        system,
        message,
        limit,
        0.35 if stage == "write" else 0.0,
        model=MODEL,
        schema=schema.model_json_schema(),
        usage=usage,
    )
    return schema.model_validate_json(raw)


# High-risk claims that the model has previously accepted without evidence.
CLAIMS = [
    re.compile(r"\b(?:" + pattern + r")", re.I)
    for pattern in (
        r"ранее существовал\w*|прежде действовал\w*|раньше был\w*",
        r"един\w+ ставк\w*",
        r"инфляци\w*",
        r"санкци\w*",
        r"комисси\w*",
        r"распределени\w* (?:доход|выручк|платеж)\w*",
        r"за (?:весь |последний |прошедший |прошлый )?год\b|по итогам года",
        r"по (?:мнению|оценкам|словам) эксперт\w*",
    )
]


def local_issues(title, parts, contexts):
    issues = []
    seen = set()
    for i, (heading, paragraphs) in enumerate([(title, [])] + parts):
        context = contexts[i]
        text = " ".join([heading, *paragraphs])

        def flag(kind, fragment, why):
            issues.append(
                Issue(section=i, type=kind, fragment=fragment, problem=why, action="Удалить или сверить с источником")
            )

        unsupported = numbers(text) - numbers(context)
        for pattern in CLAIMS:
            match = pattern.search(text)
            if match and not pattern.search(context):
                flag("evidence", match.group(), "Проверьте период или утверждение по цитатам раздела")
        for para in paragraphs:
            if not para.rstrip('»”"’)').endswith((".", "?", "!", "…")):
                flag("incomplete", para[-75:], "Оборванная фраза")
        if unsupported:
            flag("number", ", ".join(sorted(unsupported)), "Числа отсутствуют в доказательствах")
        for phrase in STOP:
            if phrase.replace("ё", "е") in text.casefold().replace("ё", "е"):
                flag("style", phrase, "Шаблонная фраза")
        if i and (
            len(heading) > 120
            or heading.lower() in {"введение", "последствия", "заключение", "перспективы", "подробности"}
        ):
            flag("heading", heading, "Нужен содержательный подзаголовок")
        if i and not roots(text) & roots(context):
            flag("topic", heading, "Нет связи с фактом")
        for line in (heading, *paragraphs):
            if line.casefold() in seen:
                flag("repeat", line[:120], "Повтор текста")
            seen.add(line.casefold())
    return issues


async def compose(db, elastic, client, story, usage: Counter, budget, top_k):
    async def call(stage, data, schema, limit=1200):
        try:
            return await asyncio.to_thread(ask, client, stage, data, schema, usage, budget, limit)
        except GigaChatResponseError, ValidationError:
            return await asyncio.to_thread(
                ask,
                client,
                stage,
                dict(data, requirement="Заполни все поля JSON по схеме"),
                schema,
                usage,
                budget,
                limit,
            )

    primary = document(story, 1, 8500)
    units = sentences(primary)
    selected = await call("facts", dict(post=story["post"], sentences=units), Facts, 1450)
    facts = evidence(selected, units)
    sources = await research(db, elastic, story, top_k, subject=selected.company, event=selected.event)
    history = {s["id"]: dict(title=s["title"], date=s["date"], quote=s["excerpt"]) for s in sources[1:]}
    size = sum(len(f["quote"]) for f in facts.values()) + sum(min(len(s["quote"]), 500) for s in history.values())
    low, high, count = profile(size)

    class Plan(Strict):
        sections: list[Topic] = Field(min_length=count, max_length=count)

    plan = await call("plan", dict(count=count, post=story["post"], facts=facts, previous=history), Plan)
    contexts = [primary["title"] + " " + primary["excerpt"]]
    briefs = []
    for i, t in enumerate(plan.sections):
        chosen = [facts[k]["quote"] for k in dict.fromkeys(t.facts) if k in facts]
        if not chosen:
            chosen = [list(facts.values())[i % len(facts)]["quote"]]
        previous = {k: history[k] for k in t.previous if k in history}
        briefs.append(dict(heading=t.heading, primary=chosen, previous=previous))
        contexts.append(" ".join(chosen + [s["quote"] for s in previous.values()]))
    sample = example(story)
    minimum = low // (count * 2)
    maximum = (high // count - 90) // 2

    class Paragraphs(Strict):
        paragraphs: list[Annotated[str, Field(min_length=60, max_length=maximum + 80)]] = Field(
            min_length=2, max_length=2
        )

    class Copy(Strict):
        sections: list[Paragraphs] = Field(min_length=count, max_length=count)

    draft = await call(
        "write",
        dict(
            style_only=sample["sample"],
            plan=briefs,
            target_average_paragraph_length=[minimum, maximum],
            allowed_numbers=[sorted(numbers(context)) for context in contexts[1:]],
            topic=primary["title"],
        ),
        Copy,
        3700,
    )
    parts = [(t.heading, p.paragraphs) for t, p in zip(plan.sections, draft.sections, strict=True)]
    title = story["post"].strip() if short_post(story["post"]) else primary["title"]
    reports = []
    for turn in range(2):
        try:
            check = await call(
                "check",
                dict(
                    title=title,
                    source=primary["title"],
                    facts=[f["quote"] for f in facts.values()],
                    sections=[
                        dict(number=i, heading=h, paragraphs=ps, evidence=contexts[i])
                        for i, (h, ps) in enumerate(parts, 1)
                    ],
                ),
                Review,
                1900,
            )
        except GigaChatResponseError, ValidationError:
            reports.append(
                dict(
                    approved=False,
                    style_score=None,
                    errors=[
                        dict(
                            section=0,
                            fragment="",
                            type="check",
                            problem="Не получен отчёт фактчекера",
                            action="Проверить вручную",
                        )
                    ],
                )
            )
            break
        issues = local_issues(title, parts, contexts) + check.errors
        reports.append(
            dict(
                approved=check.approved and not issues,
                style_score=check.style_score,
                errors=[e.model_dump() for e in issues],
            )
        )
        if reports[-1]["approved"]:
            break
        if not issues or turn:
            break
        for index in sorted({e.section for e in issues}):
            if not 0 <= index <= count:
                raise ValueError("Некорректный номер раздела")
            fix = await call(
                "repair",
                dict(
                    number=index,
                    original=parts[index - 1] if index else title,
                    evidence=contexts[index],
                    errors=[e.model_dump() for e in issues if e.section == index],
                    allowed_numbers=sorted(numbers(contexts[index])),
                    target_chars=low // count + 120,
                ),
                Fix,
                1100,
            )
            if index:
                if not fix.paragraphs:
                    raise ValueError("Пустая правка")
                parts[index - 1] = (fix.heading, fix.paragraphs)
            else:
                title = fix.heading
    blocks = []
    for (heading, paragraphs), brief in zip(parts, briefs, strict=True):
        if any(re.search(r"[\[\]#\n]", s) for s in [heading, *paragraphs]):
            raise ValueError("Посторонняя разметка")
        refs = " ".join(f"[{k}]" for k in ["S1", *brief["previous"]])
        blocks.append("## " + heading + "\n\n" + "\n\n".join(paragraphs) + " " + refs)
    article = Article(ecom_title=title, body="\n\n".join(blocks), subheadings=[h for h, _ in parts])
    article.references(sources)
    if not low <= len(article.body) <= high:
        reports[-1]["approved"] = False
        reports[-1]["errors"].append(
            dict(
                section=0,
                type="length",
                fragment=str(len(article.body)),
                problem="Вне целевой длины",
                action="Отредактировать объём",
            )
        )
    return (
        article,
        sources,
        dict(facts=list(facts.values()), plan=briefs, checks=reports, example=sample["news_id"], target=[low, high]),
    )
