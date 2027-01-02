"""Tests for the scrape -> store -> match -> deliver pipeline with fake LLM and Telegram."""
import asyncio
import datetime
import itertools
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from telegram.error import BadRequest, Forbidden, RetryAfter, TimedOut

from newspulse import scheduler, translation
from newspulse.db.repository import Repository
from newspulse.llm_client import LLMError
from newspulse.matching import relevance
from newspulse.matching.relevance import RelevanceUnavailable
from newspulse.matching.stories import Description
from newspulse.matching.threads import Placement
from newspulse.scrapers.base import ScrapedArticle
from newspulse.scrapers.rss import RssScraper


def all_topics(article, topics):
    return {relevance.topic_key(t) for t in topics}


@pytest.fixture
async def repo(tmp_path: Path):
    r = await Repository.create(tmp_path / "test.db")
    yield r
    await r.close()


MESSAGE = MagicMock(message_id=1)


@pytest.fixture
def bot():
    """Telegram gives every message its own ID."""
    ids = itertools.count(101)
    return MagicMock(
        send_message=AsyncMock(side_effect=lambda **_: MagicMock(message_id=next(ids))),
    )


@pytest.fixture
def llm(monkeypatch):
    """Relevance check that says yes to everything; tests override side_effect.

    Every article is its own story and thread, and digests keep the order of their stories.
    """
    check = AsyncMock(side_effect=all_topics)
    monkeypatch.setattr(scheduler, "find_relevant_topics", check)
    monkeypatch.setattr(scheduler, "describe_article", AsyncMock(return_value=Description("Event")))
    monkeypatch.setattr(scheduler, "find_same_story", AsyncMock(return_value=None))
    monkeypatch.setattr(
        scheduler, "place_story", AsyncMock(return_value=Placement(None, "Thread", False))
    )
    monkeypatch.setattr(scheduler, "summarise_thread", AsyncMock())
    monkeypatch.setattr(scheduler, "improve_title", AsyncMock(side_effect=lambda title, _: title))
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
    await run(repo, bot, monkeypatch, *[scraped(f"https://e.com/{i}") for i in range(20)])
    bot.send_message.assert_not_awaited()
    assert llm.await_count <= scheduler.ANALYSES_AT_ONCE, "no new calls in this cycle"

    llm.side_effect = all_topics
    await run(repo, bot, monkeypatch)
    assert bot.send_message.await_count == 20


async def test_articles_are_read_together_but_delivered_in_order(repo, bot, llm, monkeypatch):
    await add_user(repo)
    running = most = 0

    async def check(article, topics):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.05 if article.url.endswith("/0") else 0.001)  # the first is slow
        running -= 1
        return all_topics(article, topics)

    llm.side_effect = check
    known = []
    scheduler.describe_article.side_effect = lambda article, **_: Description(article.url)
    scheduler.find_same_story.side_effect = lambda event, stories: known.append(
        [e for _, e in stories]
    )
    await run(repo, bot, monkeypatch, *[scraped(f"https://e.com/{i}") for i in range(12)])
    assert most == scheduler.ANALYSES_AT_ONCE
    urls = [f"https://e.com/{i}" for i in range(12)]
    assert known == [urls[:i] for i in range(12)], "each is compared with all before it"
    assert all(url in m["text"] for url, m in zip(urls, sent(bot)))


async def test_one_odd_answer_holds_only_its_article(repo, bot, llm, monkeypatch):
    await add_user(repo)

    def check(article, topics):
        if article.url.endswith("/1"):
            raise RelevanceUnavailable("unexpected answer", outage=False)
        return all_topics(article, topics)

    llm.side_effect = check
    await run(repo, bot, monkeypatch, *[scraped(f"https://e.com/{i}") for i in range(4)])
    assert bot.send_message.await_count == 3
    llm.side_effect = all_topics
    await run(repo, bot, monkeypatch)
    assert "e.com/1" in sent(bot)[-1]["text"] and len(sent(bot)) == 4


