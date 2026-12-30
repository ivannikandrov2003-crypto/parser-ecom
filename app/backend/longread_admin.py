from typing import Literal
from fastapi import APIRouter, HTTPException, Request, Response
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field, ValidationError, AnyHttpUrl

from config import LONGREAD_ENABLED, LONGREAD_AUTO_FROM
from ..database import connect_async
from ..ai.longread_schema import Article, sections, obscene
from .routes import templates
from .longread_routes import NO_CACHE, render_article

router = APIRouter(prefix="/news/{news_id}/longread")


class Change(BaseModel):
    action: Literal["generate", "save", "publish", "unpublish", "cancel"]
    revision: int = Field(ge=0)
    news_version: int = Field(ge=0)
    reviewed: bool = False
    from_version: int | None = Field(default=None, gt=0, lt=2**63)
    ecom_title: str = Field(default="", max_length=600)
    body: str = Field(default="", max_length=7000)


async def load(db, news_id, lock=False):
    if not 0 < news_id < 2**63:
        raise HTTPException(404)
    news = await (
        await db.execute(
            """SELECT n.id,n.text,n.edit_version,r.source,r.source_name,r.published_at,r.header
        FROM news n JOIN raw_news r ON r.id=n.raw_news_id WHERE n.id=%s AND r.checked"""
            + (" FOR UPDATE OF n" if lock else ""),
            (news_id,),
        )
    ).fetchone()
    if not news:
        raise HTTPException(404)
    job = await (
        await db.execute("SELECT * FROM longreads WHERE news_id=%s" + (" FOR UPDATE" if lock else ""), (news_id,))
    ).fetchone()
    rows = await db.execute("SELECT * FROM longread_versions WHERE news_id=%s AND status<>'archived'", (news_id,))
    versions = {row["status"]: row for row in await rows.fetchall()}
    return news, job or dict(revision=0, state="new"), versions


@router.get("", name="manage_longread")
async def manage(request: Request, news_id: int, version: int | None = None):
    async with await connect_async() as db:
        news, job, versions = await load(db, news_id)
        selected = None
        if version is not None:
            selected = await (
                await db.execute("SELECT * FROM longread_versions WHERE news_id=%s AND id=%s", (news_id, version))
            ).fetchone()
            if not selected:
                raise HTTPException(404)
    return templates.TemplateResponse(
        request=request,
        name="admin/longread.html",
        headers=NO_CACHE,
        context=dict(
            news=news,
            job=job,
            selected=selected,
            article=selected or versions.get("draft") or versions.get("published"),
            versions=versions,
            enabled=LONGREAD_ENABLED,
            editable=True,
        ),
    )


@router.get("/preview")
async def preview(request: Request, news_id: int):
    return await render_article(request, news_id, preview=True)


