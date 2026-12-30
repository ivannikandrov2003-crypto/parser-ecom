"""Public search. PostgreSQL owns publication state, Elasticsearch supplies ordered IDs."""

import hashlib
import logging
from pathlib import Path

from elasticsearch import ApiError, TransportError

from config import NEWS_AUTHOR_STYLE
from ..database import FEED_SEARCH_LOCK, try_lock_async
from ..shared.news_quality import normalized_words

logger = logging.getLogger(__name__)
RULES = [
    line.strip()
    for line in Path(__file__).with_name("feed_synonyms.txt").read_text(encoding="utf-8").splitlines()
    if line.strip() and not line.startswith("#")
]
# A changed dictionary needs a new analyzer. Never mutate the duplicate detection index.
INDEX = "ecom-feed-v1-" + hashlib.sha256("\n".join(RULES).encode()).hexdigest()[:12]
ANALYSIS = {
    "tokenizer": {"words": {"type": "pattern", "pattern": r"[^\p{L}\p{N}]+"}},
    "char_filter": {"fold_yo": {"type": "mapping", "mappings": ["ё => е", "Ё => Е"]}},
    "filter": {
        "ru": {"type": "stemmer", "language": "russian"},
        "brands": {"type": "synonym_graph", "synonyms": RULES},
    },
    "analyzer": {
        name: {"type": "custom", "tokenizer": "words", "char_filter": ["fold_yo"], "filter": filters}
        for name, filters in {
            "plain": ["lowercase", "ru"],
            "expanded": ["lowercase", "ru", "brands"],
        }.items()
    },
}
MAPPING = {
    "dynamic": "strict",
    "properties": {
        "published_at": {"type": "date"},
        "source": {"type": "keyword"},
        "content": {"type": "text", "analyzer": "plain", "search_analyzer": "expanded"},
        "long_content": {"type": "text", "analyzer": "plain", "search_analyzer": "expanded"},
    },
}


async def sync_feed(db, elastic):
    try:
        async with try_lock_async(db, FEED_SEARCH_LOCK) as acquired:
            if not acquired:
                return False
            if not await elastic.indices.exists(index=INDEX):
                await db.execute("""
                    INSERT INTO feed_search_queue (news_id) SELECT id FROM news
                    ON CONFLICT DO NOTHING
                """)
                await elastic.indices.create(
                    index=INDEX,
                    settings={"number_of_shards": 1, "number_of_replicas": 0, "analysis": ANALYSIS},
                    mappings=MAPPING,
                )
            return await sync_batch(db, elastic)
    except (ApiError, TransportError) as error:
        logger.warning("Индекс ленты временно недоступен: %s", error)
        return False


async def sync_batch(db, elastic):
    cursor = await db.execute("""
        SELECT q.news_id, q.revision, r.checked, r.published_at, r.source, r.source_name,
               COALESCE(n.editor_title, r.header) AS title, n.text, n.full_text, r.keywords
        FROM feed_search_queue q LEFT JOIN news n ON n.id = q.news_id
        LEFT JOIN raw_news r ON r.id = n.raw_news_id
        ORDER BY q.news_id LIMIT 100
    """)
    rows = await cursor.fetchall()
    if not rows:
        return False
    operations = []
    for row in rows:
        action = "index" if row["checked"] else "delete"
        operations.append({action: {"_id": str(row["news_id"])}})
        if row["checked"]:
            content = [row["title"], row["text"], row["source_name"], *(row["keywords"] or [])]
            operations.append(
                {
                    "published_at": row["published_at"],
                    "source": row["source"],
                    "content": content,
                    "long_content": [*content, row["full_text"]],
                }
            )
    result = await elastic.bulk(index=INDEX, operations=operations, refresh="wait_for")
    done = []
    for row, item in zip(rows, result["items"], strict=True):
        action, status = next(iter(item.items()))
        if status["status"] < 300 or (action == "delete" and status.get("result") == "not_found"):
            done.append(row)
        else:
            logger.error("Ошибка индексации новости %s: %s", row["news_id"], status.get("error"))
    if done:
        # A concurrent edit increments revision and must stay queued.
        await db.execute(
            """
            DELETE FROM feed_search_queue q USING unnest(%s::bigint[], %s::bigint[]) AS batch(id, rev)
            WHERE q.news_id = batch.id AND q.revision = batch.rev
        """,
            ([r["news_id"] for r in done], [r["revision"] for r in done]),
        )
    return len(done) == len(rows)


async def search_ids(elastic, text, before_time, before_url, size):
    field = "long_content" if NEWS_AUTHOR_STYLE != "off" else "content"
    options = dict(
        index=INDEX,
        size=size,
        source=False,
        allow_partial_search_results=False,
        sort=[{"published_at": "desc"}, {"source": "asc"}],
        track_total_hits=1,
    )
    if before_time is not None:
        options["search_after"] = [before_time, before_url]
    match = {"query": text, "operator": "and"}
    try:
        for fuzzy in (False, True):
            if fuzzy:
                match.update(fuzziness="AUTO:4,9", prefix_length=1, max_expansions=20)
            result = await elastic.search(query={"match": {field: match.copy()}}, **options)
            if result["timed_out"]:
                return None
            # Total is independent of search_after. Never append fuzzy hits to an exact page.
            if result["hits"]["total"]["value"] or fuzzy:
                return [int(hit["_id"]) for hit in result["hits"]["hits"]]
    except (ApiError, TransportError) as error:
        logger.warning("Резервный поиск PostgreSQL: %s", error)
        return None


ALIASES = {}
for rule in RULES:
    group = tuple(dict.fromkeys(" ".join(normalized_words(term)) for term in rule.split(",")))
    for term in group:
        ALIASES[tuple(term.split())] = group
MAX_PHRASE = max(map(len, ALIASES))


def fallback_groups(text):
    words = normalized_words(text)
    while words:
        for length in range(min(MAX_PHRASE, len(words)), 0, -1):
            phrase = tuple(words[:length])
            if phrase in ALIASES or length == 1:
                yield ALIASES.get(phrase, phrase)
                del words[:length]
                break


def fallback_filter(text):
    """Match all concepts, allowing alternate spellings inside each group."""
    groups = list(fallback_groups(text))
    if not groups:
        return " AND FALSE", []
    fields = "COALESCE(n.editor_title, r.header), n.text, r.source_name, r.keywords::text"
    if NEWS_AUTHOR_STYLE != "off":
        fields += ", n.full_text"
    # All tsquery lexemes come from normalized_words (letters/digits only).
    query = " & ".join("(" + " | ".join(term.replace(" ", " <-> ") for term in group) + ")" for group in groups)
    return (
        f""" AND to_tsvector('russian', replace(lower(concat_ws(' ', {fields}) COLLATE "und-x-icu"), 'ё', 'е'))
                    @@ to_tsquery('russian', %s)""",
        [query],
    )
