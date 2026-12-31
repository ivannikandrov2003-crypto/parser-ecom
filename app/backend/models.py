"""Данные карточек веб-ленты."""

from zoneinfo import ZoneInfo

from pydantic import AnyHttpUrl, AwareDatetime, BaseModel, Field

from ..shared.footnotes import Footnote

MOSCOW = ZoneInfo("Europe/Moscow")
NEWS_TITLE_MAX_LENGTH = 500
NEWS_TEXT_MAX_LENGTH = 4000


class NewsCard(BaseModel):
    """Поля статьи, которые выводятся в ленте."""

    id: int
    likes: int
    dislikes: int
    url: AnyHttpUrl
    title: str
    source: str
    published_at: AwareDatetime
    summary: str
    review_state: str | None = None
    local_draft: bool = False
    reading_minutes: int | None = None
    reading_status: str | None = None
    full_text: str | None = None
    full_footnotes: list[Footnote] = Field(default_factory=list)
    footnotes: list[Footnote] = Field(default_factory=list)
    is_feed_excerpt: bool = False
    edit_text: str | None = None
    edit_version: str | None = None

    @property
    def display_date(self) -> str:
        """Форматирует дату публикации по московскому времени."""
        return self.published_at.astimezone(MOSCOW).strftime("%d.%m.%Y, %H:%M МСК")
