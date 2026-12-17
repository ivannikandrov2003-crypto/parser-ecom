"""Protected FastAPI Admin dashboard for the news feed."""

from dataclasses import dataclass
from hashlib import scrypt
from pathlib import Path
from re import fullmatch
from secrets import compare_digest, token_bytes
from typing import Annotated, Literal

from anyio import CapacityLimiter, to_thread
from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi_admin.app import FastAPIAdmin
from fastapi_admin.constants import BASE_DIR
from fastapi_admin.depends import get_resources
from fastapi_admin.resources import Link
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, StringConstraints

from config import ADMIN_PASSWORD, ADMIN_USERNAME, HTML_SOURCES, SOURCES, TELEGRAM_INPUT_CHANNELS

from app.core.database import connect_async
from app.core.models import MOSCOW, NEWS_TEXT_MAX_LENGTH, NEWS_TITLE_MAX_LENGTH
from .routes import NEWS_NOT_FOUND, FeedBeforeTime, FeedBeforeUrl, queue_collection, render_feed

security = HTTPBasic(realm="parser-ecom")
PASSWORD_WORKERS = CapacityLimiter(2)
EDITOR_LOGIN = r"[a-z0-9_.-]{3,40}"


@dataclass(frozen=True)
class PanelUser:
    username: str
    role: Literal["admin", "editor"]
    display_name: str = ""


class PostEdit(BaseModel):
    title: Annotated[str, StringConstraints(
        strip_whitespace=True, min_length=1, max_length=NEWS_TITLE_MAX_LENGTH, pattern=r"^[^\x00]+$",
    )]
    text: Annotated[str, StringConstraints(
        strip_whitespace=True, min_length=1, max_length=NEWS_TEXT_MAX_LENGTH, pattern=r"^[^\x00]+$",
    )]
    version: Annotated[int, Field(ge=0, lt=2**63)]


def derive_password_hash(password: str, salt: bytes) -> bytes:
    return scrypt(password.encode(), salt=salt, n=2**15, r=8, p=3, maxmem=64 * 1024**2, dklen=32)


async def current_user(credentials: Annotated[HTTPBasicCredentials, Depends(security)]) -> PanelUser:
    if compare_digest(credentials.username.encode(), ADMIN_USERNAME.encode()):
        if ADMIN_PASSWORD and compare_digest(credentials.password.encode(), ADMIN_PASSWORD.encode()):
            return PanelUser(ADMIN_USERNAME, "admin")
    else:
        username = credentials.username.lower()
        if (fullmatch(EDITOR_LOGIN, username) and username != ADMIN_USERNAME.lower()
                and len(credentials.password) <= 128):
            async with await connect_async() as db:
                cursor = await db.execute(
                    "SELECT display_name, password_salt, password_hash FROM editor_accounts WHERE username = %s",
                    (username,),
                )
                account = await cursor.fetchone()
            if account:
                digest = await to_thread.run_sync(
                    derive_password_hash, credentials.password, account["password_salt"], limiter=PASSWORD_WORKERS,
                )
                if compare_digest(digest, account["password_hash"]):
                    return PanelUser(username, "editor", account["display_name"])
    raise HTTPException(
        status_code=401,
        detail="Неверный логин или пароль",
        headers={"WWW-Authenticate": 'Basic realm="parser-ecom"', "Cache-Control": "no-store"},
    )


async def require_admin(user: Annotated[PanelUser, Depends(current_user)]) -> PanelUser:
    if user.role != "admin":
        raise HTTPException(403, "Доступно администратору")
    return user


def require_same_origin(request: Request) -> None:
    if request.headers.get("origin") != f"{request.url.scheme}://{request.url.netloc}":
        raise HTTPException(403, "Выполните действие из панели")


