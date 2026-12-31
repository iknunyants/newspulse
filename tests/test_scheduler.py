"""Tests for the scrape -> store -> match -> deliver pipeline with fake LLM and Telegram."""
import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from telegram.error import BadRequest, Forbidden, RetryAfter, TimedOut

from newspulse import scheduler
from newspulse.db.repository import Repository
from newspulse.llm_client import LLMError
from newspulse.matching import relevance
from newspulse.matching.relevance import RelevanceUnavailable
from newspulse.scrapers.base import ScrapedArticle
from newspulse.scrapers.rss import RssScraper


def all_topics(article, topic_texts):
    return {relevance.topic_key(t) for t in topic_texts}


@pytest.fixture
async def repo(tmp_path: Path):
    r = await Repository.create(tmp_path / "test.db")
    yield r
    await r.close()


@pytest.fixture
def bot():
    return MagicMock(send_message=AsyncMock())


@pytest.fixture
def llm(monkeypatch):
    """Relevance check that says yes to everything; tests override side_effect.

    Every article is its own story, and digests keep the order of their stories.
    """
    check = AsyncMock(side_effect=all_topics)
    monkeypatch.setattr(scheduler, "find_relevant_topics", check)
    monkeypatch.setattr(scheduler, "describe_article", AsyncMock(return_value=("Event", "")))
    monkeypatch.setattr(scheduler, "find_same_story", AsyncMock(return_value=None))
    monkeypatch.setattr(scheduler, "rank_stories", AsyncMock(side_effect=lambda s: s))
    return check


@pytest.fixture
def sleep(monkeypatch):
    s = AsyncMock()
    monkeypatch.setattr(scheduler.asyncio, "sleep", s)
    return s


def scraped(url="https://e.com/1", source="BBC World", title="Armenia news", age_hours=1, **kw):
    published = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=age_hours)
    return ScrapedArticle(
        source=source, title=title, url=url, summary=kw.pop("summary", ""),
        published_at=kw.pop("published_at", published.isoformat()), **kw,
    )


async def run(repo, bot, monkeypatch, *articles):
    fake = MagicMock(scrape=AsyncMock(return_value=list(articles)))
    monkeypatch.setattr(scheduler, "get_all_scrapers", AsyncMock(return_value=[fake]))
    await scheduler.scrape_and_notify(repo, bot)


async def add_user(repo, telegram_id=1, sources=None):
    user = await repo.get_or_create_user(telegram_id)
    topic = await repo.add_topic(user.id, "Armenia")
    if sources:
        await repo.set_user_sources(user.id, sources)
    for source in ("BBC World", "tg:a", "tg:b"):
        await repo.update_scrape_time(source)
    return user, topic


async def test_relevant_article_sent_once(repo, bot, llm, monkeypatch):
    await add_user(repo)
    await run(repo, bot, monkeypatch, scraped())
    await run(repo, bot, monkeypatch, scraped())
    assert bot.send_message.await_count == 1


async def test_irrelevant_article_not_sent_or_rechecked(repo, bot, llm, monkeypatch):
    await add_user(repo)
    llm.side_effect = lambda article, topics: set()
    await run(repo, bot, monkeypatch, scraped())
    await run(repo, bot, monkeypatch, scraped())
    bot.send_message.assert_not_awaited()
    assert llm.await_count == 1


async def test_outage_holds_articles_then_delivers(repo, bot, llm, monkeypatch):
    await add_user(repo)
    llm.side_effect = RelevanceUnavailable("402", outage=True)
    await run(repo, bot, monkeypatch, scraped("https://e.com/1"), scraped("https://e.com/2"))
    bot.send_message.assert_not_awaited()
    assert llm.await_count == 1, "should stop calling the API for the rest of the cycle"

    llm.side_effect = all_topics
    await run(repo, bot, monkeypatch)
    assert bot.send_message.await_count == 2


async def test_held_article_not_resent_to_users_already_served(repo, bot, llm, monkeypatch):
    await add_user(repo, 1)
    await add_user(repo, 2)
    bot.send_message.side_effect = [None, TimedOut(), None]
    await run(repo, bot, monkeypatch, scraped())
    await run(repo, bot, monkeypatch)
    assert [c.kwargs["chat_id"] for c in bot.send_message.await_args_list] == [1, 2, 2]


async def test_rate_limit_waits_and_retries(repo, bot, llm, sleep, monkeypatch):
    await add_user(repo)
    bot.send_message.side_effect = [RetryAfter(13), None]
    await run(repo, bot, monkeypatch, scraped())
    assert bot.send_message.await_count == 2
    sleep.assert_awaited_once_with(14)