async def test_held_article_not_resent_to_users_already_served(repo, bot, llm, monkeypatch):
    await add_user(repo, 1)
    await add_user(repo, 2)
    bot.send_message.side_effect = [MESSAGE, TimedOut(), MESSAGE]
    await run(repo, bot, monkeypatch, scraped())
    await run(repo, bot, monkeypatch)
    assert [c.kwargs["chat_id"] for c in bot.send_message.await_args_list] == [1, 2, 2]


async def test_rate_limit_waits_and_retries(repo, bot, llm, sleep, monkeypatch):
    await add_user(repo)
    bot.send_message.side_effect = [RetryAfter(13), MESSAGE]
    await run(repo, bot, monkeypatch, scraped())
    assert bot.send_message.await_count == 2
    sleep.assert_awaited_once_with(14)


async def test_rejected_formatting_falls_back_to_plain_text(bot):
    bot.send_message.side_effect = [BadRequest("Can't parse entities"), MESSAGE]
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


async def test_each_source_of_a_story_is_a_separate_post(repo, bot, llm, monkeypatch):
    await add_user(repo, 1)
    await add_user(repo, 2, ["APA"])  # doesn't follow the source of the first article
    await repo.update_scrape_time("APA")
    scheduler.find_same_story.side_effect = lambda event, stories: (
        stories[0][0] if stories else None
    )
    await run(repo, bot, monkeypatch, scraped("https://e.com/1"),
              scraped("https://e.com/2", source="APA"))
    await run(repo, bot, monkeypatch, scraped("https://e.com/3"))
    first, apa, late = [m for m in sent(bot) if m["chat_id"] == 1]
    assert "e.com/1" in first["text"] and "e.com/2" in apa["text"] and "e.com/3" in late["text"]
    assert not first["disable_notification"] and "reply_parameters" not in first
    for repeat in (apa, late):
        assert repeat["disable_notification"], "only the first report makes a sound"
        assert repeat["reply_parameters"].message_id == 101
    [other] = [m for m in sent(bot) if m["chat_id"] == 2]
    assert "e.com/2" in other["text"], "user 2 doesn't follow BBC World"
    assert not other["disable_notification"], "for user 2 it is the first report"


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

    # A late article goes into the next digest, as a story the user knows
    await run(repo, bot, monkeypatch, scraped("https://e.com/3"))
    await scheduler.send_digests(repo, bot)
    assert "[BBC World](https://e.com/3)" in sent(bot)[1]["text"]
    [[story]] = scheduler.rank_stories.await_args.args
    assert story.told


async def test_unusable_description_still_delivers(repo, bot, llm, monkeypatch):
    await add_user(repo)
    scheduler.describe_article.return_value = Description()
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


async def test_channel_repost_is_silent_for_followers_of_both(repo, bot, llm, monkeypatch):
    await add_user(repo, 1, ["tg:a", "tg:b"])
    await add_user(repo, 2, ["tg:b"])
    text = "The same long post about Armenia in two channels"
    posts = [
        scraped(f"https://t.me/{ch}/1", f"tg:{ch}", text, content=text, content_hash="h")
        for ch in ("a", "b")
    ]
    await run(repo, bot, monkeypatch, *posts)
    messages = [(m["chat_id"], m["disable_notification"]) for m in sent(bot)]
    assert sorted(messages) == [(1, False), (1, True), (2, False)]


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

    bot.send_message.side_effect = [MESSAGE, TimedOut()]
    await scheduler.send_digests(repo, bot)
    left = len(await repo.get_digest_queue(user.id))
    assert 0 < left < 20

    bot.send_message.side_effect = None
    bot.send_message.return_value = MESSAGE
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


@pytest.fixture
def one_thread(llm):
    """All stories belong to one thread; titles that start with MAJOR are major."""
    scheduler.describe_article.side_effect = lambda article, **_: Description(article.title)

    def place(event, threads):
        return Placement(threads[0].id if threads else None, "The War", event.startswith("MAJOR"))

    scheduler.place_story.side_effect = place


def stories(*numbers, title="Story"):
    return [scraped(f"https://e.com/{n}", title=f"{title} {n}") for n in numbers]


async def make_due(repo):
    await repo._conn.execute("UPDATE thread_queue SET queued_at = datetime('now', '-61 minutes')")