admin_app = FastAPIAdmin(
    title="Админ-панель",
    dependencies=[Depends(current_user)],
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
admin_app.resources = []
templates = Jinja2Templates(directory=[Path(__file__).with_name("templates"), Path(BASE_DIR) / "templates"])


class Dashboard(Link):
    label = "Обзор"
    url = "/admin/"


class NewsFeed(Link):
    label = "Редактировать новости"
    url = "/admin/feed/"


class Editors(Link):
    label = "Редакторы"
    url = "/admin/editors"


admin_app.register_resources(Dashboard, Editors, NewsFeed)


def panel_context(request: Request, user: PanelUser, resource: type[Link]) -> dict:
    resources = get_resources(request)
    if user.role != "admin":
        resources = [item for item in resources if item["url"] != Editors.url]
    return {
        "user": user,
        "resources": resources,
        "resource_label": resource.label,
        "moscow": MOSCOW,
    }


async def configure_admin():
    # HTTP Basic handles authentication without server-side sessions.
    await admin_app.configure(redis=None, language_switch=False)


@admin_app.get("/", name="dashboard")
async def dashboard(request: Request, user: Annotated[PanelUser, Depends(current_user)], collection: str = ""):
    async with await connect_async() as db:
        cursor = await db.execute(
            """SELECT state, finished_at, result,
                      (SELECT count(id) FROM raw_news WHERE NOT checked) AS pending,
                      (SELECT count(id) FROM news) AS published,
                      (SELECT count(id) FROM news_comments) AS comments
               FROM collection_job WHERE id = 1"""
        )
        stats = await cursor.fetchone()
        cursor = await db.execute(
            """SELECT COALESCE(n.editor_title, r.header) AS header, r.source, r.source_name, r.published_at
               FROM news n JOIN raw_news r ON r.id = n.raw_news_id
               WHERE r.checked ORDER BY r.published_at DESC, n.id DESC LIMIT 10"""
        )
        recent_news = await cursor.fetchall()
        cursor = await db.execute(
            """SELECT c.body, c.created_at, COALESCE(n.editor_title, r.header) AS header, r.source
               FROM news_comments c JOIN news n ON n.id = c.news_id
               JOIN raw_news r ON r.id = n.raw_news_id ORDER BY c.id DESC LIMIT 10"""
        )
        recent_comments = await cursor.fetchall()

    return templates.TemplateResponse(
        request=request,
        name="admin/dashboard.html",
        context={
            **panel_context(request, user, Dashboard),
            "source_count": len(SOURCES.keys() | HTML_SOURCES.keys() | TELEGRAM_INPUT_CHANNELS.keys()),
            "stats": stats,
            "recent_news": recent_news,
            "recent_comments": recent_comments,
            "collection_notice": {"queued": "Сбор поставлен в очередь.", "running": "Сбор уже идёт."}.get(collection),
            "state_labels": {
                "idle": "Ожидание", "queued": "В очереди", "running": "Идёт сбор",
                "done": "Завершён", "failed": "Ошибка сбора",
            },
        },
        headers={"Cache-Control": "no-store"},
    )


@admin_app.get("/feed/", name="editorial_feed", response_class=HTMLResponse)
async def editorial_feed(
    request: Request, before_time: FeedBeforeTime = None, before_url: FeedBeforeUrl = None,
):
    return await render_feed(request, before_time, before_url, editable=True)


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
async def start_collection(
    request: Request, _user: Annotated[PanelUser, Depends(require_admin)],
):
    require_same_origin(request)
    job = await queue_collection()
    path = request.url_for("admin:dashboard").path
    return RedirectResponse(f"{path}?collection={job['state']}", status_code=303)


async def render_editors(request, user, *, created=False, error=None, status=200):
    async with await connect_async() as db:
        cursor = await db.execute(
            "SELECT username, display_name, created_at FROM editor_accounts ORDER BY created_at DESC, username",
        )
        editors = await cursor.fetchall()
    return templates.TemplateResponse(
        request=request,
        name="admin/editors.html",
        context={
            **panel_context(request, user, Editors),
            "editors": editors,
            "created": created,
            "error": error,
        },
        status_code=status,
        headers={"Cache-Control": "no-store"},
    )


@admin_app.get("/editors", name="editors")
async def list_editors(request: Request, user: Annotated[PanelUser, Depends(require_admin)], created: bool = False):
    return await render_editors(request, user, created=created)


@admin_app.post("/editors", name="add_editor")
async def add_editor(
    request: Request, user: Annotated[PanelUser, Depends(require_admin)],
    username: Annotated[str, Form()],
    password: Annotated[str, Form()],
    display_name: Annotated[str, Form()] = "",
):
    require_same_origin(request)
    username = username.strip().lower()
    display_name = display_name.strip()
    if not fullmatch(EDITOR_LOGIN, username) or len(display_name) > 80 or "\x00" in display_name:
        return await render_editors(request, user, error="Проверьте логин и имя редактора.", status=422)
    if not fullmatch(r"[!-~]{12,128}", password):
        return await render_editors(
            request, user, error="Используйте от 12 до 128 латинских букв, цифр и знаков без пробелов.", status=422,
        )
    if username == ADMIN_USERNAME.lower():
        return await render_editors(request, user, error="Этот логин уже занят.", status=409)

    salt = token_bytes(16)
    digest = await to_thread.run_sync(derive_password_hash, password, salt, limiter=PASSWORD_WORKERS)
    async with await connect_async() as db:
        cursor = await db.execute(
            """INSERT INTO editor_accounts (username, display_name, password_salt, password_hash)
               VALUES (%s, %s, %s, %s) ON CONFLICT (username) DO NOTHING RETURNING username""",
            (username, display_name, salt, digest),
        )
        created = await cursor.fetchone()
    if created is None:
        return await render_editors(request, user, error="Этот логин уже занят.", status=409)
    path = request.url_for("admin:editors").path
    return RedirectResponse(f"{path}?created=1", status_code=303)
