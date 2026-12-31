"""Public articles. Only the authenticated preview may select a draft."""

import math
from xml.sax.saxutils import escape

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import AnyHttpUrl

from config import LONGREAD_AUTO_FROM, SITE_URL, TELEGRAM_CHANNEL_URL
from ..database import connect_async
from ..ai.longread_schema import CITATION, sections
from .models import MOSCOW
from .routes import local_review, templates

router = APIRouter()
NO_CACHE = {"Cache-Control": "private, no-store", "X-Robots-Tag": "noindex, nofollow"}


def absolute(request, path):
    return (SITE_URL or str(request.base_url).rstrip("/")) + path


async def render_article(request, news_id, *, preview=False):
    if not 0 < news_id < 2**63:
        raise HTTPException(404)
    review = not preview and local_review(request)
    async with await connect_async() as db:
        cursor = await db.execute(
            """
            SELECT v.*,n.likes,n.dislikes FROM longread_versions v JOIN news n ON n.id=v.news_id
            JOIN raw_news r ON r.id=n.raw_news_id
            WHERE v.news_id=%s AND r.checked AND v.status=%s
        """,
            (news_id, "draft" if preview else "published"),
        )
        row = await cursor.fetchone()
        if not row and review:
            row = await (
                await db.execute(
                    """
                SELECT v.*,n.likes,n.dislikes FROM longread_versions v JOIN news n ON n.id=v.news_id
                JOIN raw_news r ON r.id=n.raw_news_id
                WHERE v.news_id=%s AND r.checked AND v.status='draft'
                AND r.published_at >= (%s::date::timestamp AT TIME ZONE 'Europe/Moscow')
            """,
                    (news_id, LONGREAD_AUTO_FROM),
                )
            ).fetchone()
            preview = True
    if not row:
        raise HTTPException(404, "Разбор не найден")
    path = request.url_for("longread", news_id=news_id).path
    url = absolute(request, path)
    blocks = [(h, [CITATION.split(p) for p in ps]) for h, ps in sections(row["body"])]
    used = set(CITATION.findall(row["body"]))
    sources = [
        {"number": str(i), "name": s["name"], "date": s["date"][:10], "url": str(AnyHttpUrl(s["url"]))}
        for i, s in enumerate(row["sources"], 1)
        if str(i) in used
    ]
    date = row["published_at"] or row["generated_at"]
    metadata = {
        "@context": "https://schema.org",
        "@type": "NewsArticle",
        "headline": row["ecom_title"],
        "datePublished": date.isoformat(),
        "dateModified": row["updated_at"].isoformat(),
        "mainEntityOfPage": url,
        "author": {"@type": "Organization", "name": "Маржа медиа"},
    }
    return templates.TemplateResponse(
        request=request,
        name="longread.html",
        context=dict(
            article=row,
            card=dict(id=news_id, likes=row["likes"], dislikes=row["dislikes"]),
            feed_url="/",
            channel_url=TELEGRAM_CHANNEL_URL,
            search="",
            preview=preview,
            local_draft=preview and review,
            blocks=blocks,
            sources=sources,
            canonical=url,
            minutes=math.ceil(len(row["body"].split()) / 200),
            date=date.astimezone(MOSCOW).strftime("%d.%m.%Y"),
            metadata=metadata,
            description=CITATION.sub("", sections(row["body"])[0][1][0])[:180],
        ),
        headers=NO_CACHE if preview else {"Cache-Control": "no-cache"},
    )


@router.get("/news/{news_id}/longread", name="longread", response_class=Response)
async def longread(request: Request, news_id: int):
    return await render_article(request, news_id)


@router.get("/sitemap.xml", include_in_schema=False)
async def sitemap(request: Request):
    async with await connect_async() as db:
        rows = await db.execute("""SELECT v.news_id,v.updated_at FROM longread_versions v JOIN news n ON n.id=v.news_id
            JOIN raw_news r ON r.id=n.raw_news_id WHERE v.status='published' AND r.checked ORDER BY v.updated_at DESC LIMIT 49999""")
        paths = [f"<url><loc>{escape(absolute(request, '/'))}</loc></url>"]
        for row in await rows.fetchall():
            url = absolute(request, f"/news/{row['news_id']}/longread")
            paths.append(f"<url><loc>{escape(url)}</loc><lastmod>{row['updated_at'].isoformat()}</lastmod></url>")
    return Response(
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + "".join(paths) + "</urlset>",
        media_type="application/xml",
    )
