import asyncio
import html
import logging

import feedparser
import httpx

from newspulse.scrapers.base import (
    HEADERS,
    BaseScraper,
    KnownUrls,
    ScrapedArticle,
    _fetch_article_content,
    _fetch_paragraphs,
    no_known_urls,
)

logger = logging.getLogger(__name__)

RSS_FEEDS = [
    ("BBC World", "http://feeds.bbci.co.uk/news/world/rss.xml"),
    ("Al Jazeera", "https://www.aljazeera.com/xml/rss/all.xml"),
    ("CivilNet", "https://www.civilnet.am/hy/rss"),
    ("NEWS.am", "https://news.am/arm/rss/"),
    ("Azatutyun", "https://www.azatutyun.am/api/"),
    ("Hetq", "https://hetq.am/hy/rss"),
    ("Mediamax", "https://mediamax.am/am/index.rss"),
    ("APA", "https://en.apa.az/rss"),
]

# Feeds that describe an article in one sentence or not at all, and where its page has the
# text. The general selectors don't suit them: on Al Jazeera's video pages they find another
# article, on APA's pages they take the whole menu.
PAGE_PARAGRAPHS = {"BBC World": "article p", "Al Jazeera": ".wysiwyg p", "APA": ".texts p"}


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
            summary = html.unescape(summary)  # Al Jazeera escapes its texts twice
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

        # Fetch the text of new articles if the feed has none or only a teaser
        known = await self._known_urls([a.url for a in articles])
        new = [a for a in articles if a.url not in known]
        await asyncio.gather(*[self._add_text(client, a) for a in new], return_exceptions=True)
        return articles

    @staticmethod
    async def _add_text(client: httpx.AsyncClient, article: ScrapedArticle) -> None:
        if selector := PAGE_PARAGRAPHS.get(article.source):
            body = await _fetch_paragraphs(client, article.url, selector)
            article.content = f"{article.content}\n{body}".strip()
        elif len(article.content) < 50:
            body = await _fetch_article_content(client, article.url)
            article.content = body or article.content
