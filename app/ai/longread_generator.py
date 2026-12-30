import json
import os
import re
from decimal import Decimal
from collections import Counter
from typing import Annotated
from pydantic import BaseModel, ConfigDict, Field

from .gigachat_client import GigaChatResponseError
from .longread_schema import Article, CITATION, PROMPTS, short_post, sections
from .settings import GIGACHAT_CHAT_MODEL

MODEL = os.getenv("LONGREAD_MODEL") or GIGACHAT_CHAT_MODEL
VERSION = "ecom-1"
TOPICS = {
    "logistics": "достав|склад|логист",
    "finance": "финансов|продажи компании|отчет|отчёт|прибыл|выручк|оборот",
    "regulation": "закон|депутат|фас|регулир",
    "advertising": "реклам|продвижен",
}


class Section(BaseModel):
    model_config = ConfigDict(extra="forbid")
    heading: str
    paragraphs: list[Annotated[str, Field(min_length=285, max_length=470)]] = Field(min_length=3, max_length=3)
    source_ids: list[str] = Field(min_length=1, max_length=6)


class SectionDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ecom_title: str
    sections: list[Section] = Field(min_length=4, max_length=4)

    def as_article(self):
        parts = []
        headings = []
        for section in self.sections:
            heading = section.heading.lstrip("# ").strip()
            headings.append(heading)
            refs = " ".join(f"[{key}]" for key in dict.fromkeys(section.source_ids))
            parts.append("## " + heading + "\n\n" + "\n\n".join(section.paragraphs) + " " + refs)
        return dict(ecom_title=self.ecom_title, body="\n\n".join(parts), subheadings=headings)


def prompt(text, structured=False):
    topic = next((name for name, pattern in TOPICS.items() if re.search(pattern, text, re.I)), "marketplace")
    files = ["sections.md" if structured else "system.md", "style_guide.md", "research.md"]
    if topic != "marketplace" or re.search("маркетплейс|комисси", text, re.I):
        files.append(f"few_shots/{topic}.md")
    return (
        "\n".join((PROMPTS / name).read_text() for name in files)
        + "\nНе заимствуй темы и факты примеров. Используй только источники из JSON."
    )


def numbers(value):
    value = re.sub(r"(?<=\d)[ \u00a0\u202f](?=\d{3}\b)", "", value)
    value = re.sub(r"(\d+(?:[.,]\d+)?)(?=\s+до\s+\d+(?:[.,]\d+)?\s*%)", r"\1%", value)
    result = set()
    for match in re.finditer(
        r"(\d+(?:\.\d+)?)\s*(%|тыс\b|тысяч\w*|млн\b|миллион\w*|млрд\b|миллиард\w*)?", value.casefold().replace(",", ".")
    ):
        n, unit = match.groups()
        if unit == "%":
            result.add(n + "%")
        elif unit:
            scale = 3 if unit.startswith("тыс") else 6 if unit.startswith(("млн", "миллион")) else 9
            result.add(format((Decimal(n) * 10**scale).normalize(), "f"))
        else:
            result.add(n)
    return result


def roots(value):
    return {word[:5] for word in re.findall(r"[^\W\d_]{5,}", value.casefold().replace("ё", "е"))}


def verify_anchors(article, sources):
    """Reject off-topic drafts even when the LLM reviewer accepts them."""
    primary = sources[0]["title"] + " " + sources[0]["excerpt"]
    body = CITATION.sub("", article.body)
    if not roots(body) & roots(primary):
        raise ValueError("Разбор не связан с исходной новостью")
    metrics = {n for n in numbers(article.ecom_title) if len(n) >= 2}
    if metrics and not metrics & numbers(body):
        raise ValueError("Объясните в статье показатели из заголовка")
    for heading, paragraphs in sections(article.body):
        part = heading + " " + " ".join(paragraphs)
        refs = set(CITATION.findall(part))
        if not refs:
            raise ValueError("Каждый раздел должен содержать ссылку на источник")
        context = " ".join(sources[int(i) - 1][k] for i in refs for k in ("title", "date", "excerpt"))
        unsupported = numbers(CITATION.sub("", part)) - numbers(context)
        if unsupported:
            raise ValueError("Неподтверждённые числа в разделе: " + ", ".join(sorted(unsupported))[:90])
        if len(roots(part) & roots(context)) < 3:
            raise ValueError("Недостаточно подтверждений раздела в источнике")


def generate(client, post, sources, feedback="", usage=None, budget=30000):
    usage = usage if usage is not None else Counter()
    data = {"post": post, "sources": sources}
    structured = bool(feedback) or MODEL == "GigaChat-2"
    system = prompt(post, structured)
    if feedback:
        system = "\n".join((PROMPTS / name).read_text() for name in ("sections.md", "style_guide.md", "research.md"))
        system += "\nВ предыдущей попытке была ошибка. Употребляй только цифры из post. Не упоминай иные исследования, налоги, ставки или законы, которых нет в S1. Не добавляй выдуманные сведения."
    if structured:
        allowed = sorted(numbers(post) & numbers(sources[0]["title"] + " " + sources[0]["excerpt"]))
        system += (
            "\nЗапрещено вводить цифры для примеров, сравнения и нумерации. Не пересчитывай и не округляй показатели."
            " В каждом разделе используй S1 в source_ids. Никаких ссылок в самом тексте."
            " Допустимые числовые записи S1: " + ", ".join(allowed) + "."
        )
    message = json.dumps(data | {"correction": feedback}, ensure_ascii=False)
    if len(system + message) // 2 + 3300 > budget:
        raise ValueError("Недостаточно бюджета генерации")
    schema = (SectionDraft if structured else Article).model_json_schema()
    if feedback and structured:
        # Keep retries focused on the primary report when several outlets cover different events.
        data["sources"] = sources[:1]
        message = json.dumps(data | {"correction": feedback}, ensure_ascii=False)
        schema["$defs"]["Section"]["properties"]["source_ids"]["maxItems"] = 1
    if structured:
        schema["$defs"]["Section"]["properties"]["source_ids"]["items"]["enum"] = [s["id"] for s in data["sources"]]
    raw = client.complete(
        system,
        message,
        3300,
        0.45,
        model=MODEL,
        schema=schema,
        usage=usage,
    )
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        raise ValueError("Верните валидный JSON") from None
    if structured and isinstance(payload, dict) and "sections" in payload:
        payload = SectionDraft.model_validate(payload).as_article()
    if isinstance(payload, dict) and isinstance(payload.get("ecom_title"), str) and short_post(post):
        payload["ecom_title"] = post
    if isinstance(payload, dict) and isinstance(payload.get("body"), str):
        payload["body"] = re.sub(r"(?m)^#{1,4}[ \t]+", "## ", payload["body"])
        payload["body"] = re.sub(r"\[(?:s|С|Источник )?(\d+)\]", r"[S\1]", payload["body"])
        heads = payload.get("subheadings")
        if isinstance(heads, list) and all(isinstance(h, str) for h in heads):
            payload["subheadings"] = [h.lstrip("# ").strip() for h in heads]
    article = Article.model_validate(payload)
    article.references(sources)
    verify_anchors(article, sources)
    review = json.dumps(data | {"article": article.model_dump()}, ensure_ascii=False)
    if sum(usage.values()) + len(review) // 2 + 128 > budget:
        raise ValueError("Недостаточно бюджета проверки")
    verdict = client.complete((PROMPTS / "factcheck.md").read_text(), review, 128, 0.0, model=MODEL, usage=usage)
    if verdict.strip().upper() != "YES":
        raise GigaChatResponseError("Факты или ссылки не подтверждены")
    return article