def sent(bot):
    return [c.kwargs for c in bot.send_message.await_args_list]


async def test_busy_thread_is_collected_into_one_update(repo, bot, one_thread, monkeypatch):
    user, _ = await add_user(repo)
    await run(repo, bot, monkeypatch, *stories(*range(8)))
    first = sent(bot)
    assert len(first) == scheduler.THREAD_BUSY_STORIES
    assert "reply_parameters" not in first[0]
    assert [m["reply_parameters"].message_id for m in first[1:]] == [101, 102]

    await run(repo, bot, monkeypatch)
    assert len(sent(bot)) == 3, "the update isn't due yet"

    await make_due(repo)
    await run(repo, bot, monkeypatch)
    [update] = sent(bot)[3:]
    assert "The War" in update["text"] and "5 new stories" in update["text"]
    assert "Story 3" in update["text"] and "Armenia" in update["text"]
    assert update["reply_parameters"].message_id == 103

    await run(repo, bot, monkeypatch)
    assert len(sent(bot)) == 4, "an update is sent once"


async def test_major_story_skips_the_queue(repo, bot, one_thread, monkeypatch):
    await add_user(repo)
    await run(repo, bot, monkeypatch, *stories(1, 2, 3, 4))
    await run(repo, bot, monkeypatch, *stories(5, title="MAJOR"))
    assert len(sent(bot)) == 4
    assert "MAJOR 5" in sent(bot)[-1]["text"]
    assert scheduler.place_story.await_args.args[1][0].major_events == []
    await run(repo, bot, monkeypatch, *stories(6))
    assert scheduler.place_story.await_args.args[1][0].major_events == ["MAJOR 5"]


async def test_lone_queued_story_is_a_normal_notification(repo, bot, one_thread, monkeypatch):
    await add_user(repo)
    await run(repo, bot, monkeypatch, *stories(1, 2, 3, 4))
    await make_due(repo)
    await run(repo, bot, monkeypatch)
    assert "Read article" in sent(bot)[-1]["text"] and "Story 4" in sent(bot)[-1]["text"]
    scheduler.summarise_thread.assert_not_awaited()


async def test_quiet_thread_sends_stories_at_once(repo, bot, one_thread, monkeypatch):
    await add_user(repo)
    await run(repo, bot, monkeypatch, *stories(1, 2, 3))
    await repo._conn.execute("UPDATE sent_articles SET sent_at = datetime('now', '-4 hours')")
    await run(repo, bot, monkeypatch, *stories(4))
    assert len(sent(bot)) == 4


async def test_update_lists_all_sources_of_a_story(repo, bot, one_thread, monkeypatch):
    await add_user(repo)
    await repo.update_scrape_time("APA")
    await run(repo, bot, monkeypatch, *stories(1, 2, 3, 4, 5))
    head = (await repo.get_recent_stories())[-1][0]
    scheduler.find_same_story.return_value = head
    await run(repo, bot, monkeypatch, scraped("https://e.com/6", source="APA"))
    await make_due(repo)
    await run(repo, bot, monkeypatch)
    text = sent(bot)[-1]["text"]
    assert "2 new stories" in text
    assert "[BBC World](https://e.com/5) · [APA](https://e.com/6)" in text


@pytest.mark.parametrize("error,still_queued", [(TimedOut(), 2), (Forbidden("blocked"), 0)])
async def test_failed_update_is_kept_unless_blocked(
    repo, bot, one_thread, monkeypatch, error, still_queued
):
    user, _ = await add_user(repo)
    await run(repo, bot, monkeypatch, *stories(1, 2, 3, 4, 5))
    await make_due(repo)
    bot.send_message.side_effect = error
    await run(repo, bot, monkeypatch)
    queue = await repo._conn.execute_fetchall("SELECT * FROM thread_queue")
    assert len(queue) == still_queued


async def test_outage_while_placing_holds_the_article(repo, bot, llm, monkeypatch):
    await add_user(repo)
    scheduler.place_story.side_effect = LLMError("HTTP 402")
    await run(repo, bot, monkeypatch, scraped())
    bot.send_message.assert_not_awaited()
    scheduler.place_story.side_effect = None
    await run(repo, bot, monkeypatch)
    assert bot.send_message.await_count == 1


