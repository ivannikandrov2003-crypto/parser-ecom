"""Публичная веб-лента и API, работающие с PostgreSQL."""

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlencode, urlsplit
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates
from psycopg import Error
from pydantic import AnyHttpUrl, AwareDatetime, BaseModel, Field

from config import (
    LONGREAD_LOCAL_REVIEW,
    LONGREAD_AUTO_FROM,
    ADMIN_PASSWORD,
    NEWS_AUTHOR_STYLE,
    TELEGRAM_CHANNEL_NAME,
    TELEGRAM_CHANNEL_URL,
    TELEGRAM_CONFIGURED,
)

from ..database import connect_async
from ..shared.footnotes import Footnote, attach_footnotes
from .feed_search import fallback_filter, search_ids
from .models import MOSCOW, NEWS_TEXT_MAX_LENGTH, NEWS_TITLE_MAX_LENGTH, NewsCard

logger = logging.getLogger(__name__)
router = APIRouter()
templates = Jinja2Templates(directory=Path(__file__).resolve().parents[1] / "frontend" / "templates")
PAGE_SIZE = 12
NEWS_NOT_FOUND = "Новость не найдена"
FeedBeforeTime = Annotated[int | None, Query(ge=-(2**63), le=2**63 - 1)]
FeedBeforeUrl = Annotated[str | None, Query(min_length=1, max_length=8191)]


ADMIN_READING_STATUS = """(SELECT lr.status FROM longread_versions lr
    WHERE lr.news_id=n.id AND lr.status IN ('published','draft')
    ORDER BY (lr.status='published') DESC LIMIT 1)"""


def news_select(review=False, *, editable=False):
    version = "v.status='published'"
    if review:
        version = """(v.status='published' OR
                    (v.status='draft' AND r.published_at >= (%s::date::timestamp AT TIME ZONE 'Europe/Moscow')
                     AND NOT EXISTS(SELECT FROM longread_versions pub WHERE pub.news_id=n.id AND pub.status='published')))"""
    job = "LEFT JOIN longreads j ON j.news_id=n.id" if review else ""
    state = "j.state" if review else "NULL"
    return f"""
    SELECT {ADMIN_READING_STATUS if editable else "NULL"} AS reading_status, {state} AS review_state,n.id, COALESCE(n.editor_title, r.header) AS header, r.source, r.source_name,
           ceil(array_length(regexp_split_to_array(v.body, E'\\\\s+'),1) / 200.0)::int AS reading_minutes, v.status='draft' AS local_draft,
           r.published_at, n.text, n.full_text, n.full_style, n.edit_version, n.likes, n.dislikes, r.is_feed_excerpt, r.source_footnotes
    FROM news n JOIN raw_news r ON r.id = n.raw_news_id
    {job}
    LEFT JOIN longread_versions v ON v.news_id=n.id AND {version}
    WHERE r.checked
"""


NEWS_SELECT = news_select()


class ReactionCounts(BaseModel):
    likes: int
    dislikes: int


Reaction = Literal["like", "dislike"]


class ReactionInput(BaseModel):
    vote_key: UUID
    reaction: Reaction | None
    legacy_reaction: Reaction | None = None


class NewsItem(ReactionCounts):
    id: int
    header: str
    text: str
    source: AnyHttpUrl
    published_at: AwareDatetime
    is_feed_excerpt: bool = False
    full_text: str | None = None
    full_style: str | None = None
    full_footnotes: list[Footnote] = Field(default_factory=list)
    footnotes: list[Footnote] = Field(default_factory=list)


def render_news(row: dict) -> dict:
    text, notes = attach_footnotes(row["text"], row["source_footnotes"])
    if NEWS_AUTHOR_STYLE == "off":
        return row | {"text": text, "footnotes": notes, "full_text": None, "full_style": None, "full_footnotes": []}
    full, extra = attach_footnotes(row.get("full_text") or "", row["source_footnotes"])
    return row | {"text": text, "footnotes": notes, "full_text": full or None, "full_footnotes": extra}


@router.get("/healthz", include_in_schema=False)
async def healthcheck() -> Response:
    async with await connect_async() as db:
        await db.execute("SELECT 1 FROM collection_job WHERE id = 1")
    return Response(status_code=204)


@router.get("/", response_class=HTMLResponse)
async def news_feed(
    request: Request,
    before_time: FeedBeforeTime = None,
    before_url: FeedBeforeUrl = None,
    q: Annotated[str, Query(max_length=200)] = "",
) -> HTMLResponse:
    return await render_feed(request, before_time, before_url, search=q.strip())


def local_review(request):
    return (
        LONGREAD_LOCAL_REVIEW
        and request.client is not None
        and request.client.host in {"127.0.0.1", "::1"}
        and request.url.hostname in {"127.0.0.1", "localhost", "::1"}
        and "x-forwarded-for" not in request.headers
        and "forwarded" not in request.headers
    )


