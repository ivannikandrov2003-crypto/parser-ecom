"""Асинхронная доставка изменений из PostgreSQL в Elasticsearch."""

import logging
import re

from elasticsearch import ApiError, BadRequestError, NotFoundError, TransportError

from config import NEWS_DUPLICATE_MIN_MATCHES, NEWS_DUPLICATE_SCORE, NEWS_RETENTION_DAYS, NEWS_SEARCH_INDEX

from ..database import SEARCH_LOCK, try_lock_async
from ..shared.news_quality import normalized_words

logger = logging.getLogger(__name__)


class SearchError(RuntimeError):
    """Поиск не смог надёжно определить наличие дубликата."""


async def ensure_index(db, elastic):
    if await elastic.indices.exists(index=NEWS_SEARCH_INDEX):
        return
    await db.execute(
        """
        INSERT INTO search_outbox (news_id, operation)
        SELECT n.id, 'reindex' FROM news n JOIN raw_news r ON r.id = n.raw_news_id
        WHERE r.checked ON CONFLICT (news_id) DO NOTHING
        """
    )
    try:
        await elastic.indices.create(
            index=NEWS_SEARCH_INDEX,
            settings={"number_of_shards": 1, "number_of_replicas": 0},
            mappings={
                "dynamic": "strict",
                "properties": {
                    "news_id": {"type": "long"},
                    "raw_news_id": {"type": "long"},
                    "keywords": {"type": "text", "analyzer": "russian", "similarity": "BM25"},
                    "created_at": {"type": "date"},
                },
            },
        )
    except BadRequestError as error:
        if error.error != "resource_already_exists_exception":
            raise


def facts(words):
    return {w for w in words if w in {"не", "без"} or any(c.isdigit() for c in w)}


# Сравниваем только первое предложение: дальше часто идут детали конкретного СМИ.
def summary_lead(text):
    return normalized_words(re.split(r"[.!?]\s+", text or "", maxsplit=1)[0])


def launch_signature(words):
    """Участник, действие и предмет запуска, без вводных слов и деталей."""
    if len(words) < 5 or words[1] not in {"запустил", "запустила", "запустили", "запустило"}:
        return None
    subject = {"сбербанк": "сбер"}.get(words[0], words[0])
    if subject in {"компания", "банк", "сеть", "маркетплейс", "сервис"}:
        return None
    terms = set()
    for i, word in enumerate(words[2:], start=2):
        if word in {"но", "которые", "который", "которая"} or word.startswith("позволяющ"):
            words = words[:i]
            break
        if word.startswith(("оплат", "оплач")):
            terms.add("оплата")
        elif word.startswith(("покупк", "покупо", "заказ")):
            terms.add("покупка")
        elif word.startswith("агент"):
            terms.add("ии-агент" if words[i - 1] == "ии" else "агент")
        elif len(word) >= 4 and word not in {
            "через", "помощью", "сервис", "товаров", "способных", "самостоятельно", "автоматически",
        }:
            terms.add(word)
    return subject, facts(words), terms


def same_summary(left, right):
    # Длинная общая выжимка с дополнительной атрибуцией в конце.
    size = min(len(left), len(right))
    if size >= 9 and left[:size] == right[:size] and size / max(len(left), len(right)) >= 0.7:
        return facts(left) == facts(right)
    a, b = launch_signature(left), launch_signature(right)
    if not a or not b or a[:2] != b[:2]:
        return False
    common = a[2] & b[2]
    return len(common) >= 3 and (a[2] <= b[2] or b[2] <= a[2])


def title_score(left, right):
    """Коэффициент Дайса по словам с проверкой совпадающих пар слов."""
    # Не объединяем похожие заголовки с разными цифрами или отрицанием.
    a, b = set(left), set(right)
    common = len(a & b)
    if common < 5 or facts(a) != facts(b):
        return 0.0
    score = 2 * common / (len(a) + len(b))
    phrases = set(zip(left, left[1:])) & set(zip(right, right[1:]))
    return score if score >= 0.70 and len(phrases) >= 2 else 0.0


