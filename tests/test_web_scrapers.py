"""Offline tests for web scrapers."""
import ssl

import httpx
import pytest

from newspulse.scrapers.base import create_client
from newspulse.scrapers.rss import RssScraper
from newspulse.scrapers.telegram import _title
from newspulse.scrapers.web import LurerScraper


def _entry(path: str, title: str, date: str) -> str:
    return (
        f"<url><loc>https://1lurer.am/{path}</loc><news:news>"
        "<news:publication><news:name>1Lurer</news:name></news:publication>"
        f"<news:publication_date>{date}</news:publication_date>"
        f"<news:title>{title}</news:title></news:news></url>"
    )


SITEMAP = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
    'xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">'
    + _entry("hy/news/1", "Հին", "2026-12-29T10:00:00+04:00")
    + _entry("ru/news/2", "Русская", "2026-12-30T10:00:00+04:00")
    + _entry("hy/news/3", "Նոր", "2026-12-30T11:00:00+04:00")
    + _entry("hy/news/4", "Լուրեր 21:00", "2026-12-30T12:00:00+04:00")
    + "</urlset>"
)
PAGES = {
    "/google-news-sitemap.xml": SITEMAP,
    "/hy/news/3": f"<article>կիսվել<div class='prose'>{'բառ ' * 50}</div></article>",
    "/hy/news/4": "<article>կիսվել Դիտումներ 85<div class='prose'>...</div></article>",
}


async def test_lurer_scraper():
    requested = []

    def handler(request):
        requested.append(request.url.path)
        return httpx.Response(200, text=PAGES[request.url.path])

    async def known(urls):
        return {"https://1lurer.am/hy/news/1"}

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        articles = await LurerScraper(known).scrape(client)

    assert [a.title for a in articles] == ["Լուրեր 21:00", "Նոր", "Հին"]
    assert [bool(a.content) for a in articles] == [False, True, False]
    assert "կիսվել" not in articles[1].content
    assert articles[1].published_at == "2026-12-30T11:00:00+04:00"
    assert "/hy/news/1" not in requested, "stored articles must not be downloaded again"


async def test_lurer_scraper_survives_errors():
    transport = httpx.MockTransport(lambda r: httpx.Response(500))
    async with httpx.AsyncClient(transport=transport) as client:
        assert await LurerScraper().scrape(client) == []


async def test_only_azatutyun_is_limited_to_tls12():
    def newest_tls(client, url):
        return client._transport_for_url(httpx.URL(url))._pool._ssl_context.maximum_version

    async with create_client() as client:
        assert newest_tls(client, "https://www.azatutyun.am/api/") is ssl.TLSVersion.TLSv1_2
        assert newest_tls(client, "https://hetq.am/hy/rss") is not ssl.TLSVersion.TLSv1_2


@pytest.mark.parametrize("content,title", [
    ("Правительство одобрило программу\nПодробности", "Правительство одобрило программу"),
    ("🇦🇲\nПравительство одобрило новую программу", "🇦🇲 Правительство одобрило новую программу"),
    ("Дональд Трамп:\nМы будем вести переговоры", "Дональд Трамп: Мы будем вести переговоры"),
    ("⚡️", "⚡️"),
    ("", ""),
])
def test_telegram_title_skips_short_lead_ins(content, title):
    assert _title(content) == title


async def test_teasers_get_the_text_of_their_page():
    item = (
        "<item><title>{0}</title><link>https://e.com/{0}</link>"
        "<description>Teaser &amp;#039;{0}&amp;#039;.</description></item>"
    )
    feed = '<rss version="2.0"><channel>{}</channel></rss>'.format(
        "".join(item.format(n) for n in ("article", "video", "gone", "old"))
    )
    pages = {
        "/rss": feed,
        "/article": '<main>Menu<div class="wysiwyg"><p>One\n two.</p><p>Three.</p></div></main>',
        "/video": f"<article>{'Another article. ' * 20}</article>",
    }

    def handler(request):
        text = pages.get(request.url.path)
        return httpx.Response(200 if text else 404, text=text or "")

    async def known(urls):
        return {"https://e.com/old"}

    scraper = RssScraper([("Al Jazeera", "https://e.com/rss")], known)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        contents = [a.content for a in await scraper.scrape(client)]
    assert contents == [
        "Teaser 'article'.\nOne two. Three.", "Teaser 'video'.", "Teaser 'gone'.", "Teaser 'old'.",
    ]
