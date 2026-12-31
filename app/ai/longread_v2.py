"""Grounded editorial pipeline. All passes use the same Lite deployment."""

import asyncio
from .gigachat_client import GigaChatResponseError, GigaChatError
import json
import re
from collections import Counter
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .longread_generator import numbers, roots
from .longread_evidence import supporting_context, unit_errors, metric_errors, ranking_quotes, ranking_errors
from .longread_schema import Article, PROMPTS, short_post
from .research import research, document

MODEL = "GigaChat-2"
VERSION = "ecom-2.2"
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


class Verdict(Strict):
    approved: bool
    section: int
    fragment: str
    problem: str
    style_score: int = Field(ge=1, le=10)

    def review(self):
        errors = []
        if self.problem or self.fragment:
            errors.append(
                Issue(
                    section=self.section,
                    fragment=self.fragment,
                    type="fact",
                    problem=self.problem or "Нет подтверждения",
                    action="Исправить по цитате",
                )
            )
        return Review(approved=self.approved and not errors, errors=errors, style_score=self.style_score)


class Candidate(Strict):
    article: Article
    parts: list[tuple[str, list[str]]]
    report: dict
    issues: list[Issue]
    evidence: list[str]


class Match(Strict):
    id: str
    quote: str = Field(min_length=30, max_length=500)


class Related(Strict):
    matches: list[Match] = Field(max_length=3)


class Fix(Strict):
    heading: str = Field(min_length=5, max_length=600)
    paragraphs: list[Annotated[str, Field(min_length=1)]] = Field(max_length=2)


def profile(size):
    if size < 400:
        return 300, 600, 2
    if size < 1000:
        return 450, 900, 3
    if size < 2000:
        return 700, 1500, 4
    return 1000, 2400, 5


def related_sources(candidates, selection):
    by_id = {s["id"]: s for s in candidates}
    result = []
    for match in selection.matches:
        source = by_id.pop(match.id, None)
        if source and match.quote in source["excerpt"]:
            result.append(dict(source, id=f"S{len(result) + 2}", excerpt=match.quote))
    return result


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
    if stage in ("write", "brief", "repair"):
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
        r"(?:первое|второе|третье) место делят|делят (?:первое|второе|третье) место",
        r"в одно (?:нажатие|касание)|в один клик",
        r"удвои\w*|вдвое|в два раза",
        r"банковск\w+ реквизит\w*|данн\w+ карт\w*",
        r"перейти по ссылк\w*|переход\w* по ссылк\w*",
        r"личн\w+ данн\w*|персональн\w+ данн\w*",
        r"причин\w* лидерства|благодаря (?:широк|удобств)\w*",
        r"sms|смс|официальн\w+ сайт\w*",
        r"срок\w* (?:оплат|платеж)\w*",
        r"высок\w+ конкуренци\w*|риск\w* ухода",
        r"почти половин\w*",
        r"инфляци\w*",
        r"санкци\w*",
        r"комисси(?:я|и|ю|ей|ях|ям|ями)\b(?! США)",
        r"распределени\w* (?:доход|выручк|платеж)\w*",
        r"за (?:весь |последний |прошедший |прошлый )?год\b|по итогам года",
        r"по (?:мнению|оценкам|словам) эксперт\w*",
    )
]


def local_issues(title, parts, contexts):
    issues = []
    seen = set()
    rankings = ranking_quotes(re.split(r"\n+|(?<=[.!?])\s+(?=[А-ЯA-Z«])", contexts[0]))
    previous = []
    for i, (heading, paragraphs) in enumerate([(title, [])] + parts):
        context = contexts[i]
        text = " ".join([heading, *paragraphs])

        def flag(kind, fragment, why):
            issues.append(
                Issue(section=i, type=kind, fragment=fragment, problem=why, action="Удалить или сверить с источником")
            )

        for wrong in ranking_errors("\n".join([heading, *paragraphs]), rankings):
            flag("ranking", wrong, "Первое место этого участника не подтверждено исходником")
        for para in paragraphs:
            raw = numbers(para)
            years = {n for n in raw if re.fullmatch(r"(?:19|20)\d{2}", n)}
            values = raw - years
            words = roots(para)
            for section, old_values, old_words, old_years in previous:
                if values != old_values or (years and old_years and years != old_years):
                    continue
                common = words & old_words
                if (len(values) >= 2 and len(common) >= 3) or (
                    len(common) >= 7 and len(common) >= 0.8 * len(words | old_words)
                ):
                    flag("repeat", para[:160], f"Сведения уже приведены в разделе {section}")
                    break
            previous.append((i, values, words, years))
        unsupported = numbers(text) - numbers(context)
        for wrong in metric_errors(text, context):
            flag("metric", wrong, "Изменён показатель, к которому относится процент")
        for wrong in unit_errors(text, context):
            flag("unit", wrong, "Единица измерения или валюта не совпадает с источником")
        for pattern in CLAIMS:
            match = pattern.search(text)
            if match and not pattern.search(context):
                flag("evidence", match.group(), "Проверьте период или утверждение по цитатам раздела")
        if (
            re.search(r"\b(?:потратил[аи]?|израсходовал[аи]?)\b", text, re.I)
            and re.search(r"\b(?:планиру\w*|готов\w* потратить|до \d+ млн.*закупк)", context, re.I)
            and not re.search(r"\b(?:потратил[аи]?|израсходовал[аи]?)\b", context, re.I)
        ):
            flag("evidence", heading, "Запланированные расходы выданы за совершённые")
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