async def render_feed(
    request: Request,
    before_time: int | None,
    before_url: str | None,
    *,
    editable: bool = False,
    news_id: int | None = None,
    search: str = "",
) -> HTMLResponse:
    if (before_time is None) != (before_url is None):
        raise HTTPException(422, "Для перехода нужны дата и URL последней статьи")
    position = None
    if before_time is not None:
        try:
            position = datetime.fromtimestamp(before_time / 1000, timezone.utc)
        except OverflowError, OSError, ValueError:
            raise HTTPException(422, "Дата вне допустимого диапазона") from None

    error_message = None
    status_code = 200
    try:
        async with await connect_async() as db:
            review = not editable and local_review(request)
            sql = news_select(review, editable=editable)
            params = [LONGREAD_AUTO_FROM] if review else []
            if news_id is not None:
                sql += " AND n.id = %s"
                params.append(news_id)
            if search:
                elastic = getattr(request.app.state, "feed_search", None)
                ids = None
                if elastic is not None:
                    pending = await db.execute("SELECT 1 FROM feed_search_queue LIMIT 1")
                    if not await pending.fetchone():
                        ids = await search_ids(elastic, search, before_time, before_url, PAGE_SIZE + 1)
                if ids is None:
                    clause, values = fallback_filter(search)
                    sql += clause
                    params.extend(values)
                else:
                    sql += " AND n.id = ANY(%s)"
                    params.append(ids)
            if position is not None and news_id is None:
                sql += " AND (r.published_at < %s OR (r.published_at = %s AND r.source > %s))"
                params.extend([position, position, before_url])
            sql += " ORDER BY r.published_at DESC, r.source ASC LIMIT %s"
            params.append(PAGE_SIZE + 1)
            cursor = await db.execute(sql, params)
            rows = await cursor.fetchall()
    except Error:
        logger.exception("Не удалось загрузить ленту из PostgreSQL")
        rows = []
        error_message = "Не удалось загрузить ленту. Попробуйте открыть её снова."
        status_code = 503

    # Запрашиваем одну лишнюю строку, чтобы отличить продолжение дня от перехода к предыдущему.
    daily = not editable and news_id is None and not search
    page_size = min(PAGE_SIZE, len(rows))
    feed_day = next_day = None
    if daily and rows:
        feed_day = rows[0]["published_at"].astimezone(MOSCOW).date()
        for index, row in enumerate(rows[1:], start=1):
            day = row["published_at"].astimezone(MOSCOW).date()
            if day != feed_day:
                page_size = index
                next_day = day
                break

    cards = []
    for row in rows[:page_size]:
        rendered = render_news(row)
        cards.append(
            NewsCard(
                id=row["id"],
                likes=row["likes"],
                dislikes=row["dislikes"],
                url=row["source"],
                title=row["header"],
                source=row["source_name"],
                published_at=row["published_at"],
                summary=rendered["text"],
                review_state=row.get("review_state"),
                local_draft=row.get("local_draft") or False,
                reading_minutes=row.get("reading_minutes"),
                reading_status=row.get("reading_status"),
                is_feed_excerpt=row["is_feed_excerpt"],
                full_text=rendered["full_text"],
                full_footnotes=rendered["full_footnotes"],
                footnotes=rendered["footnotes"],
                edit_text=row["text"] if editable else None,
                edit_version=str(row["edit_version"]) if editable else None,
            )
        )
    feed_url = request.url_for("admin:editorial_feed" if editable else "news_feed").path
    filters = {"q": search} if search else {}
    results_url = f"{feed_url}?{urlencode(filters)}" if filters else feed_url
    next_url = None
    if len(rows) > page_size:
        last = rows[page_size - 1]
        query = urlencode(
            {
                **filters,
                "before_time": round(last["published_at"].timestamp() * 1000),
                "before_url": last["source"],
            }
        )
        next_url = f"{feed_url}?{query}"

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "cards": cards,
            "feed_day": feed_day,
            "next_day": next_day,
            "search": search,
            "first_page_url": results_url if position is not None else None,
            "next_page_url": next_url,
            "feed_url": feed_url,
            "error_message": error_message,
            "channel_name": TELEGRAM_CHANNEL_NAME,
            "channel_url": TELEGRAM_CHANNEL_URL,
            "editable": editable,
            "admin_enabled": bool(ADMIN_PASSWORD),
            "single_post": news_id is not None,
            "title_max_length": NEWS_TITLE_MAX_LENGTH,
            "text_max_length": NEWS_TEXT_MAX_LENGTH,
        },
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/api/news", response_model=list[NewsItem])
async def list_news(
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0, le=2**31 - 1)] = 0,
):
    async with await connect_async() as db:
        cursor = await db.execute(
            NEWS_SELECT + " ORDER BY r.published_at DESC, n.id DESC LIMIT %s OFFSET %s",
            (limit, offset),
        )
        return [render_news(row) for row in await cursor.fetchall()]