async def find_duplicate(db, elastic, candidate):
    # Сравниваем близкие по времени публикации даже при нехватке ключевых фраз.
    cursor = await db.execute(
        """
        SELECT n.id, r.header, r.ai_summary
        FROM news n JOIN raw_news r ON r.id = n.raw_news_id
        WHERE r.checked AND r.id <> %s
          AND r.published_at BETWEEN %s - interval '48 hours' AND %s + interval '48 hours'
          AND n.created_at >= now() - make_interval(days => %s)
        ORDER BY n.id
        """,
        (candidate["raw_news_id"], candidate["published_at"], candidate["published_at"], NEWS_RETENTION_DAYS),
    )
    words = normalized_words(candidate["header"])
    summary = candidate["ai_summary"]
    lead = summary_lead(summary)
    best = None
    for row in await cursor.fetchall():
        if summary and summary == row["ai_summary"]:
            return row["id"], 1.0
        other = normalized_words(row["header"])
        if words == other and len(words) >= 3:
            return row["id"], 1.0
        if facts(words) == facts(other) and same_summary(lead, summary_lead(row["ai_summary"])):
            return row["id"], 1.0
        score = title_score(words, other)
        if score and (best is None or score > best[1]):
            # Для неточного совпадения требуем подтверждение в выжимках.
            shared = set(normalized_words(summary)) & set(normalized_words(row["ai_summary"] or ""))
            if sum(len(word) >= 4 for word in shared) >= 2:
                best = row["id"], score
    if best:
        return best

    keywords = candidate["keywords"]
    if len(keywords) < NEWS_DUPLICATE_MIN_MATCHES:
        return None

    cursor = await db.execute("SELECT news_id FROM search_outbox WHERE operation IN ('index', 'delete')")
    excluded = [str(row["news_id"]) for row in await cursor.fetchall()]
    query = {
        "filter": [{"range": {"created_at": {"gte": f"now-{NEWS_RETENTION_DAYS}d"}}}],
        "should": [{"match_phrase": {"keywords": keyword}} for keyword in keywords],
        "minimum_should_match": NEWS_DUPLICATE_MIN_MATCHES,
    }
    if excluded:
        query["must_not"] = [{"ids": {"values": excluded}}]
    response = await elastic.search(
        index=NEWS_SEARCH_INDEX,
        query={"bool": query},
        min_score=NEWS_DUPLICATE_SCORE,
        source_includes=["news_id"],
        size=20,
        allow_partial_search_results=False,
        track_total_hits=False,
    )
    if response.get("timed_out"):
        raise SearchError("Elasticsearch не завершил поиск дубликатов")
    hits = response["hits"]["hits"]
    if not hits:
        return None

    ids = [hit["_source"]["news_id"] for hit in hits]
    cursor = await db.execute(
        "SELECT n.id FROM news n JOIN raw_news r ON r.id = n.raw_news_id WHERE r.checked AND n.id = ANY(%s)",
        (ids,),
    )
    active = {row["id"] for row in await cursor.fetchall()}
    for hit in hits:
        news_id = hit["_source"]["news_id"]
        if news_id in active:
            return news_id, hit["_score"]
    return None


async def mark_duplicate(db, raw_news_id, duplicate, *, news_id=None):
    async with db.transaction():
        if news_id is not None:
            await db.execute("DELETE FROM news WHERE id = %s", (news_id,))
            await db.execute(
                """
                UPDATE search_outbox SET operation = 'delete', attempts = 0, next_attempt_at = now()
                WHERE news_id = %s
                """,
                (news_id,),
            )
        await db.execute(
            """
            UPDATE raw_news SET checked = true, duplicate_of_news_id = %s, duplicate_score = %s
            WHERE id = %s
            """,
            (*duplicate, raw_news_id),
        )
    logger.info("Дубликат raw_news_id=%s, news_id=%s, оценка=%s", raw_news_id, *duplicate)


async def delete_document(db, elastic, news_id):
    try:
        await elastic.delete(index=NEWS_SEARCH_INDEX, id=str(news_id), refresh="wait_for")
    except NotFoundError:
        pass
    await db.execute("DELETE FROM search_outbox WHERE news_id = %s", (news_id,))


async def preparing_reindex(db):
    cursor = await db.execute("SELECT 1 FROM search_outbox WHERE operation = 'reindex' LIMIT 1")
    return await cursor.fetchone() is not None


