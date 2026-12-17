"""Публичная веб-лента и API, работающие с PostgreSQL."""

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates
from psycopg import Error
from psycopg.errors import ForeignKeyViolation
from pydantic import AnyHttpUrl, AwareDatetime, BaseModel, Field, StringConstraints

from config import ADMIN_PASSWORD, TELEGRAM_CHANNEL_NAME, TELEGRAM_CHANNEL_URL, TELEGRAM_CONFIGURED

from app.core.database import connect_async
from app.core.footnotes import Footnote, attach_footnotes
from app.core.models import NEWS_TEXT_MAX_LENGTH, NEWS_TITLE_MAX_LENGTH, NewsCard

logger = logging.getLogger(__name__)
router = APIRouter()
templates = Jinja2Templates(directory=Path(__file__).with_name("templates"))
PAGE_SIZE = 12
COMMENTS_PAGE_SIZE = 30
COMMENT_MAX_LENGTH = 2000
NEWS_NOT_FOUND = "Новость не найдена"
FeedBeforeTime = Annotated[int | None, Query(ge=-(2**63), le=2**63 - 1)]
FeedBeforeUrl = Annotated[str | None, Query(min_length=1, max_length=8191)]
NEWS_SELECT = """
    SELECT n.id, COALESCE(n.editor_title, r.header) AS header, r.source, r.source_name,
           r.published_at, n.text, n.edit_version, r.is_feed_excerpt, r.source_footnotes
    FROM news n JOIN raw_news r ON r.id = n.raw_news_id
    WHERE r.checked
"""


class NewsItem(BaseModel):
    id: int
    header: str
    text: str
    source: AnyHttpUrl
    published_at: AwareDatetime
    is_feed_excerpt: bool = False
    footnotes: list[Footnote] = Field(default_factory=list)


class CommentInput(BaseModel):
    body: Annotated[str, StringConstraints(
        strip_whitespace=True, min_length=1, max_length=COMMENT_MAX_LENGTH, pattern=r"^[^\x00]+$",
    )]


class NewsComment(BaseModel):
    id: int
    body: str
    created_at: AwareDatetime


class NewsCommentPage(BaseModel):
    comments: list[NewsComment]
    next_before: str | None = None


def render_news(row: dict) -> dict:
    text, notes = attach_footnotes(row["text"], row["source_footnotes"])
    return row | {"text": text, "footnotes": notes}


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
) -> HTMLResponse:
    return await render_feed(request, before_time, before_url)


async def render_feed(
    request: Request, before_time: int | None, before_url: str | None, *, editable: bool = False,
) -> HTMLResponse:
    if (before_time is None) != (before_url is None):
        raise HTTPException(422, "Для перехода нужны дата и URL последней статьи")
    position = None
    if before_time is not None:
        try:
            position = datetime.fromtimestamp(before_time / 1000, timezone.utc)
        except (OverflowError, OSError, ValueError):
            raise HTTPException(422, "Дата вне допустимого диапазона") from None

    error_message = None
    status_code = 200
    try:
        async with await connect_async() as db:
            if position is None:
                cursor = await db.execute(
                    NEWS_SELECT + " ORDER BY r.published_at DESC, r.source ASC LIMIT %s",
                    (PAGE_SIZE + 1,),
                )
            else:
                cursor = await db.execute(
                    NEWS_SELECT + """
                    AND (r.published_at < %s OR (r.published_at = %s AND r.source > %s))
                    ORDER BY r.published_at DESC, r.source ASC LIMIT %s
                    """,
                    (position, position, before_url, PAGE_SIZE + 1),
                )
            rows = await cursor.fetchall()
    except Error:
        logger.exception("Не удалось загрузить ленту из PostgreSQL")
        rows = []
        error_message = "Не удалось загрузить ленту. Попробуйте открыть её снова."
        status_code = 503

    cards = []
    for row in rows[:PAGE_SIZE]:
        rendered = render_news(row)
        cards.append(NewsCard(
            id=row["id"], url=row["source"], title=row["header"], source=row["source_name"],
            published_at=row["published_at"], summary=rendered["text"], is_feed_excerpt=row["is_feed_excerpt"],
            footnotes=rendered["footnotes"], edit_text=row["text"] if editable else None,
            edit_version=str(row["edit_version"]) if editable else None,
        ))
    feed_url = request.url_for("admin:editorial_feed" if editable else "news_feed").path
    next_url = None
    if len(rows) > PAGE_SIZE:
        last = rows[PAGE_SIZE - 1]
        query = urlencode({
            "before_time": round(last["published_at"].timestamp() * 1000),
            "before_url": last["source"],
        })
        next_url = f"{feed_url}?{query}"

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "cards": cards,
            "first_page_url": feed_url if position is not None else None,
            "next_page_url": next_url,
            "feed_url": feed_url,
            "error_message": error_message,
            "channel_name": TELEGRAM_CHANNEL_NAME,
            "channel_url": TELEGRAM_CHANNEL_URL,
            "comment_max_length": COMMENT_MAX_LENGTH,
            "editable": editable,
            "has_editorial_feed": bool(ADMIN_PASSWORD),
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