def brief_issues(parts, contexts):
    """For sparse sources require a concrete anchor in each factual sentence."""
    issues = []
    for i, (_, paragraphs) in enumerate(parts, 1):
        for para in paragraphs:
            for sentence in re.split(r"(?<=[.!?])\s+", para):
                words = roots(sentence) - {"котор", "также", "однак", "поэто", "можно", "сегод", "этого", "только"}
                if len(words) < 4 or re.search(
                    r"\b(?:неизвестно|неясно|нельзя|не (?:ясно|указан\w*|сообща\w*|следует|означает|показыва\w*|отража\w*))\b",
                    sentence,
                    re.I,
                ):
                    continue
                if len(words & roots(contexts[i])) < 2 and not numbers(sentence) & numbers(contexts[i]):
                    issues.append(
                        Issue(
                            section=i,
                            type="evidence",
                            fragment=sentence[:160],
                            problem="В исходнике нет опоры для этой фразы",
                            action="Удалить подробности или заменить точным фактом из цитаты",
                        )
                    )
    return issues


async def compose(db, elastic, client, story, usage: Counter, budget, top_k):
    async def call(stage, data, schema, limit=1200):
        try:
            return await asyncio.to_thread(ask, client, stage, data, schema, usage, budget, limit)
        except GigaChatResponseError, ValidationError:
            if stage == "check":
                verdict = await asyncio.to_thread(ask, client, "verdict", data, Verdict, usage, budget, 800)
                return verdict.review()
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
    rankings = ranking_quotes(units.values())
    post = story["post"].strip()
    if not short_post(post) or any(ranking_errors(post, rankings)):
        post = primary["title"]
    selected = await call("facts", dict(post=post, sentences=units), Facts, 1450)
    facts = evidence(selected, units)
    candidates = await research(db, elastic, story, top_k, subject=selected.company, event=selected.event)
    sources = [primary]
    if candidates[1:]:
        try:
            related = await call(
                "relevance",
                dict(
                    subject=selected.company,
                    event=selected.event,
                    facts=[f["quote"] for f in facts.values()],
                    candidates=[{k: s[k] for k in ("id", "title", "date", "excerpt")} for s in candidates[1:]],
                ),
                Related,
                900,
            )
            sources.extend(related_sources(candidates[1:], related))
        except GigaChatResponseError, ValueError:
            pass  # An unconfirmed connection is never used.
    history = {s["id"]: dict(title=s["title"], date=s["date"], quote=s["excerpt"]) for s in sources[1:]}
    # Archived material must not force additional sections.
    maximum = min(max(2, len(facts)), profile(sum(len(f["quote"]) for f in facts.values()))[2])

    class Plan(Strict):
        sections: list[Topic] = Field(min_length=2, max_length=maximum)

    plan = await call("plan", dict(max_sections=maximum, post=post, facts=facts, previous=history), Plan)
    count = len(plan.sections)
    primary_text = primary["title"] + "\n" + primary["excerpt"]
    briefs = []
    for t in plan.sections:
        chosen = [facts[k]["quote"] for k in dict.fromkeys(t.facts) if k in facts]
        if not chosen:
            raise ValueError("Раздел плана не ссылается на выбранные факты")
        if len(primary["excerpt"]) < 400:
            chosen = [primary["excerpt"]]
        previous = {k: history[k] for k in t.previous if k in history}
        briefs.append(dict(heading=t.heading, primary=chosen, previous=previous))
    used = {key for b in briefs for key in b["previous"]}
    sources = [primary] + [s for s in sources[1:] if s["id"] in used]
    renumber = {s["id"]: f"S{i}" for i, s in enumerate(sources, 1)}
    sources = [dict(s, id=renumber[s["id"]]) for s in sources]
    contexts = [primary_text]
    quotes = set()
    for b in briefs:
        b["previous"] = {renumber[k]: v for k, v in b["previous"].items()}
        lines = b["primary"] + [s["quote"] for s in b["previous"].values()]
        quotes.update(lines)
        contexts.append("\n".join(lines))
    size = sum(map(len, quotes))
    brief = size < 400
    low, high, _ = profile(size)
    sample = example(story)

    class Paragraphs(Strict):
        paragraphs: list[Annotated[str, Field(min_length=35, max_length=900)]] = Field(min_length=1, max_length=2)

    class Copy(Strict):
        sections: list[Paragraphs] = Field(min_length=count, max_length=count)

    draft = await call(
        "brief" if brief else "write",
        dict(
            style_only="" if brief else sample["sample"],
            plan=briefs,
            target_chars=[low, high],
            allowed_numbers=[sorted(numbers(context)) for context in contexts[1:]],
            topic=primary["title"],
        ),
        Copy,
        3700,
    )
    parts = [(t.heading, p.paragraphs) for t, p in zip(plan.sections, draft.sections, strict=True)]
    title = post
    reports = []
    best = None
    for turn in range(3):
        evidence_text = [primary_text] + [
            supporting_context(" ".join([h, *ps]), contexts[i], primary_text) for i, (h, ps) in enumerate(parts, 1)
        ]
        local = local_issues(title, parts, evidence_text)
        if brief:
            local.extend(brief_issues(parts, evidence_text))
        warnings = [e.model_dump() for e in local if e.type in {"style", "heading"}]
        issues = [e for e in local if e.type not in {"style", "heading"}]
        try:
            check = await call(
                "check",
                dict(
                    title=title,
                    source=primary["title"],
                    date=primary["date"],
                    facts=[f["quote"] for f in facts.values()],
                    ranking_evidence=rankings,
                    title_evidence=supporting_context(title, "", primary_text),
                    sections=[
                        dict(number=i, heading=h, paragraphs=ps, evidence=evidence_text[i])
                        for i, (h, ps) in enumerate(parts, 1)
                    ],
                ),
                Review,
                1900,
            )
        except GigaChatResponseError, ValueError:
            if best:
                break
            check = Review(approved=False, style_score=1, errors=[])
        issues.extend(check.errors)
        if not check.approved and not check.errors:
            issues.append(
                Issue(
                    section=0,
                    fragment="",
                    type="check",
                    problem="Нет подтверждения фактчекера",
                    action="Проверить вручную",
                )
            )
        if check.style_score < 6 and (check.approved or check.errors):
            warnings.append(
                dict(section=0, type="style", fragment="", problem="Низкая оценка стиля", action="Перечитать текст")
            )
        try:
            article = render_copy(title, parts, briefs, sources)
        except ValueError:
            if not best and (not issues or turn == 2):
                raise
        else:
            if not low <= len(article.body) <= high:
                warnings.append(
                    dict(
                        section=0,
                        type="length",
                        fragment=str(len(article.body)),
                        problem="Вне целевой длины",
                        action="Проверить объём",
                    )
                )
            report = dict(
                approved=not issues,
                style_score=check.style_score if check.approved or check.errors else None,
                errors=[e.model_dump() for e in issues],
                warnings=warnings,
            )
            reports.append(report)
            if not best or (
                len(issues) < len(best.issues)
                and {e.section for e in issues} <= {e.section for e in best.issues}
                and not any(
                    e.type in {"ranking", "incomplete", "unit", "number", "metric", "repeat"} and e not in best.issues
                    for e in issues
                )
            ):
                best = Candidate(article=article, parts=parts, report=report, issues=issues, evidence=evidence_text)
            if not issues or any(e.type == "check" for e in issues):
                break
        if turn == 2:
            break
        if best:
            title, parts, issues, evidence_text = best.article.ecom_title, best.parts, best.issues, best.evidence
        original_title = title
        revised = list(parts)
        for index in sorted({e.section for e in issues}):
            if not 0 <= index <= count:
                continue
            try:
                fix = await call(
                    "repair",
                    dict(
                        number=index,
                        original=parts[index - 1] if index else title,
                        evidence=evidence_text[index],
                        ranking_evidence=rankings,
                        other_sections=[p for j, p in enumerate(parts, 1) if j != index]
                        if any(e.type == "repeat" and e.section == index for e in issues)
                        else [],
                        errors=[e.model_dump() for e in issues if e.section == index],
                        allowed_numbers=sorted(numbers(evidence_text[index])),
                        target_chars=high // count,
                    ),
                    Fix,
                    1100,
                )
            except GigaChatError, ValueError:
                continue
            if index:
                if fix.paragraphs and len(fix.heading) <= 120:
                    revised[index - 1] = (fix.heading, fix.paragraphs)
            elif not fix.paragraphs:
                title = fix.heading
        if revised == parts and title == original_title:
            # Never ask the checker to reconsider an unchanged rejected text.
            if best:
                break
            raise ValueError("Не удалось исправить разбор")
        parts = revised
    if not best:
        raise ValueError("Не удалось собрать корректный разбор")
    if reports[-1] != best.report:
        reports.append(dict(best.report, restored=True))
    return (
        best.article,
        sources,
        dict(
            facts=list(facts.values()),
            plan=briefs,
            checks=reports,
            example=sample["news_id"] if not brief else None,
            target=[low, high],
        ),
    )


def render_copy(title, parts, briefs, sources):
    blocks = []
    for (heading, paragraphs), brief in zip(parts, briefs, strict=True):
        if any(re.search(r"[\[\]#\n]", s) for s in [heading, *paragraphs]):
            raise ValueError("Посторонняя разметка")
        refs = " ".join(f"[{k}]" for k in ["S1", *brief["previous"]])
        blocks.append("## " + heading + "\n\n" + "\n\n".join(paragraphs) + " " + refs)
    article = Article(ecom_title=title, body="\n\n".join(blocks), subheadings=[h for h, _ in parts])
    article.references(sources)
    return article
