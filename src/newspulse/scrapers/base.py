import asyncio
import logging
import ssl
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )
}


def create_client() -> httpx.AsyncClient:
    """HTTP client for all news sources."""
    # Azatutyun's CDN answers 403 to the TLS 1.3 handshake of recent OpenSSL versions
    # (3.5 in the Docker image), but accepts TLS 1.2.
    tls12 = httpx.create_ssl_context()
    tls12.maximum_version = ssl.TLSVersion.TLSv1_2
    return httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(retries=2),
        mounts={"https://*azatutyun.am": httpx.AsyncHTTPTransport(retries=2, verify=tls12)},
        follow_redirects=True,
        timeout=30,
    )


@dataclass
class ScrapedArticle:
    source: str
    title: str
    url: str
    summary: str
    published_at: str | None
    content: str = ""
    forwarded_from: str | None = None
    media_url: str | None = None
    content_hash: str | None = None


_FETCH_SEMAPHORE = asyncio.Semaphore(5)


_BODY_SELECTORS = (
    "article",
    ".article-content",
    ".article-body",
    ".entry-content",
    ".post-content",
    "main",
)


async def _fetch_page(client: httpx.AsyncClient, url: str) -> BeautifulSoup | None:
    async with _FETCH_SEMAPHORE:
        try:
            resp = await client.get(url, headers=HEADERS, timeout=20)
            resp.raise_for_status()
        except Exception as e:
            logger.debug("Failed to fetch article content from %s: %s", url, e)
            return None
    return BeautifulSoup(resp.text, "lxml")


async def _fetch_article_content(
    client: httpx.AsyncClient, url: str, selectors: tuple[str, ...] = _BODY_SELECTORS
) -> str:
    """Fetch an article page and extract its main body text."""
    soup = await _fetch_page(client, url)
    if soup is None:
        return ""

    for selector in selectors:
        el = soup.select_one(selector)
        if el:
            text = el.get_text(separator=" ", strip=True)
            if len(text) > 100:
                return text

    return ""


async def _fetch_paragraphs(client: httpx.AsyncClient, url: str, selector: str) -> str:
    """Fetch an article page and join the paragraphs that match the selector."""
    soup = await _fetch_page(client, url)
    if soup is None:
        return ""
    texts = [" ".join(p.get_text(" ", strip=True).split()) for p in soup.select(selector)]
    return " ".join(t for t in texts if t and t != "This video can not be played")


# Given article URLs, returns those already stored (their pages need no re-download)
KnownUrls = Callable[[list[str]], Awaitable[set[str]]]


async def no_known_urls(urls: list[str]) -> set[str]:
    return set()


class BaseScraper(ABC):
    @abstractmethod
    async def scrape(self, client: httpx.AsyncClient) -> list[ScrapedArticle]:
        ...
