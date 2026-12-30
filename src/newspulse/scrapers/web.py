from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

import httpx
from bs4 import BeautifulSoup

if TYPE_CHECKING:
    from newspulse.db.repository import Repository

from newspulse.scrapers.base import (
    _FETCH_SEMAPHORE,  # noqa: F401 — re-exported for tests/scripts
    HEADERS,
    BaseScraper,
    KnownUrls,
    ScrapedArticle,
    _fetch_article_content,
    no_known_urls,
)

logger = logging.getLogger(__name__)


class ArkaScraper(BaseScraper):
    """Scrapes https://arka.am/am/news/ — Armenian financial/economic news agency."""

    BASE_URL = "https://arka.am"
    NEWS_URL = "https://arka.am/am/news/"

    def __init__(self, known_urls: KnownUrls = no_known_urls) -> None:
        self._known_urls = known_urls

    async def scrape(self, client: httpx.AsyncClient) -> list[ScrapedArticle]:
        try:
            resp = await client.get(self.NEWS_URL, headers=HEADERS, timeout=20)
            resp.raise_for_status()
        except Exception as e:
            logger.error("ArkaScraper failed to fetch: %s", e)
            return []

        soup = BeautifulSoup(resp.text, "lxml")
        stubs: list[tuple[str, str, str, str | None]] = []
        seen_urls: set[str] = set()

        for item in soup.select("div.news-item"):
            title_link = item.select_one("a.news-item-title")
            if not title_link:
                continue
            href = title_link.get("href", "")
            if not href:
                continue
            url = href if href.startswith("http") else self.BASE_URL + href
            if url in seen_urls:
                continue
            seen_urls.add(url)

            title_el = title_link.select_one("h2.page-subheader")
            title = title_el.get_text(strip=True) if title_el else title_link.get_text(strip=True)
            if not title:
                continue

            preview_el = item.select_one("a.news-item-preview")
            summary = preview_el.get_text(strip=True) if preview_el else ""

            date_el = item.select_one("span.news-date-time")
            published_at = date_el.get_text(strip=True) if date_el else None

            stubs.append((url, title, summary, published_at))

        # Pages of already stored articles don't need to be downloaded again
        known = await self._known_urls([url for url, _, _, _ in stubs])

        async def _content(url: str) -> str:
            return "" if url in known else await _fetch_article_content(client, url)

        contents = await asyncio.gather(*[_content(url) for url, _, _, _ in stubs])

        articles: list[ScrapedArticle] = []
        for (url, title, summary, published_at), content in zip(stubs, contents):
            articles.append(
                ScrapedArticle(
                    source="Arka.am",
                    title=title,
                    url=url,
                    summary=(summary or content)[:500],
                    published_at=published_at,
                    content=content,
                )
            )
        return articles


class LurerScraper(BaseScraper):
    """Reads 1lurer.am (Public TV news) through its Google News sitemap; it has no RSS feed."""

    SITEMAP_URL = "https://1lurer.am/google-news-sitemap.xml"
    # The sitemap covers two days (~200 Armenian articles); the newest are enough
    MAX_ARTICLES = 100

    def __init__(self, known_urls: KnownUrls = no_known_urls) -> None:
        self._known_urls = known_urls

    async def scrape(self, client: httpx.AsyncClient) -> list[ScrapedArticle]:
        try:
            resp = await client.get(self.SITEMAP_URL, headers=HEADERS, timeout=20)
            resp.raise_for_status()
        except Exception as e:
            logger.error("LurerScraper failed to fetch: %s", e)
            return []

        def _text(entry, tag: str) -> str:
            el = entry.find(tag)
            return el.get_text(strip=True) if el else ""

        articles: list[ScrapedArticle] = []
        for entry in BeautifulSoup(resp.content, "xml").find_all("url"):
            url, title = _text(entry, "loc"), _text(entry, "title")
            # The same sitemap lists Russian, English and Azerbaijani articles
            if "/hy/" not in url or not title:
                continue
            articles.append(
                ScrapedArticle(
                    source="1Lurer",
                    title=title,
                    url=url,
                    summary="",
                    published_at=_text(entry, "publication_date") or None,
                )
            )
        if not articles:
            logger.warning("LurerScraper: the sitemap has no Armenian articles.")
        articles.sort(key=lambda a: a.published_at or "", reverse=True)
        articles = articles[: self.MAX_ARTICLES]

        known = await self._known_urls([a.url for a in articles])
        new = [a for a in articles if a.url not in known]
        # Only the body: the rest of the page is tags, buttons and related articles.
        # TV bulletins have no body and keep empty content.
        bodies = await asyncio.gather(
            *[_fetch_article_content(client, a.url, ("article .prose",)) for a in new]
        )
        for article, body in zip(new, bodies):
            article.content = body
        return articles


async def get_all_scrapers(repo: "Repository") -> list[BaseScraper]:
    from newspulse.scrapers.rss import RssScraper
    from newspulse.scrapers.telegram import TelegramChannelScraper

    scrapers: list[BaseScraper] = [
        RssScraper(known_urls=repo.get_known_urls),
        ArkaScraper(known_urls=repo.get_known_urls),
        LurerScraper(known_urls=repo.get_known_urls),
    ]
    channels = await repo.get_active_telegram_channels()
    if channels:
        scrapers.append(TelegramChannelScraper(channels))
    return scrapers
