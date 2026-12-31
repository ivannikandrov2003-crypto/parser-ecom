"""Панель администратора новостной ленты."""

from pathlib import Path
from secrets import compare_digest
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, StringConstraints

from config import ADMIN_PASSWORD, ADMIN_USERNAME, HTML_SOURCES, SOURCES, TELEGRAM_INPUT_CHANNELS

from ..database import connect_async
from .longread_admin import router as longread_admin
from .models import MOSCOW, NEWS_TEXT_MAX_LENGTH, NEWS_TITLE_MAX_LENGTH
from .routes import (
    ADMIN_READING_STATUS,
    NEWS_NOT_FOUND,
    QUEUE_STATS,
    FeedBeforeTime,
    FeedBeforeUrl,
    queue_collection,
    render_feed,
)

security = HTTPBasic(realm="parser-ecom")


class PostEdit(BaseModel):
    title: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True,
            min_length=1,
            max_length=NEWS_TITLE_MAX_LENGTH,
            pattern=r"^[^\x00]+$",
        ),
    ]
    text: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True,
            min_length=1,
            max_length=NEWS_TEXT_MAX_LENGTH,
            pattern=r"^[^\x00]+$",
        ),
    ]
    version: Annotated[int, Field(ge=0, lt=2**63)]


async def require_admin(credentials: Annotated[HTTPBasicCredentials, Depends(security)]) -> None:
    valid_user = compare_digest(credentials.username.encode(), ADMIN_USERNAME.encode())
    valid_password = compare_digest(credentials.password.encode(), ADMIN_PASSWORD.encode())
    if not (ADMIN_PASSWORD and valid_user and valid_password):
        raise HTTPException(401, "Неверный логин или пароль", headers={"WWW-Authenticate": 'Basic realm="parser-ecom"'})


def require_same_origin(request: Request) -> None:
    if request.headers.get("origin") != f"{request.url.scheme}://{request.url.netloc}":
        raise HTTPException(403, "Выполните действие из панели")


