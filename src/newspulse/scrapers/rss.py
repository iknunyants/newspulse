import asyncio
import logging

import feedparser
import httpx

from newspulse.scrapers.base import (
    HEADERS,
    BaseScraper,
    KnownUrls,
    ScrapedArticle,
    _fetch_article_content,
    no_known_urls,
)

logger = logging.getLogger(__name__)

RSS_FEEDS = [
    ("BBC World", "http://feeds.bbci.co.uk/news/world/rss.xml"),
    ("Al Jazeera", "https://www.aljazeera.com/xml/rss/all.xml"),
    ("CivilNet", "https://www.civilnet.am/hy/rss"),
    ("1Lurer", "https://www.1lurer.am/hy/rss"),
    ("NEWS.am", "https://news.am/arm/rss/"),
    ("Azatutyun", "https://www.azatutyun.am/api/"),
    ("Hetq", "https://hetq.am/hy/rss"),
    ("Mediamax", "https://mediamax.am/am/index.rss"),
    ("APA", "https://en.apa.az/rss"),
]


class RssScraper(BaseScraper):
    def __init__(
        self,
        feeds: list[tuple[str, str]] = RSS_FEEDS,
        known_urls: KnownUrls = no_known_urls,
    ) -> None:
        self._feeds = feeds
        self._known_urls = known_urls

    async def _scrape_feed(
        self, client: httpx.AsyncClient, source_name: str, feed_url: str
    ) -> list[ScrapedArticle]:
        """Scrape a single RSS feed."""
        articles: list[ScrapedArticle] = []
        resp = await client.get(feed_url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        feed = feedparser.parse(resp.text)
        for entry in feed.entries:
            title = entry.get("title", "").strip()
            url = entry.get("link", "").strip()
            if not title or not url:
                continue
            summary = (entry.get("summary", "") or entry.get("description", "")).strip()
            if "<" in summary:
                from bs4 import BeautifulSoup

                summary = BeautifulSoup(summary, "lxml").get_text(separator=" ", strip=True)
            published_at = None
            if hasattr(entry, "published"):
                published_at = entry.published
            articles.append(
                ScrapedArticle(
                    source=source_name,
                    title=title,
                    url=url,
                    summary="",
                    published_at=published_at,
                    content=summary,
                )
            )
        return articles

    async def scrape(self, client: httpx.AsyncClient) -> list[ScrapedArticle]:
        articles: list[ScrapedArticle] = []
        results = await asyncio.gather(
            *[self._scrape_feed(client, name, url) for name, url in self._feeds],
            return_exceptions=True,
        )
        for (name, feed_url), result in zip(self._feeds, results):
            if isinstance(result, Exception):
                logger.error("RSS feed %s failed: %s", feed_url, result)
                continue
            if not result:
                logger.warning("RSS feed %s (%s) returned no articles.", feed_url, name)
            articles.extend(result)

        # Fetch full article content for new articles with no/short content (title-only feeds)
        known = await self._known_urls([a.url for a in articles])
        needs_content = [
            (i, a) for i, a in enumerate(articles)
            if len(a.content) < 50 and a.url not in known
        ]
        if needs_content:
            fetched = await asyncio.gather(
                *[_fetch_article_content(client, a.url) for _, a in needs_content],
                return_exceptions=True,
            )
            for (idx, article), body in zip(needs_content, fetched):
                if isinstance(body, str) and body:
                    article.content = body

        return articles
