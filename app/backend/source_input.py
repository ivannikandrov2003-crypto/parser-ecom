"""Common entry point for reading sources and preparing their publications."""

from dataclasses import dataclass
from datetime import datetime

from bs4 import BeautifulSoup
from trafilatura import extract

from config import HTML_SOURCES, PLAYWRIGHT_SOURCES, RSS_EXCERPT_SOURCES, SOURCES, TELEGRAM_INPUT_CHANNELS
from .parser import FetchError, fetch_page, get_source_updates

from .telegram_input import get_telegram_updates
from .web_sources import article_date, browser_page, get_html_updates, structured_article

HTML_ENTRY_LIMIT = 25


@dataclass(frozen=True)
class SourceRoute:
    method: str
    url: str
    argument: str = ""


@dataclass(frozen=True)
class PreparedArticle:
    text: str
    html: bytes = b""
    is_excerpt: bool = False
    published_at: datetime | None = None


def source_routes():
    routes = {}
    for source, url in SOURCES.items():
        routes.setdefault(source, []).append(SourceRoute("rss", url))
    for source, (url, pattern) in HTML_SOURCES.items():
        methods = routes.setdefault(source, [])
        methods.append(SourceRoute("html", url, pattern))
        if source in PLAYWRIGHT_SOURCES:
            methods.append(SourceRoute("playwright", url, pattern))
    for source, channel in TELEGRAM_INPUT_CHANNELS.items():
        methods = routes.setdefault(source, [])
        methods.append(SourceRoute("tdlib", f"https://t.me/{channel}", channel))
        methods.append(SourceRoute("telegram-web", f"https://t.me/s/{channel}", channel))
    return routes


def read_source(source, route, cutoff=None):
    if route.method == "rss":
        return get_source_updates(source, route.url, filter_titles=False)
    if route.method in {"tdlib", "telegram-web"}:
        return get_telegram_updates(source, route.argument, cutoff, preview=route.method == "telegram-web")
    entries = get_html_updates(source, route.url, route.argument, render=route.method == "playwright")
    return entries[:HTML_ENTRY_LIMIT]


def prepare_article(entry, *, render=False):
    if entry.body:
        return PreparedArticle(entry.body, published_at=entry.published_at)
    try:
        page = browser_page(entry.url) if render else fetch_page(entry.url)
        html = page.content
        soup = BeautifulSoup(html, "html.parser")
        article = next((node["articleBody"].strip() for node in structured_article(soup)
                        if isinstance(node.get("articleBody"), str) and node["articleBody"].strip()), "")
        text = article or extract(html, url=page.url or entry.url, include_comments=False)
        if not text or not text.strip():
            raise FetchError("Не удалось извлечь текст статьи")
        return PreparedArticle(text.strip(), html, published_at=entry.published_at or article_date(soup))
    except FetchError:
        excerpt = entry.excerpt.strip()
        if entry.source not in RSS_EXCERPT_SOURCES or not excerpt or excerpt.casefold() == entry.title.strip().casefold():
            raise
        return PreparedArticle(excerpt, is_excerpt=True, published_at=entry.published_at)