async def test_rejected_formatting_falls_back_to_plain_text(bot):
    bot.send_message.side_effect = [BadRequest("Can't parse entities"), None]
    result = await scheduler._send(bot, 1, "Hello\\.")
    assert result is scheduler.SendResult.SENT
    last = bot.send_message.await_args.kwargs
    assert last["parse_mode"] is None
    assert last["text"] == "Hello."


async def test_blocked_user_topics_return_on_start(repo, bot, llm, monkeypatch):
    user, _ = await add_user(repo)
    bot.send_message.side_effect = Forbidden("blocked")
    await run(repo, bot, monkeypatch, scraped())
    assert await repo.count_active_topics(user.id) == 0
    assert await repo.reactivate_topics(user.id) == 1


async def test_one_call_covers_all_users_and_routes_by_topic(repo, bot, llm, monkeypatch):
    for telegram_id, topic in ((1, "Armenia"), (2, "armenia "), (3, "Aviation")):
        user = await repo.get_or_create_user(telegram_id)
        await repo.add_topic(user.id, topic)
    await repo.update_scrape_time("BBC World")
    llm.side_effect = lambda article, topics: {"armenia"}
    await run(repo, bot, monkeypatch, scraped())
    assert llm.await_count == 1
    assert [c.kwargs["chat_id"] for c in bot.send_message.await_args_list] == [1, 2]


async def test_same_story_is_sent_once_per_user(repo, bot, llm, monkeypatch):
    await add_user(repo, 1)
    await add_user(repo, 2, ["APA"])  # doesn't follow the source of the first article
    await repo.update_scrape_time("APA")
    scheduler.find_same_story.side_effect = lambda event, stories: (
        stories[0][0] if stories else None
    )
    await run(repo, bot, monkeypatch, scraped("https://e.com/1"),
              scraped("https://e.com/2", source="APA"))
    await run(repo, bot, monkeypatch, scraped("https://e.com/3"))
    sent = [(c.kwargs["chat_id"], c.kwargs["text"]) for c in bot.send_message.await_args_list]
    assert [chat_id for chat_id, _ in sent] == [1, 2]
    assert "BBC World" in sent[0][1] and "APA" in sent[1][1]


async def test_digest_lists_a_story_once_with_all_sources(repo, bot, llm, monkeypatch):
    user, _ = await add_user(repo)
    await repo.update_scrape_time("APA")
    await repo.set_digest_mode(user.id, True, 0)
    scheduler.find_same_story.side_effect = lambda event, stories: (
        stories[0][0] if stories else None
    )
    await run(repo, bot, monkeypatch, scraped("https://e.com/1"),
              scraped("https://e.com/2", source="APA"))
    monkeypatch.setattr(
        repo, "get_users_for_digest", AsyncMock(return_value=[await repo.get_user_by_id(user.id)])
    )
    await scheduler.send_digests(repo, bot)
    assert bot.send_message.await_count == 1
    text = bot.send_message.await_args.kwargs["text"]
    assert "[BBC World](https://e.com/1) · [APA](https://e.com/2)" in text
    assert "2\\." not in text

    # The story was in a digest already, so a late article about it isn't queued again
    await run(repo, bot, monkeypatch, scraped("https://e.com/3"))
    assert await repo.get_digest_queue(user.id) == []


async def test_unusable_description_still_delivers(repo, bot, llm, monkeypatch):
    await add_user(repo)
    scheduler.describe_article.return_value = ("", "")
    await run(repo, bot, monkeypatch, scraped())
    assert bot.send_message.await_count == 1
    scheduler.find_same_story.assert_not_awaited()


async def test_outage_while_grouping_holds_the_article(repo, bot, llm, monkeypatch):
    await add_user(repo)
    scheduler.find_same_story.side_effect = LLMError("HTTP 402")
    await run(repo, bot, monkeypatch, scraped())
    bot.send_message.assert_not_awaited()
    scheduler.find_same_story.side_effect = None
    await run(repo, bot, monkeypatch)
    assert bot.send_message.await_count == 1


@pytest.mark.parametrize("gap_hours,article,expected", [
    (240, {"age_hours": 48}, 0),
    (240, {"age_hours": 2}, 1),
    (240, {"published_at": "Երեկ,  17:27"}, 0),
    (0, {"published_at": "Երեկ,  17:27"}, 1),
    (0, {"published_at": "Wed, 01 Jan 2020 10:00:00 +0400"}, 0),
])
async def test_old_news_not_announced(repo, bot, llm, monkeypatch, gap_hours, article, expected):
    await add_user(repo)
    await repo._conn.execute(
        "UPDATE scrape_log SET last_scraped_at = datetime('now', ?)", (f"-{gap_hours} hours",)
    )
    await run(repo, bot, monkeypatch, scraped(**article))
    assert bot.send_message.await_count == expected