@router.get("/api/news/{news_id}", response_model=NewsItem)
async def get_news(news_id: int):
    if not 0 < news_id < 2**63:
        raise HTTPException(404, NEWS_NOT_FOUND)
    async with await connect_async() as db:
        cursor = await db.execute(NEWS_SELECT + " AND n.id = %s", (news_id,))
        row = await cursor.fetchone()
    if row is None:
        raise HTTPException(404, NEWS_NOT_FOUND)
    return render_news(row)


@router.post("/api/news/{news_id}/reactions", response_model=ReactionCounts)
async def react_to_news(news_id: int, vote: ReactionInput, request: Request):
    if not 0 < news_id < 2**63:
        raise HTTPException(404, NEWS_NOT_FOUND)
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc != request.headers.get("host"):
        raise HTTPException(403, "Оцените новость со страницы ленты")
    async with await connect_async() as db, db.transaction():
        # Сериализуем изменения голоса и общих счётчиков одной новости.
        cursor = await db.execute(
            """SELECT n.likes, n.dislikes FROM news n JOIN raw_news r ON r.id = n.raw_news_id
               WHERE n.id = %s AND r.checked FOR UPDATE OF n""",
            (news_id,),
        )
        counts = await cursor.fetchone()
        if counts is None:
            raise HTTPException(404, NEWS_NOT_FOUND)

        cursor = await db.execute(
            "SELECT reaction FROM news_reactions WHERE news_id = %s AND vote_key = %s",
            (news_id, vote.vote_key),
        )
        saved = await cursor.fetchone()
        previous = saved["reaction"] if saved else None
        if not saved and vote.legacy_reaction:
            # Старый браузер хранит только выбор. Списывать можно лишь голоса без ключа.
            cursor = await db.execute(
                "SELECT count(*) AS keyed FROM news_reactions WHERE news_id = %s AND reaction = %s",
                (news_id, vote.legacy_reaction),
            )
            if counts[vote.legacy_reaction + "s"] > (await cursor.fetchone())["keyed"]:
                previous = vote.legacy_reaction

        if vote.reaction is None:
            await db.execute(
                "DELETE FROM news_reactions WHERE news_id = %s AND vote_key = %s",
                (news_id, vote.vote_key),
            )
        else:
            await db.execute(
                """INSERT INTO news_reactions (news_id, vote_key, reaction) VALUES (%s, %s, %s)
                   ON CONFLICT (news_id, vote_key) DO UPDATE SET reaction = EXCLUDED.reaction""",
                (news_id, vote.vote_key, vote.reaction),
            )
        if previous == vote.reaction:
            return counts
        cursor = await db.execute(
            """UPDATE news SET likes = likes + %s, dislikes = dislikes + %s
               WHERE id = %s RETURNING likes, dislikes""",
            (
                (vote.reaction == "like") - (previous == "like"),
                (vote.reaction == "dislike") - (previous == "dislike"),
                news_id,
            ),
        )
        return await cursor.fetchone()


@router.post("/api/news/{news_id}/events", status_code=204)
async def record_event(request: Request, news_id: int, event: Literal["copy", "source"]):
    if request.headers.get("origin") != f"{request.url.scheme}://{request.url.netloc}":
        raise HTTPException(403, "Действие доступно со страницы ленты")
    if not 0 < news_id < 2**63:
        raise HTTPException(404, NEWS_NOT_FOUND)
    column = {"copy": "copies", "source": "source_clicks"}[event]
    async with await connect_async() as db:
        cursor = await db.execute(
            f"""UPDATE news n SET {column} = n.{column} + 1
                FROM raw_news r WHERE n.raw_news_id = r.id AND r.checked AND n.id = %s""",
            (news_id,),
        )
        if not cursor.rowcount:
            raise HTTPException(404, NEWS_NOT_FOUND)
    return Response(status_code=204)


QUEUE_STATS = """
SELECT
    count(*) FILTER (WHERE r.classification_failed_at IS NULL) AS pending,
    count(*) FILTER (WHERE r.classification_failed_at IS NOT NULL) AS needs_review,
    count(*) FILTER (
        WHERE r.classification_failed_at IS NULL
          AND greatest(r.next_attempt_at, o.next_attempt_at) > now()
    ) AS retrying
FROM raw_news r
LEFT JOIN news n ON n.raw_news_id = r.id
LEFT JOIN search_outbox o ON o.news_id = n.id AND o.operation = 'index'
WHERE NOT r.checked
"""


@router.get("/api/refresh", name="refresh_status")
async def refresh_status(response: Response):
    response.headers["Cache-Control"] = "no-store"
    async with await connect_async() as db:
        cursor = await db.execute(
            f"""SELECT job.state, job.result, stats.*
                FROM collection_job job CROSS JOIN ({QUEUE_STATS}) stats WHERE job.id = 1"""
        )
        return (await cursor.fetchone()) | {"telegram": "configured" if TELEGRAM_CONFIGURED else "disabled"}


async def queue_collection():
    async with await connect_async() as db:
        await db.execute(
            "UPDATE collection_job SET state = 'queued' WHERE id = 1 AND state NOT IN ('queued', 'running')"
        )
