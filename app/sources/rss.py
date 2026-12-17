"""RSS and Atom feed loading and parsing."""

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from re import sub
from subprocess import TimeoutExpired, run
from time import sleep
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, Tag
from curl_cffi import requests
from curl_cffi.requests.exceptions import ConnectionError, RequestException, SSLError, Timeout

from config import KEYWORDS, RSS_STANDARD_HTTP_SOURCES

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FeedArticle:
    """A publication from an input source."""

    source: str
    title: str
    url: str
    published_at: datetime | None
    excerpt: str = ""
    body: str = ""


class FetchError(RuntimeError):
    """Page fetch or feed parsing failure."""

    def __init__(self, message: str, *, retry_at: datetime | None = None, status: int | None = None):
        super().__init__(message)
        self.retry_at = retry_at
        self.status = status


@dataclass(frozen=True)
class FeedResponse:
    content: bytes
    url: str


FETCH_TIMEOUT_SECONDS = 5


def fetch_page(url: str) -> requests.Response:
    """Downloads an RSS feed or article in one attempt with a shared timeout."""
    try:
        response = requests.get(url, impersonate="chrome110", timeout=FETCH_TIMEOUT_SECONDS, max_redirects=5)
    except SSLError:
        raise FetchError(f"TLS verification failed for {url}") from None
    except Timeout:
        raise FetchError(f"Loading {url} took longer than {FETCH_TIMEOUT_SECONDS} seconds") from None
    except ConnectionError:
        raise FetchError(f"Network failure while loading {url}") from None
    except RequestException as error:
        raise FetchError(f"Failed to load {url} (curl code {error.code})") from None

    _check_status(response.status_code, url, response.headers.get("Retry-After"))
    return response


def _check_status(status: int, url: str, retry_after: str | None):
    if status == 200:
        return
    retry_at = None
    if status == 429:
        now = datetime.now(timezone.utc)
        value = (retry_after or "").strip()
        try:
            if value.isascii() and value.isdecimal():
                retry_at = now + timedelta(seconds=int(value))
            elif value:
                date = parsedate_to_datetime(value)
                retry_at = date if date.tzinfo else date.replace(tzinfo=timezone.utc)
        except (OverflowError, ValueError):
            pass
        if retry_at is None:
            retry_at = now + timedelta(minutes=30)
    raise FetchError(f"HTTP {status} while loading {url}", retry_at=retry_at, status=status)


def _fetch_standard_rss(url: str) -> FeedResponse:
    """Plain HTTP request to a public feed via the system curl."""
    try:
        response = run(
            [
                "curl", "--disable", "--silent", "--show-error", "--location", "--max-redirs", "5",
                "--proto", "=http,https", "--proto-redir", "=http,https",
                "--max-time", str(FETCH_TIMEOUT_SECONDS),
                "--write-out", "%{stderr}%{http_code}\n%{url_effective}\n%header{retry-after}",
                "--", url,
            ],
            capture_output=True,
            timeout=FETCH_TIMEOUT_SECONDS + 1,
            check=False,
        )
    except TimeoutExpired:
        raise FetchError(f"Loading {url} took longer than {FETCH_TIMEOUT_SECONDS} seconds") from None
    except OSError:
        raise FetchError("Reading the Izvestia RSS feed requires the system curl") from None

    if response.returncode == 28:
        raise FetchError(f"Loading {url} took longer than {FETCH_TIMEOUT_SECONDS} seconds")
    if response.returncode:
        raise FetchError(f"Failed to load {url} (curl exit code {response.returncode})")
    try:
        status, final_url, retry_after = response.stderr.decode().split("\n", 2)
        status_code = int(status)
    except (UnicodeError, ValueError):
        raise FetchError(f"Failed to read the HTTP response for {url}") from None
    _check_status(status_code, url, retry_after)
    return FeedResponse(response.stdout, final_url or url)


def _text(item: Tag, name: str) -> str:
    tag = item.find(name, recursive=False)
    return tag.get_text().strip() if isinstance(tag, Tag) else ""


def _article_excerpt(item: Tag) -> str:
    tag = item.find(["description", "summary"], recursive=False)
    if not isinstance(tag, Tag):
        return ""
    value = tag.decode_contents() if tag.find(True) else tag.get_text()
    if "<" in value:
        value = BeautifulSoup(value, "html.parser").get_text(" ", strip=True)
    return sub(r"\s+([.,!?;:])", r"\1", " ".join(value.split()))


def _article_url(item: Tag, feed_url: str) -> str | None:
    links = [
        link.get_text().strip() or link.get("href")
        for link in item.find_all("link", recursive=False)
        if link.get("rel") in (None, "alternate")
    ]
    for value in [*links, _text(item, "guid")]:
        if not isinstance(value, str) or not value.strip():
            continue
        try:
            url = urljoin(feed_url, value.strip())
            parsed = urlsplit(url)
            if parsed.scheme in {"http", "https"} and parsed.hostname and parsed.username is None:
                return url
        except ValueError:
            continue
    return None


def parse_date(value: str, default_timezone=timezone.utc) -> datetime | None:
    if not value:
        return None
    try:
        date = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
        except (ValueError, OverflowError):
            return None
    if date.tzinfo is None:
        date = date.replace(tzinfo=default_timezone)
    return date.astimezone(timezone.utc)


def _publication_date(item: Tag) -> datetime | None:
    for name in ("pubDate", "published", "date", "updated"):
        if date := parse_date(_text(item, name)):
            return date
    return None


def get_source_updates(source: str, url: str, *, filter_titles: bool = True) -> list[FeedArticle]:
    """Returns matching publications of one feed in the original order."""
    logger.info("Reading RSS %s", source)
    response = _fetch_standard_rss(url) if source in RSS_STANDARD_HTTP_SOURCES else fetch_page(url)
    soup = BeautifulSoup(response.content, "xml")
    root = soup.find()
    if root is None or root.name not in {"rss", "feed", "RDF"}:
        raise FetchError(f"Source {source} returned a response without RSS or Atom")

    articles = []
    for item in root.find_all("item") or root.find_all("entry"):
        title = _text(item, "title")
        if not title or (filter_titles and not any(word in title.lower() for word in KEYWORDS)):
            continue
        link = _article_url(item, response.url or url)
        if link:
            articles.append(FeedArticle(source, title, link, _publication_date(item), _article_excerpt(item)))
    return articles


def get_updates(sources: Mapping[str, str]) -> list[dict[str, str]]:
    """Returns matches in the legacy format with the URL in the link field."""
    news = []
    for source, url in sources.items():
        try:
            articles = get_source_updates(source, url)
        except FetchError as error:
            logger.warning("Failed to read RSS %s: %s", source, error)
            continue
        news.extend({"source": article.source, "title": article.title, "link": article.url} for article in articles)
        sleep(2)
    return news