async def test_channel_repost_sent_once_only_to_followers_of_both(repo, bot, llm, monkeypatch):
    await add_user(repo, 1, ["tg:a", "tg:b"])
    await add_user(repo, 2, ["tg:b"])
    text = "The same long post about Armenia in two channels"
    posts = [
        scraped(f"https://t.me/{ch}/1", f"tg:{ch}", text, content=text, content_hash="h")
        for ch in ("a", "b")
    ]
    await run(repo, bot, monkeypatch, *posts)
    assert sorted(c.kwargs["chat_id"] for c in bot.send_message.await_args_list) == [1, 2]


async def test_forward_all_works_in_outage_without_duplicate(repo, bot, llm, monkeypatch):
    user, _ = await add_user(repo, 1, ["tg:a"])
    channel = await repo.add_telegram_channel("a", "A", user.id)
    await repo.set_user_channel_mode(user.id, channel, "forward_all")
    llm.side_effect = RelevanceUnavailable("402", outage=True)
    await run(repo, bot, monkeypatch, scraped(source="tg:a", title="A long channel post about it"
                                              " all", summary="more text"))
    llm.side_effect = all_topics
    await run(repo, bot, monkeypatch)
    assert bot.send_message.await_count == 1


async def test_digest_keeps_only_undelivered_articles(repo, bot, llm, monkeypatch):
    user, _ = await add_user(repo)
    hour = datetime.datetime.now(datetime.timezone.utc).hour
    real = repo.get_users_for_digest  # pin the hour so the test can't straddle two
    monkeypatch.setattr(repo, "get_users_for_digest", lambda _: real(hour))
    await repo.set_digest_mode(user.id, True, hour)
    await run(repo, bot, monkeypatch, *[
        scraped(f"https://e.com/{i}", content="Armenia " * 60) for i in range(20)
    ])
    bot.send_message.assert_not_awaited()
    assert len(await repo.get_digest_queue(user.id)) == 20

    bot.send_message.side_effect = [None, TimedOut()]
    await scheduler.send_digests(repo, bot)
    left = len(await repo.get_digest_queue(user.id))
    assert 0 < left < 20

    bot.send_message.side_effect = None
    await scheduler.send_digests(repo, bot)
    assert await repo.get_digest_queue(user.id) == []


async def test_rss_does_not_redownload_known_articles(repo):
    feed = (
        '<rss version="2.0"><channel>'
        "<item><title>Old</title><link>https://e.com/old</link></item>"
        "<item><title>New</title><link>https://e.com/new</link></item>"
        "</channel></rss>"
    )
    requested = []

    def handler(request):
        requested.append(request.url.path)
        return httpx.Response(200, text=feed if request.url.path == "/rss" else "<p>x</p>")

    await repo.upsert_article("X", "Old", "https://e.com/old", "", None)
    scraper = RssScraper([("X", "https://e.com/rss")], repo.get_known_urls)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert len(await scraper.scrape(client)) == 2
    assert requested == ["/rss", "/new"]


async def test_digest_turned_off_sends_the_rest_once(repo, bot, llm, monkeypatch):
    user, _ = await add_user(repo)
    other_hour = (datetime.datetime.now(datetime.timezone.utc).hour + 5) % 24
    await repo.set_digest_mode(user.id, True, other_hour)
    await run(repo, bot, monkeypatch, scraped())
    await scheduler.send_digests(repo, bot)
    bot.send_message.assert_not_awaited()

    await repo.set_digest_mode(user.id, False, other_hour)
    await scheduler.send_digests(repo, bot)
    await scheduler.send_digests(repo, bot)
    assert bot.send_message.await_count == 1


async def test_blocked_user_digest_is_not_retried(repo, bot, llm, monkeypatch):
    user, _ = await add_user(repo)
    await repo.set_digest_mode(user.id, True, 0)
    await run(repo, bot, monkeypatch, scraped())
    await repo.set_digest_mode(user.id, False, 0)
    bot.send_message.side_effect = Forbidden("blocked")
    await scheduler.send_digests(repo, bot)
    await scheduler.send_digests(repo, bot)
    assert bot.send_message.await_count == 1
