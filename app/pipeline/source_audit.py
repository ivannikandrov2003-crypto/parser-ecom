"""Check the configured sources without writing to PostgreSQL or publishing news."""

import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from app.sources.rss import FetchError
from app.sources.source_input import prepare_article, read_source, source_routes


def check_route(source, route, now):
    result = {"method": route.method, "url": route.url}
    try:
        entries = read_source(source, route, now - timedelta(days=7))
    except FetchError as error:
        return {**result, "status": "unavailable", "reason": str(error)}

    failures = []
    cutoff = now - timedelta(hours=24)
    fresh_entries = [entry for entry in entries if entry.published_at and cutoff <= entry.published_at <= now]
    best = None
    for entry in (fresh_entries or entries)[:3]:
        try:
            article = prepare_article(entry, render=route.method == "playwright")
        except FetchError as error:
            failures.append(str(error))
            continue
        if article.published_at is None:
            failures.append(f"Нет даты публикации: {entry.url}")
            continue
        status = "post" if entry.body else "excerpt" if article.is_excerpt else "full_text"
        sample = {
            "status": status, "article_url": entry.url, "published_at": article.published_at.isoformat(),
            "within_24h": cutoff <= article.published_at <= now,
        }
        if status != "excerpt":
            best = sample
            break
        if best is None:
            best = sample
    if best is None:
        best = {"status": "list_only", "reason": failures[0] if failures else "Нет публикаций для проверки"}
    return {**result, "entries": len(entries), **best}


def check_source(source, routes, now, all_routes):
    results = []
    for route in routes:
        result = check_route(source, route, now)
        results.append(result)
        if not all_routes and result["status"] in {"full_text", "excerpt", "post"}:
            break
    return {"source": source, "routes": results}


def main():
    arguments = argparse.ArgumentParser(description=__doc__)
    arguments.add_argument("sources", nargs="*", help="Названия источников из config.py")
    arguments.add_argument("--all-routes", action="store_true", help="Проверить также запасные способы")
    options = arguments.parse_args()
    sources = source_routes()
    for name in options.sources:
        if name not in sources:
            arguments.error(f"Неизвестный источник: {name}")
    names = options.sources or sources
    now = datetime.now(timezone.utc)
    with ThreadPoolExecutor(max_workers=6) as pool:
        tasks = [pool.submit(check_source, name, sources[name], now, options.all_routes) for name in names]
        for task in tasks:
            print(json.dumps(task.result(), ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