async def stage_candidate(db, elastic, candidate):
    await ensure_index(db, elastic)
    if await preparing_reindex(db):
        return None

    raw_news_id = candidate["raw_news_id"]
    duplicate = await find_duplicate(db, elastic, candidate)
    if duplicate:
        await mark_duplicate(db, raw_news_id, duplicate)
        return None

    cursor = await db.execute(
        """
        WITH candidate AS (
            INSERT INTO news (text, raw_news_id) VALUES (%s, %s) RETURNING id
        )
        INSERT INTO search_outbox (news_id, operation) SELECT id, 'index' FROM candidate
        RETURNING news_id, operation, attempts
        """,
        (candidate["ai_summary"], raw_news_id),
    )
    return await cursor.fetchone()


async def index_document(db, elastic, job, *, fresh):
    news_id = job["news_id"]
    if not fresh:
        await ensure_index(db, elastic)
        if job["operation"] == "index" and await preparing_reindex(db):
            return

    cursor = await db.execute(
        """
        SELECT n.id AS news_id, n.raw_news_id, r.keywords, n.created_at, r.header, r.published_at, r.ai_summary
        FROM news n JOIN raw_news r ON r.id = n.raw_news_id WHERE n.id = %s
        """,
        (news_id,),
    )
    document = await cursor.fetchone()
    if document is None:
        await delete_document(db, elastic, news_id)
        return

    if job["operation"] == "index" and not fresh:
        duplicate = await find_duplicate(db, elastic, document)
        if duplicate:
            await mark_duplicate(db, document["raw_news_id"], duplicate, news_id=news_id)
            return

    document = {key: document[key] for key in ("news_id", "raw_news_id", "keywords", "created_at")}
    await elastic.index(index=NEWS_SEARCH_INDEX, id=str(news_id), document=document, refresh="wait_for")
    async with db.transaction():
        if job["operation"] == "index":
            await db.execute("UPDATE raw_news SET checked = true WHERE id = %s", (document["raw_news_id"],))
        await db.execute("DELETE FROM search_outbox WHERE news_id = %s", (news_id,))
    logger.info("Индекс: %s для news_id=%s", job["operation"], news_id)


def retry_delay(attempts):
    return min(5 * 2 ** min(attempts, 8), 900)


async def stage_next(db, elastic):
    cursor = await db.execute(
        """
        SELECT id AS raw_news_id, header, published_at, ai_summary, keywords, attempts FROM raw_news r
        WHERE NOT checked AND ai_summary IS NOT NULL AND next_attempt_at <= now()
          AND NOT EXISTS (SELECT FROM news WHERE raw_news_id = r.id)
          AND NOT EXISTS (SELECT FROM search_outbox WHERE operation = 'reindex')
        ORDER BY next_attempt_at, id LIMIT 1
        """
    )
    candidate = await cursor.fetchone()
    if candidate is None:
        return False, None

    try:
        return True, await stage_candidate(db, elastic, candidate)
    except (ApiError, TransportError, SearchError) as error:
        delay = retry_delay(candidate["attempts"])
        await db.execute(
            """
            UPDATE raw_news SET attempts = attempts + 1, next_attempt_at = now() + make_interval(secs => %s)
            WHERE id = %s
            """,
            (delay, candidate["raw_news_id"]),
        )
        logger.warning("Поиск raw_news_id=%s, повтор через %s с: %s", candidate["raw_news_id"], delay, error)
        return True, None


async def sync_next(db, elastic):
    async with try_lock_async(db, SEARCH_LOCK) as acquired:
        if not acquired:
            return False

        cursor = await db.execute(
            """
            SELECT news_id, operation, attempts
            FROM search_outbox WHERE next_attempt_at <= now()
              AND (operation <> 'index' OR NOT EXISTS (
                  SELECT FROM search_outbox WHERE operation = 'reindex'
              ))
            ORDER BY next_attempt_at, news_id LIMIT 1
            """
        )
        job = await cursor.fetchone()
        fresh = job is None
        if fresh:
            processed, job = await stage_next(db, elastic)
            if job is None:
                return processed

        news_id = job["news_id"]
        try:
            if job["operation"] == "delete":
                await delete_document(db, elastic, news_id)
            else:
                await index_document(db, elastic, job, fresh=fresh)
        except (ApiError, TransportError, SearchError) as error:
            delay = retry_delay(job["attempts"])
            await db.execute(
                """
                UPDATE search_outbox SET attempts = attempts + 1,
                    next_attempt_at = now() + make_interval(secs => %s) WHERE news_id = %s
                """,
                (delay, news_id),
            )
            logger.warning("Индекс: %s для news_id=%s, попытка=%s, повтор через %s с: %s",
                           job["operation"], news_id, job["attempts"] + 1, delay, error)
        return True
