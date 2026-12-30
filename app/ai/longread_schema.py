"""One deliberately small Markdown dialect for generation, editing and rendering."""

import re
import unicodedata
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

PROMPTS = Path(__file__).with_name("prompts") / "longread"
CITATION = re.compile(r"\[S([1-9]\d?)\]")
FORBIDDEN = re.compile((PROMPTS / "forbidden_words.txt").read_text().strip(), re.X)
LOOKALIKES = str.maketrans("abcehkmnoptuxy03ё", "авсенкмпортихуозе")


def obscene(text):
    folded = unicodedata.normalize("NFKC", text).casefold().translate(LOOKALIKES)
    folded = "".join(c for c in folded if unicodedata.category(c) not in {"Cf", "Mn"})
    if re.search(r"(?<!\w)(?:х[у*][*й]|бл\*+|п[*и]зд|[е*]б[*а]н)", folded):
        return True
    folded = re.sub(r"(?<=\w)[.*_@!\-/]+(?=\w)", "", folded)
    folded = re.sub(r"(?<!\w)(?:[а-я]\s+){2,}[а-я]+", lambda m: "".join(m[0].split()), folded)
    return bool(FORBIDDEN.search(folded))


def sections(body):
    result = []
    for line in body.splitlines():
        line = line.strip()
        if line.startswith("## "):
            result.append((line[3:].strip(), []))
        elif line:
            if not result or line.startswith("#"):
                raise ValueError("Начните каждый раздел с ## и подзаголовка")
            result[-1][1].append(line)
    if any(not paragraphs for _, paragraphs in result):
        raise ValueError("Добавьте текст в каждый раздел")
    return result


def short_post(text):
    return len(text) <= 600 and len(re.split(r"(?<=[.!?…])\s+", text.strip())) <= 3


class Article(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    ecom_title: str = Field(min_length=10, max_length=600)
    body: str = Field(min_length=1200, max_length=7000)
    subheadings: list[Annotated[str, StringConstraints(min_length=5, max_length=120)]] = Field(
        min_length=2, max_length=6
    )

    @model_validator(mode="after")
    def check(self):
        combined = self.ecom_title + "\n" + self.body
        if obscene(combined):
            raise ValueError("Обнаружена запрещённая лексика")
        if not short_post(self.ecom_title):
            raise ValueError("В заголовке допустимо до трёх предложений")
        if re.search(r"https?://|www\.|[<>\[\]]|\x00", self.ecom_title + CITATION.sub("", self.body), re.I):
            raise ValueError("Допустимы только ссылки вида [S1], без HTML")
        if (
            any("[" in h for h in self.subheadings)
            or [h for h, _ in sections(self.body)] != self.subheadings
            or len(set(h.casefold() for h in self.subheadings)) != len(self.subheadings)
        ):
            raise ValueError("Проверьте уникальность и порядок подзаголовков")
        return self

    def references(self, sources):
        used = {int(i) for i in CITATION.findall(self.body)}
        if 1 not in used or max(used) > len(sources):
            raise ValueError("Нужна ссылка [S1]. Используйте только номера из списка источников")
        return used