admin_app = FastAPI(
    title="Админ-панель",
    dependencies=[Depends(require_admin)],
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


def check_editor_origin(request: Request):
    if request.method == "POST":
        require_same_origin(request)


admin_app.include_router(longread_admin, dependencies=[Depends(check_editor_origin)])
templates = Jinja2Templates(directory=Path(__file__).resolve().parents[1] / "frontend" / "templates")


@admin_app.get("/", name="dashboard", response_class=HTMLResponse)
async def dashboard(request: Request):
    async with await connect_async() as db:
        cursor = await db.execute(
            f"""SELECT job.state, job.finished_at, job.result, queue.*, feed.*
                FROM collection_job job CROSS JOIN ({QUEUE_STATS}) queue
                CROSS JOIN (
                    SELECT count(*) AS published, coalesce(sum(n.likes), 0) AS likes,
                           coalesce(sum(n.dislikes), 0) AS dislikes,
                           count(DISTINCT r.source_name) AS published_sources
                    FROM news n JOIN raw_news r ON r.id = n.raw_news_id WHERE r.checked
                ) feed WHERE job.id = 1"""
        )
        stats = await cursor.fetchone()
        cursor = await db.execute(
            f"""SELECT n.id, COALESCE(n.editor_title, r.header) AS header, r.source, r.source_name, r.published_at,
                      n.likes, n.dislikes, {ADMIN_READING_STATUS} AS reading_status
               FROM news n JOIN raw_news r ON r.id = n.raw_news_id
               WHERE r.checked ORDER BY r.published_at DESC, r.source ASC LIMIT 10"""
        )
        recent_news = await cursor.fetchall()

    return templates.TemplateResponse(
        request=request,
        name="admin/dashboard.html",
        context={
            "section": "dashboard",
            "moscow": MOSCOW,
            "source_count": len(SOURCES.keys() | HTML_SOURCES.keys() | TELEGRAM_INPUT_CHANNELS.keys()),
            "stats": stats,
            "recent_news": recent_news,
            "state_labels": {
                "idle": "Ожидание",
                "queued": "В очереди",
                "running": "Идёт сбор",
                "done": "Завершён",
                "failed": "Ошибка сбора",
            },
        },
        headers={"Cache-Control": "no-store"},
    )


@admin_app.get("/feed/", name="editorial_feed", response_class=HTMLResponse)
async def editorial_feed(
    request: Request,
    before_time: FeedBeforeTime = None,
    before_url: FeedBeforeUrl = None,
    news_id: Annotated[int | None, Query(gt=0, lt=2**63)] = None,
):
    return await render_feed(request, before_time, before_url, editable=True, news_id=news_id)


@admin_app.patch("/news/{news_id}", name="edit_post", status_code=204)
async def edit_post(request: Request, news_id: int, edit: PostEdit) -> Response:
    require_same_origin(request)
    if not 0 < news_id < 2**63:
        raise HTTPException(404, NEWS_NOT_FOUND)
    async with await connect_async() as db:
        cursor = await db.execute(
            """UPDATE news n
               SET editor_title = NULLIF(%s, r.header), text = %s, edit_version = n.edit_version + 1
               FROM raw_news r
               WHERE n.raw_news_id = r.id AND r.checked AND n.id = %s AND n.edit_version = %s
               RETURNING n.id""",
            (edit.title, edit.text, news_id, edit.version),
        )
        if await cursor.fetchone():
            return Response(status_code=204)
        cursor = await db.execute(
            """SELECT n.id FROM news n JOIN raw_news r ON r.id = n.raw_news_id
               WHERE n.id = %s AND r.checked""",
            (news_id,),
        )
        if not await cursor.fetchone():
            raise HTTPException(404, NEWS_NOT_FOUND)
    raise HTTPException(409, "Эту новость уже изменили. Обновите страницу перед следующей правкой.")


@admin_app.post("/collect", name="collect")
async def start_collection(request: Request):
    require_same_origin(request)
    await queue_collection()
    return RedirectResponse(request.url_for("admin:dashboard").path, status_code=303)


METRICS = {
    "reactions": "Реакции",
    "likes": "Лайки",
    "dislikes": "Дизлайки",
    "copies": "Копирования",
    "source_clicks": "Переходы",
}


@admin_app.get("/popularity/", name="popularity", response_class=HTMLResponse)
async def popularity(
    request: Request,
    metric: Literal["reactions", "likes", "dislikes", "copies", "source_clicks"] = "reactions",
):
    # Рейтинги и итоговые показатели берём из одного снимка публичной ленты.
    async with await connect_async() as db:
        cursor = await db.execute(
            f"""WITH feed AS (
                    SELECT n.id, coalesce(n.editor_title, r.header) AS title, r.source_name,
                           n.likes, n.dislikes, n.copies, n.source_clicks
                    FROM news n JOIN raw_news r ON r.id = n.raw_news_id WHERE r.checked
                ), totals AS (
                    SELECT CASE WHEN grouping(source_name) = 1 THEN 'total'
                                WHEN grouping(id) = 1 THEN 'source' ELSE 'news' END AS kind,
                           id, title, source_name, count(*) AS articles,
                           coalesce(sum(likes + dislikes), 0) AS reactions,
                           coalesce(sum(likes), 0) AS likes, coalesce(sum(dislikes), 0) AS dislikes,
                           coalesce(sum(copies), 0) AS copies,
                           coalesce(sum(source_clicks), 0) AS source_clicks
                    FROM feed GROUP BY GROUPING SETS ((), (source_name), (id, title, source_name))
                ), ranked AS (
                    SELECT *, row_number() OVER (
                        PARTITION BY kind ORDER BY {metric} DESC, id DESC, source_name
                    ) AS position FROM totals
                )
                SELECT * FROM ranked WHERE kind = 'total' OR (position <= 10 AND {metric} > 0)
                ORDER BY kind, position"""
        )
        rows = await cursor.fetchall()
    return templates.TemplateResponse(
        request=request,
        name="admin/popularity.html",
        context={
            "section": "popularity",
            "metric": metric,
            "metrics": METRICS,
            "total": next(row for row in rows if row["kind"] == "total"),
            "articles": [row for row in rows if row["kind"] == "news"],
            "sources": [row for row in rows if row["kind"] == "source"],
        },
        headers={"Cache-Control": "no-store"},
    )
