"""Find news links in public HTML and render JavaScript pages when configured."""

import json
import os
import re
from collections import deque
from datetime import datetime
from threading import BoundedSemaphore
from urllib.parse import urldefrag, urljoin, urlsplit
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from .parser import FeedArticle, FeedResponse, FetchError, _check_status, fetch_page, parse_date

MOSCOW = ZoneInfo("Europe/Moscow")
MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
BROWSER_SLOTS = BoundedSemaphore(2)
DATE_TEXT = re.compile(
    r"(?<!\d)(?P<day>\d{1,2})(?:\.(?P<numeric_month>\d{2})\.|\s+(?P<month>"
    + "|".join(MONTHS)
    + r")\s+)(?P<year>20\d{2}|\d{2})(?:\s*(?:г\.?\s*)?,?\s*(?:в\s*)?"
    + r"(?P<time>\d{1,2}:\d{2}))?(?!\d)",
    re.IGNORECASE,
)
DATE_ELEMENTS = (
    "time[datetime], meta[property='article:published_time'], meta[name='pubdate'], "
    "meta[name='publication_date'], [itemprop='datePublished'], time, "
    "[class*='date' i], [class*='published' i]"
)


def html_date(value):
    if date := parse_date(value, MOSCOW):
        return date
    match = DATE_TEXT.search(value or "")
    if not match:
        return None
    month = match["numeric_month"] or MONTHS.index(match["month"].lower()) + 1
    year = int(match["year"])
    if year < 100:
        if not match["numeric_month"]:
            return None
        year += 2000
    hour, minute = map(int, (match["time"] or "00:00").split(":"))
    try:
        return datetime(year, int(month), int(match["day"]), hour, minute, tzinfo=MOSCOW)
    except ValueError:
        return None


def element_date(element):
    value = element.get("datetime") or element.get("content") or element.get_text(" ", strip=True)
    return html_date(value) if len(value) < 70 else None


def structured_article(soup):
    for script in soup.select("script[type='application/ld+json']"):
        try:
            objects = deque([json.loads(script.get_text())])
        except ValueError:
            continue
        while objects:
            node = objects.popleft()
            if isinstance(node, dict):
                types = node.get("@type", [])
                if isinstance(types, str):
                    types = [types]
                if isinstance(types, list) and any(
                    kind.endswith(("Article", "Posting")) for kind in types if isinstance(kind, str)
                ):
                    yield node
                objects.extend(node.values())
            elif isinstance(node, list):
                objects.extend(node)


def article_date(soup):
    for node in structured_article(soup):
        value = node.get("datePublished")
        if isinstance(value, str) and (date := html_date(value)):
            return date
    for element in soup.select(DATE_ELEMENTS):
        if date := element_date(element):
            return date
    main = soup.select_one("article, main, [role='main']") or soup.body
    if main:
        # Some press centres render a bare date beside the article heading.
        return html_date(main.get_text(" ", strip=True)[:350])
    return None


def browser_page(url, *, link_pattern=None):
    try:
        from playwright.sync_api import Error, TimeoutError, sync_playwright
    except ImportError:
        raise FetchError("Playwright: установите зависимости парсера") from None

    executable = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE") or None
    with BROWSER_SLOTS:
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(executable_path=executable)
                try:
                    page = browser.new_page(locale="ru-RU")
                    page.route("**/*", lambda route: route.abort() if route.request.resource_type
                               in {"image", "font", "media"} else route.continue_())
                    response = page.goto(url, wait_until="domcontentloaded", timeout=10_000)
                    if response is None:
                        raise FetchError(f"Playwright: нет HTTP-ответа от {url}")
                    _check_status(response.status, url, response.headers.get("retry-after"))
                    if link_pattern:
                        try:
                            page.wait_for_function(
                                """pattern => [...document.links].some(link =>
                                    new RegExp(pattern).test(link.pathname))""",
                                arg=link_pattern, timeout=6000,
                            )
                        except TimeoutError:
                            pass
                    else:
                        try:
                            page.locator("article p, main p, [role='main'] p").first.wait_for(
                                state="attached", timeout=4000,
                            )
                        except TimeoutError:
                            pass
                    return FeedResponse(page.content().encode(), page.url)
                finally:
                    browser.close()
        except TimeoutError:
            raise FetchError(f"Playwright: тайм-аут при загрузке {url}") from None
        except Error as error:
            message = str(error).splitlines()[0]
            raise FetchError(f"Playwright: {message}") from None


def html_entries(source, page, pattern):
    soup = BeautifulSoup(page.content, "html.parser")
    host = urlsplit(page.url).hostname.removeprefix("www.")
    entries = {}
    for link in soup.select("a[href]"):
        try:
            url = urldefrag(urljoin(page.url, link["href"])).url
            parsed = urlsplit(url)
        except ValueError:
            continue
        if not parsed.hostname or parsed.scheme not in {"https", "http"} or parsed.username:
            continue
        if parsed.hostname != host and not parsed.hostname.endswith(f".{host}"):
            continue
        if not re.search(pattern, parsed.path) or url in entries:
            continue
        title = link.get_text(" ", strip=True) or link.get("aria-label", "")
        if not title:
            continue
        date = None
        for card in (link, link.find_parent(["article", "li"])):
            if card is None:
                continue
            for element in card.select(DATE_ELEMENTS):
                date = element_date(element)
                if date:
                    break
            if date:
                break
        if date is None and (match := DATE_TEXT.search(title)):
            date = html_date(match.group())
            title = (title[:match.start()] + title[match.end():]).strip()
        if title:
            entries[url] = FeedArticle(source, title[:300], url, date)
    return list(entries.values())


def get_html_updates(source, url, pattern, *, render=False):
    if render:
        page = browser_page(url, link_pattern=pattern)
    else:
        page = fetch_page(url)
    articles = html_entries(source, page, pattern)
    if not articles:
        raise FetchError(f"{source}: нет ссылок на публикации по шаблону {pattern}")
    return articles
