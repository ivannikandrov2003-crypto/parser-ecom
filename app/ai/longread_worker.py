"""One independent, leased PostgreSQL queue. No publisher imports or delivery writes."""

import asyncio
import logging
from collections import Counter
from contextlib import closing
from uuid import uuid4

from elasticsearch import AsyncElasticsearch
from psycopg import Error
from psycopg.types.json import Jsonb
from pydantic import AnyHttpUrl, ValidationError

from config import (
    ES_URL,
    LONGREAD_AUTO_GENERATE,
    LONGREAD_AUTO_FROM,
    LONGREAD_AUTO_PUBLISH,
    LONGREAD_DAILY_LIMIT,
    LONGREAD_ENABLED,
    LONGREAD_TOKEN_LIMIT,
    LONGREAD_TOP_K,
)
from app.database import connect_async, try_lock_async
from .gigachat_client import GigaChatClient, GigaChatError, GigaChatResponseError
from .longread_schema import Article, obscene, sections
from .longread_v2 import MODEL, VERSION, compose

LOGGER = logging.getLogger(__name__)


async def claim(db):
    async with db.transaction():
        await db.execute("SELECT pg_advisory_xact_lock(51006)")
        await db.execute("""UPDATE longreads SET state='failed',claim_token=NULL,last_error='Истёк срок обработки'
                            WHERE state='running' AND retry_at<=now() AND attempts>=3""")
        if LONGREAD_AUTO_GENERATE:
            await db.execute(
                """INSERT INTO longreads(news_id)
                SELECT n.id FROM news n JOIN raw_news r ON r.id=n.raw_news_id
                WHERE r.checked AND r.published_at >= (%s::date::timestamp AT TIME ZONE 'Europe/Moscow')
                AND NOT EXISTS (SELECT FROM longreads l WHERE l.news_id=n.id)
                ON CONFLICT DO NOTHING""",
                (LONGREAD_AUTO_FROM,),
            )
        result = await db.execute(
            """
            WITH candidate AS (
                SELECT l.news_id FROM longreads l JOIN news n ON n.id=l.news_id
                JOIN raw_news r ON r.id=n.raw_news_id
                WHERE r.checked AND l.state IN ('queued','running') AND l.attempts<3 AND l.retry_at<=now()
                AND (l.attempts>0 OR
                    coalesce((SELECT runs FROM longread_quota WHERE day=current_date),0) < %s)
                ORDER BY l.retry_at,l.news_id DESC LIMIT 1 FOR UPDATE OF l SKIP LOCKED
            )
            UPDATE longreads l SET state='running',started_at=now(),attempts=l.attempts+1,
                claim_token=%s,retry_at=now()+interval '10 minutes'
            FROM candidate c,news n JOIN raw_news r ON r.id=n.raw_news_id
            WHERE l.news_id=c.news_id AND n.id=c.news_id
            RETURNING l.*,n.edit_version,n.text AS post,r.header,r.text AS article,r.source,
                      r.source_name,r.published_at,r.keywords,r.is_feed_excerpt
        """,
            (LONGREAD_DAILY_LIMIT, uuid4()),
        )
        story = await result.fetchone()
        if story and story["attempts"] == 1:
            await db.execute("""INSERT INTO longread_quota(day,runs) VALUES(current_date,1)
                ON CONFLICT(day) DO UPDATE SET runs=longread_quota.runs+1""")
            await db.execute("DELETE FROM longread_quota WHERE day < current_date-30")
        return story


async def publish_ready(db, news_id=None):
    """Only the first automatic draft is eligible. Every editor action increments revision."""
    if not LONGREAD_AUTO_PUBLISH:
        return
    async with db.transaction():
        rows = await db.execute(
            """
            SELECT v.id,v.news_id,v.ecom_title,v.body,v.sources
            FROM longreads l JOIN longread_versions v ON v.news_id=l.news_id
            JOIN news n ON n.id=l.news_id JOIN raw_news r ON r.id=n.raw_news_id
            WHERE (%s::bigint IS NULL OR l.news_id=%s)
              AND l.state='done' AND l.revision=1 AND r.checked
              AND r.published_at >= (%s::date::timestamp AT TIME ZONE 'Europe/Moscow')
              AND v.status='draft' AND v.news_edit_version=n.edit_version
              AND v.model_used NOT IN ('editor','Редактор') AND v.prompt_version <> 'manual'
              AND v.review->'checks'->-1->'approved'='true'::jsonb
              AND NOT EXISTS (SELECT FROM longread_versions p WHERE p.news_id=l.news_id AND p.status='published')
            FOR UPDATE OF n,l,v
            """,
            (news_id, news_id, LONGREAD_AUTO_FROM),
        )
        for row in await rows.fetchall():
            try:
                article = Article(
                    ecom_title=row["ecom_title"],
                    body=row["body"],
                    subheadings=[h for h, _ in sections(row["body"])],
                )
                article.references(row["sources"])
                for source in row["sources"]:
                    AnyHttpUrl(source["url"])
                    if obscene(source["name"]):
                        raise ValueError("Проверьте название источника")
            except KeyError, TypeError, ValueError:
                LOGGER.warning("Проверьте черновик лонгрида %s перед публикацией", row["id"])
                continue
            await db.execute(
                "UPDATE longread_versions SET status='published',published_at=now(),updated_at=now() WHERE id=%s",
                (row["id"],),
            )
            await db.execute("UPDATE longreads SET revision=revision+1 WHERE news_id=%s", (row["news_id"],))