async def test_digest_shows_a_thread_once(repo, bot, one_thread, monkeypatch):
    user, _ = await add_user(repo)
    await repo.set_digest_mode(user.id, True, 0)
    await run(repo, bot, monkeypatch, *stories(*range(8)))
    bot.send_message.assert_not_awaited()
    monkeypatch.setattr(
        repo, "get_users_for_digest", AsyncMock(return_value=[await repo.get_user_by_id(user.id)])
    )
    await scheduler.send_digests(repo, bot)
    [message] = sent(bot)
    assert "The War* \\(8 stories\\)" in message["text"] and "and 3 more" in message["text"]
    assert await repo.get_digest_queue(user.id) == []


async def test_threads_are_deleted_with_their_articles(repo, bot, one_thread, monkeypatch):
    await add_user(repo)
    await run(repo, bot, monkeypatch, *stories(1, 2, 3, 4))
    await repo._conn.execute("UPDATE articles SET created_at = datetime('now', '-31 days')")
    await repo.delete_old_articles(30)
    for table in ("articles", "threads", "thread_messages", "thread_queue"):
        assert await repo._conn.execute_fetchall(f"SELECT * FROM {table}") == [], table


async def test_growing_thread_gets_a_fitting_name(repo, bot, one_thread, monkeypatch):
    await add_user(repo)
    scheduler.improve_title.side_effect = lambda title, events: f"Name for {len(events)}"
    names = []
    for n in range(1, 8):
        await run(repo, bot, monkeypatch, *stories(n))
        names.append((await repo.get_active_threads())[0].title)
    assert names == ["The War"] * 2 + ["Name for 3"] * 3 + ["Name for 6"] * 2


def same_story(monkeypatch):
    """Later articles repeat the first story."""
    scheduler.find_same_story.side_effect = lambda event, known: known[0][0] if known else None


async def test_story_from_before_messages_were_remembered(repo, bot, llm, monkeypatch):
    await add_user(repo)
    same_story(monkeypatch)
    await run(repo, bot, monkeypatch, scraped("https://e.com/1"))
    await repo._conn.execute("DELETE FROM message_stories")
    await repo._conn.execute("DELETE FROM thread_messages")
    await run(repo, bot, monkeypatch, scraped("https://e.com/2"))
    assert sent(bot)[1]["disable_notification"] and "reply_parameters" not in sent(bot)[1]


async def test_many_reports_of_one_story_are_collected(repo, bot, one_thread, monkeypatch):
    await add_user(repo)
    same_story(monkeypatch)
    await run(repo, bot, monkeypatch, *stories(*range(6)))
    assert len(sent(bot)) == 3, "the first report and two more, then they wait"
    await make_due(repo)
    await run(repo, bot, monkeypatch)
    [update] = sent(bot)[3:]
    assert all(f"e.com/{n})" in update["text"] for n in (3, 4, 5))
    assert update["disable_notification"] and update["reply_parameters"].message_id == 101

    # Reports don't delay a new story
    scheduler.find_same_story.side_effect = None
    await run(repo, bot, monkeypatch, *stories(7))
    assert "Story 7" in sent(bot)[-1]["text"] and not sent(bot)[-1]["disable_notification"]


async def test_update_tells_new_stories_from_known_ones(repo, bot, one_thread, monkeypatch):
    await add_user(repo)
    await run(repo, bot, monkeypatch, *stories(1, 2, 3))
    first, second = [s[0] for s in (await repo.get_recent_stories())][:2]
    for n, known in ((11, first), (12, second)):
        scheduler.find_same_story.return_value = known
        await run(repo, bot, monkeypatch, *stories(n))
    await make_due(repo)
    await run(repo, bot, monkeypatch)
    update = sent(bot)[-1]
    assert "_2 more reports on earlier stories_" in update["text"]
    assert update["disable_notification"]

    scheduler.find_same_story.return_value = first
    await run(repo, bot, monkeypatch, *stories(13))
    scheduler.find_same_story.return_value = None
    await run(repo, bot, monkeypatch, *stories(14))
    await make_due(repo)
    await run(repo, bot, monkeypatch)
    update = sent(bot)[-1]
    assert "_1 new story · 1 more report on earlier ones_" in update["text"]
    assert not update["disable_notification"]


