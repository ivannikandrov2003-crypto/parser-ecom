"""Search only previously collected reports. Never fetch model-provided URLs."""

from difflib import SequenceMatcher

from elasticsearch import ApiError, TransportError
from pydantic import AnyHttpUrl, ValidationError

from app.backend.feed_search import INDEX, fallback_groups
from app.ai.longread_schema import obscene
from app.shared.news_quality import normalized_words


def document(row, number, length):
    url = AnyHttpUrl(row["source"])
    if url.username or url.password or obscene(row["source_name"]):
        raise ValueError("Проверьте данные источника")
    return dict(
        id=f"S{number}",
        url=str(url),
        name=row["source_name"],
        date=row["published_at"].isoformat(),
        title=row["header"],
        excerpt=row["article"][:length],
        announcement=row["is_feed_excerpt"],
    )


GENERIC = set(
    "россия россии российский рубль рублей млрд млн тыс рост вырос выросли продажи рынок продаж года году за год для по от на до из об и в с при".split()
)


def significant(group):
    return any(len(t) > 2 and t not in GENERIC and not t.isdigit() for term in group for t in term.split())


async def research(db, elastic, story, limit=5, *, subject="", event=""):
    sources = [document(story, 1, 8500)]
    terms = " ".join(story["keywords"] or []) or story["header"]
    groups = [g for g in dict.fromkeys(fallback_groups(terms)) if significant(g)][:16]
    anchors = [g for g in groups if any(any(c.isascii() and c.isalpha() for c in term) for term in g)]
    entities = [g for g in fallback_groups(subject) if significant(g)]
    topics = [g for g in fallback_groups(event) if significant(g) and g not in entities]
    if not groups or not limit:
        return sources
    ids = []
    if elastic is not None:
        try:
            result = await elastic.search(
                index=INDEX,
                size=30,
                source=False,
                query={
                    "bool": {
                        "must": [{"match": {"content": {"query": terms, "minimum_should_match": "40%"}}}],
                        "filter": [{"range": {"published_at": {"lt": story["published_at"].isoformat()}}}],
                    }
                },
            )
            ids = [int(hit["_id"]) for hit in result["hits"]["hits"]]
        except ApiError, TransportError:
            pass
    # FTS also finds new items while the feed index is catching up.
    query = " | ".join(term.replace(" ", " <-> ") for group in groups for term in group)
    rows = await db.execute(
        """
        WITH candidates AS (
            SELECT r.header,r.source,r.source_name,r.published_at,r.is_feed_excerpt,left(r.text,4000) AS article,
                   n.id, to_tsvector('russian',replace(lower(concat_ws(' ',r.header,n.text,r.keywords::text)
                               COLLATE "und-x-icu"),'ё','е')) AS doc
            FROM news n JOIN raw_news r ON r.id=n.raw_news_id
            WHERE r.checked AND r.published_at < %s AND r.published_at >= %s - interval '30 days'
              AND r.duplicate_of_news_id IS NULL AND n.id <> %s
        )
        SELECT *, ts_rank(doc,q) AS score FROM candidates, to_tsquery('russian',%s) q
        WHERE id=ANY(%s) OR doc @@ q ORDER BY score DESC, published_at DESC LIMIT 30
    """,
        (story["published_at"], story["published_at"], story["news_id"], query, ids),
    )
    titles = [" ".join(normalized_words(story["header"]))]
    for row in await rows.fetchall():
        title = " ".join(normalized_words(row["header"]))
        if not title or any(SequenceMatcher(None, title, t).ratio() >= 0.78 for t in titles):
            continue
        words = " " + " ".join(normalized_words(row["header"] + " " + row["article"][:1200])) + " "
        stems = {w[:5] for w in words.split() if len(w) > 2}

        def overlaps(concepts):
            return any(term[:5] in stems for group in concepts for term in group)

        if entities and not overlaps(entities):
            continue
        if topics and not overlaps(topics):
            continue
        matches = sum(any(f" {term} " in words for term in group) for group in groups)
        if anchors and not any(f" {term} " in words for group in anchors for term in group):
            continue
        named_subject = any(f" {term} " in f" {title} " for group in anchors for term in group)
        if not named_subject and matches < min(2, len(groups)):
            continue
        try:
            source = document(row, len(sources) + 1, 1100)
        except ValidationError, ValueError:
            continue
        if any(source["url"].split("?")[0] == s["url"].split("?")[0] for s in sources):
            continue
        sources.append(source)
        titles.append(title)
        if len(sources) > limit:
            break
    return sources