@router.get("/api/news/{news_id}/comments", response_model=NewsCommentPage)
async def list_news_comments(
    news_id: int, response: Response,
    before: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
):
    if not 0 < news_id < 2**63:
        raise HTTPException(404, NEWS_NOT_FOUND)
    async with await connect_async() as db:
        cursor = await db.execute(
            """SELECT c.id, c.body, c.created_at
               FROM news n
               JOIN raw_news r ON r.id = n.raw_news_id AND r.checked
               LEFT JOIN LATERAL (
                   SELECT id, body, created_at FROM news_comments
                   WHERE news_id = n.id AND (%(before)s::bigint IS NULL OR id < %(before)s)
                   ORDER BY id DESC LIMIT %(limit)s
               ) c ON true
               WHERE n.id = %(news_id)s
               ORDER BY c.id DESC""",
            {"news_id": news_id, "before": before, "limit": COMMENTS_PAGE_SIZE + 1},
        )
        rows = await cursor.fetchall()
    if not rows:
        raise HTTPException(404, NEWS_NOT_FOUND)
    comments = [row for row in rows[:COMMENTS_PAGE_SIZE] if row["id"] is not None]
    response.headers["Cache-Control"] = "no-store"
    return {
        "comments": comments,
        "next_before": str(comments[-1]["id"]) if len(rows) > COMMENTS_PAGE_SIZE else None,
    }


@router.post("/api/news/{news_id}/comments", response_model=NewsComment, status_code=201)
async def add_news_comment(news_id: int, comment: CommentInput, request: Request):
    if not 0 < news_id < 2**63:
        raise HTTPException(404, NEWS_NOT_FOUND)
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc != request.headers.get("host"):
        raise HTTPException(403, "Отправьте комментарий со страницы ленты")
    try:
        async with await connect_async() as db:
            cursor = await db.execute(
                """INSERT INTO news_comments (news_id, body)
                   SELECT n.id, %s FROM news n JOIN raw_news r ON r.id = n.raw_news_id
                   WHERE n.id = %s AND r.checked
                   RETURNING id, body, created_at""",
                (comment.body, news_id),
            )
            row = await cursor.fetchone()
    except ForeignKeyViolation:
        row = None
    if row is None:
        raise HTTPException(404, NEWS_NOT_FOUND)
    return row


@router.get("/api/refresh", name="refresh_status")
async def refresh_status(response: Response):
    response.headers["Cache-Control"] = "no-store"
    async with await connect_async() as db:
        cursor = await db.execute(
            """
            SELECT job.state, job.result, stats.*
            FROM collection_job job CROSS JOIN LATERAL (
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
            ) stats
            WHERE job.id = 1
            """
        )
        return (await cursor.fetchone()) | {"telegram": "configured" if TELEGRAM_CONFIGURED else "disabled"}


@router.post("/api/refresh", status_code=202)
async def refresh_news(request: Request):
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc != request.headers.get("host"):
        raise HTTPException(403, "Запустите обновление со страницы ленты")
    return await queue_collection()


async def queue_collection():
    async with await connect_async() as db:
        await db.execute(
            "UPDATE collection_job SET state = 'queued' WHERE id = 1 AND state NOT IN ('queued', 'running')"
        )
        cursor = await db.execute("SELECT state FROM collection_job WHERE id = 1")
        return await cursor.fetchone()