@router.post("")
async def change(news_id: int, edit: Change):
    async with await connect_async() as db, db.transaction():
        news, job, versions = await load(db, news_id, True)
        if job["revision"] != edit.revision or news["edit_version"] != edit.news_version:
            raise HTTPException(409, "Материал изменился, обновите страницу")
        if edit.action == "cancel":
            await db.execute(
                """UPDATE longreads SET revision=revision+1,state='failed',claim_token=NULL,
                last_error='Генерация отменена редактором' WHERE news_id=%s AND state IN ('queued','running')""",
                (news_id,),
            )
            return Response(status_code=204)
        if job["state"] in {"queued", "running"} and edit.action != "unpublish":
            raise HTTPException(409, "Дождитесь окончания генерации")
        if edit.action == "generate":
            if not LONGREAD_ENABLED:
                raise HTTPException(409, "Генерация отключена")
            await db.execute(
                """INSERT INTO longreads(news_id,revision) VALUES (%s,1)
                ON CONFLICT(news_id) DO UPDATE SET state='queued',retry_at=now(),attempts=0,last_error=NULL,
                tokens_used=0,claim_token=NULL,started_at=NULL,revision=longreads.revision+1""",
                (news_id,),
            )
            return Response(status_code=202)
        if edit.action == "unpublish":
            await db.execute(
                """UPDATE longread_versions SET status=%s, published_at=NULL,updated_at=now()
                WHERE news_id=%s AND status='published'""",
                ("archived" if "draft" in versions else "draft", news_id),
            )
            await db.execute("UPDATE longreads SET revision=revision+1 WHERE news_id=%s", (news_id,))
            return Response(status_code=204)
        base = versions.get("draft") or versions.get("published")
        if edit.from_version is not None:
            if edit.action != "save":
                raise HTTPException(409, "Сначала сохраните новую редакцию")
            base = await (
                await db.execute(
                    "SELECT * FROM longread_versions WHERE news_id=%s AND id=%s", (news_id, edit.from_version)
                )
            ).fetchone()
            if not base:
                raise HTTPException(404)
            if (
                base["review"]
                and not base["review"]["checks"][-1]["approved"]
                and edit.body.strip() == base["body"]
                and edit.ecom_title.strip() == base["ecom_title"]
            ):
                raise HTTPException(422, "Сначала исправьте замечания к этой версии")
        sources = (
            base["sources"]
            if base
            else [
                dict(
                    id="S1",
                    name=news["source_name"],
                    url=news["source"],
                    date=news["published_at"].isoformat(),
                    title=news["header"],
                )
            ]
        )
        try:
            article = Article(
                ecom_title=edit.ecom_title, body=edit.body, subheadings=[h for h, _ in sections(edit.body)]
            )
            article.references(sources)
            for source in sources:
                AnyHttpUrl(source["url"])
                if obscene(source["name"]):
                    raise ValueError("Проверьте название источника")
        except ValidationError as exc:
            reason = exc.errors()[0]["msg"]
            raise HTTPException(
                422,
                reason.removeprefix("Value error, ")
                if reason.startswith("Value error")
                else "Нужны заголовок 10–600 знаков, текст 1200–7000 знаков и 2–6 разделов с названиями по 5–120 знаков",
            ) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        if edit.action == "publish":
            if not edit.reviewed:
                raise HTTPException(422, "Сверьте факты и подтвердите проверку источников")
            if (
                "draft" not in versions
                or base["news_edit_version"] != news["edit_version"]
                or (base["body"], base["ecom_title"]) != (article.body, article.ecom_title)
            ):
                raise HTTPException(409, "Сначала сохраните и проверьте актуальный черновик")
            await db.execute(
                "UPDATE longread_versions SET status='archived' WHERE news_id=%s AND status='published'", (news_id,)
            )
            await db.execute(
                """UPDATE longread_versions SET status='published',published_at=now(),updated_at=now()
                            WHERE news_id=%s AND status='draft'""",
                (news_id,),
            )
            await db.execute("UPDATE longreads SET revision=revision+1 WHERE news_id=%s", (news_id,))
        else:
            await db.execute(
                """INSERT INTO longreads(news_id,state,revision) VALUES (%s,'done',1)
                ON CONFLICT(news_id) DO UPDATE SET state='done',last_error=NULL,revision=longreads.revision+1""",
                (news_id,),
            )
            await db.execute(
                "UPDATE longread_versions SET status='archived' WHERE news_id=%s AND status='draft'", (news_id,)
            )
            await db.execute(
                """INSERT INTO longread_versions(news_id,news_edit_version,ecom_title,body,sources,model_used,prompt_version,generated_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,coalesce(%s,now()))""",
                (
                    news_id,
                    news["edit_version"],
                    article.ecom_title,
                    article.body,
                    Jsonb(sources),
                    "editor",
                    base["prompt_version"] if base else "manual",
                    base["generated_at"] if base else None,
                ),
            )
    return Response(status_code=204)


async def comparison(request: Request, news_id: int | None = None):
    async with await connect_async() as db:
        rows = await (
            await db.execute(
                """
            SELECT l.news_id,n.text,r.source,l.state,l.last_error,l.baseline_id,
                   (SELECT max(v.id) FROM longread_versions v WHERE v.news_id=l.news_id
                    AND v.prompt_version='ecom-2' AND v.review IS NOT NULL) candidate
            FROM longreads l JOIN news n ON n.id=l.news_id JOIN raw_news r ON r.id=n.raw_news_id
            WHERE r.checked AND r.published_at >= (%s::date::timestamp AT TIME ZONE 'Europe/Moscow')
            ORDER BY r.published_at DESC,l.news_id DESC
        """,
                (LONGREAD_AUTO_FROM,),
            )
        ).fetchall()
        current = (
            next((r for r in rows if r["news_id"] == news_id), None)
            if news_id is not None
            else next((r for r in rows if r["candidate"]), rows[0] if rows else None)
        )
        if news_id is not None and not current:
            raise HTTPException(404)
        versions = []
        if current:
            for field in ("baseline_id", "candidate"):
                versions.append(
                    await (
                        await db.execute(
                            "SELECT * FROM longread_versions WHERE news_id=%s AND id=%s",
                            (current["news_id"], current[field]),
                        )
                    ).fetchone()
                )
    return templates.TemplateResponse(
        request=request,
        name="admin/comparison.html",
        headers=NO_CACHE,
        context=dict(rows=rows, current=current, versions=versions),
    )