async def test_show_all_has_every_story_and_late_sources(repo, bot, one_thread, monkeypatch):
    user, _ = await add_user(repo)
    await run(repo, bot, monkeypatch, *stories(*range(15)))
    await make_due(repo)
    await run(repo, bot, monkeypatch)
    update = sent(bot)[-1]
    assert "and 7 more" in update["text"]
    [[button]] = update["reply_markup"].inline_keyboard
    assert button.text == "📋 All 12 stories: The War"
    _, _, thread_id, _ = button.callback_data.split(":")

    hidden = (await repo.get_recent_stories())[-1][0]
    scheduler.find_same_story.return_value = hidden
    await run(repo, bot, monkeypatch, scraped("https://e.com/late"))
    listed = await repo.get_message_thread(user.id, 104, int(thread_id))
    assert len({a.story_id for a, _ in listed}) == 12
    assert "https://e.com/late" in {a.url for a, _ in listed}


@pytest.mark.parametrize("digest", [True, False])
async def test_updates_and_digests_are_translated(repo, bot, one_thread, monkeypatch, digest):
    async def translate(repo, texts, spoken):
        return {t: f"[{spoken[0]}] {t}" for t in texts if t}

    monkeypatch.setattr(translation, "translate_texts", translate)
    monkeypatch.setattr(translation, "text_language", lambda _: "en")
    user, _ = await add_user(repo)
    await repo.set_user_spoken(user.id, ["hy"])
    await repo.set_digest_mode(user.id, digest, 0)
    await run(repo, bot, monkeypatch, *stories(*range(9)))
    await make_due(repo)
    await run(repo, bot, monkeypatch)
    if digest:
        due = [await repo.get_user_by_id(user.id)]
        monkeypatch.setattr(repo, "get_users_for_digest", AsyncMock(return_value=due))
        await scheduler.send_digests(repo, bot)
    message = sent(bot)[-1]
    assert r"\[hy\] The War" in message["text"]
    assert message["text"].count(r"• \[hy\] Story") == 5
    assert scheduler.summarise_thread.await_args.args[1] == "Armenian"


ARMENIAN = "Նոր կամուրջ է բացվել Գյումրիում"


@pytest.mark.parametrize("readers,translate_to,original", [
    ([["en", "ru"]], ["en"], False),
    ([["hy"], ["en"]], ["en"], True),
    ([["ru"], ["en"]], ["en", "ru"], False),
    ([None], [], True),
])
async def test_articles_are_described_in_the_languages_of_their_readers(
    repo, bot, llm, monkeypatch, readers, translate_to, original
):
    """...so that nothing has to be translated afterwards."""
    translate = AsyncMock(side_effect=AssertionError("translated separately"))
    monkeypatch.setattr(translation, "complete", translate)
    for n, spoken in enumerate(readers, 1):
        user, _ = await add_user(repo, n)
        if spoken:
            await repo.set_user_spoken(user.id, spoken)
    texts = {code: (f"{t} title", f"{t} text.") for code, t in (("en", "Bridge"), ("ru", "Мост"))}
    translations = {code: texts[code] for code in translate_to}
    summary = f"{ARMENIAN}։" if original else texts[translate_to[0]][1]
    scheduler.describe_article.return_value = Description("Event", summary, translations)

    await run(repo, bot, monkeypatch, scraped(title=ARMENIAN, content=f"{ARMENIAN}։ " * 9))
    assert scheduler.describe_article.await_args.kwargs == {
        "translate_to": translate_to, "original": original
    }
    for message, spoken in zip(sent(bot), readers):
        if spoken and spoken[0] != "hy":
            title, text = texts[spoken[0]]
            assert title in message["text"] and text.replace(".", "\\.") in message["text"]
            assert "Translated from Armenian" in message["text"]
        else:
            assert message["text"].count(ARMENIAN) == 2 and "Translated" not in message["text"]
    translate.assert_not_awaited()