async def process(db, client, elastic=None):
    story = await claim(db)
    if not story:
        return False
    key = (story["news_id"], story["claim_token"])
    usage = Counter()
    retry = story["attempts"] < 3
    try:
        article, sources, report = await compose(
            db, elastic, client, story, usage, LONGREAD_TOKEN_LIMIT - story["tokens_used"], LONGREAD_TOP_K
        )
        async with db.transaction():
            lock = await db.execute(
                """SELECT 1 FROM longreads l JOIN news n ON n.id=l.news_id
                WHERE l.news_id=%s AND l.claim_token=%s AND n.edit_version=%s FOR UPDATE OF l""",
                (*key, story["edit_version"]),
            )
            if not await lock.fetchone():
                raise ValueError("Новость изменилась во время генерации")
            approved = report["checks"][-1]["approved"]
            # Never replace an editor's work with an automatic draft.
            editor = await db.execute(
                "SELECT 1 FROM longread_versions WHERE news_id=%s AND status='draft' AND (model_used IN ('editor','Редактор') OR prompt_version='manual')",
                key[:1],
            )
            activate = approved and not await editor.fetchone()
            if activate:
                await db.execute(
                    "UPDATE longread_versions SET status='archived' WHERE news_id=%s AND status='draft'", key[:1]
                )
            await db.execute(
                """INSERT INTO longread_versions(news_id,news_edit_version,ecom_title,body,sources,
                model_used,prompt_version,input_tokens,output_tokens,review,status) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    key[0],
                    story["edit_version"],
                    article.ecom_title,
                    article.body,
                    Jsonb(sources),
                    MODEL,
                    VERSION,
                    usage["prompt_tokens"],
                    usage["completion_tokens"],
                    Jsonb(report),
                    "draft" if activate else "archived",
                ),
            )
            await db.execute(
                """UPDATE longreads SET state=%s,revision=revision+1,claim_token=NULL,last_error=%s,
                tokens_used=tokens_used+%s WHERE news_id=%s AND claim_token=%s""",
                (
                    "done" if approved else "failed",
                    None if approved else "Текст требует правки. Откройте его для редактирования.",
                    sum(usage.values()),
                    *key,
                ),
            )
            if activate and story["revision"] == 0:
                await publish_ready(db, story["news_id"])
        return True
    except ValidationError as exc:
        error = "Проверьте JSON, длину, лексику и разделы. " + exc.errors()[0]["msg"][:160]
    except GigaChatResponseError:
        error = "Не удалось подтвердить текст. Проверьте факты, ссылки и полноту ответа"
    except GigaChatError as exc:
        error = "Ошибка GigaChat. Проверьте подключение и баланс"
        if exc.status_code in {400, 401, 402, 403, 404, 422}:
            retry = False
    except ValueError as exc:
        error = str(exc)[:180]
    if story["tokens_used"] + sum(usage.values()) >= LONGREAD_TOKEN_LIMIT:
        retry = False
    await db.execute(
        """UPDATE longreads SET state=%s,last_error=%s,claim_token=NULL,
        tokens_used=tokens_used+%s,retry_at=now()+interval '2 minutes'*attempts
        WHERE news_id=%s AND claim_token=%s""",
        ("queued" if retry else "failed", error, sum(usage.values()), *key),
    )
    return True


async def run():
    while True:
        try:
            if LONGREAD_ENABLED:
                async with await connect_async() as db, try_lock_async(db, 51005) as locked:
                    if locked:
                        await publish_ready(db)
                        async with AsyncElasticsearch(ES_URL, request_timeout=2, max_retries=0) as elastic:
                            with closing(GigaChatClient()) as client:
                                while True:
                                    if not await process(db, client, elastic):
                                        await asyncio.sleep(10)
        except (Error, GigaChatError) as exc:
            LOGGER.warning("Обработка разборов приостановлена: %s", type(exc).__name__)
        await asyncio.sleep(30)


if __name__ == "__main__":
    asyncio.run(run())
