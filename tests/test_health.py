"""Tests for failure alerts."""
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from newspulse import scheduler
from newspulse.db.repository import Repository
from newspulse.health import HealthMonitor
from newspulse.llm_client import LLMError, Usage
from newspulse.matching.relevance import RelevanceUnavailable
from newspulse.scrapers.base import ScrapedArticle


async def flush(health, ok=True) -> str | None:
    send = AsyncMock(return_value=ok)
    await health.flush(send)
    return send.await_args.args[0] if send.await_count else None


async def test_alerts_once_at_threshold_and_on_recovery():
    h = HealthMonitor()
    h.fail("X", "boom", threshold=2)
    assert await flush(h) is None
    h.fail("X", "boom", threshold=2)
    message = await flush(h)
    assert "X" in message and "boom" in message
    h.fail("X", "boom", threshold=2)
    assert await flush(h) is None
    h.ok("X")
    assert "working again" in await flush(h)
    h.ok("X")
    assert await flush(h) is None


async def test_short_failure_is_silent():
    h = HealthMonitor()
    h.fail("X", threshold=2)
    h.ok("X")
    h.fail("X", threshold=2)
    assert await flush(h) is None


async def test_alert_is_kept_if_sending_fails():
    h = HealthMonitor()
    h.fail("X")
    await flush(h, ok=False)
    assert "X" in await flush(h)


@pytest.fixture
async def env(tmp_path: Path, monkeypatch):
    """(repo, bot, fake scraper) with one user, one topic and an admin."""
    repo = await Repository.create(tmp_path / "test.db")
    user = await repo.get_or_create_user(1)
    await repo.add_topic(user.id, "Armenia")
    await repo.update_scrape_time("BBC World")
    scraper = MagicMock(scrape=AsyncMock(return_value=[]))
    monkeypatch.setattr(scheduler, "get_all_scrapers", AsyncMock(return_value=[scraper]))
    monkeypatch.setattr(
        scheduler, "get_all_source_names_with_channels", AsyncMock(return_value=["BBC World"])
    )
    monkeypatch.setattr(scheduler.settings, "admin_telegram_id", 99)
    yield repo, MagicMock(send_message=AsyncMock()), scraper
    await repo.close()


def alerts(bot):
    return [
        c.kwargs["text"] for c in bot.send_message.await_args_list if c.kwargs["chat_id"] == 99
    ]


def article(n=1):
    return ScrapedArticle("BBC World", "Armenia", f"https://e.com/{n}", "", None)


async def test_silent_source_is_reported_once(env):
    repo, bot, scraper = env
    health = HealthMonitor()
    for _ in range(scheduler.SOURCE_ALERT_CYCLES - 1):
        await scheduler.scrape_and_notify(repo, bot, health)
    assert alerts(bot) == []
    for _ in range(3):
        await scheduler.scrape_and_notify(repo, bot, health)
    assert len(alerts(bot)) == 1 and "BBC World" in alerts(bot)[0]


async def test_llm_outage_is_reported(env, monkeypatch):
    repo, bot, scraper = env
    scraper.scrape.return_value = [article()]
    monkeypatch.setattr(
        scheduler, "find_relevant_topics",
        AsyncMock(side_effect=RelevanceUnavailable("HTTP 402: no credits", outage=True)),
    )
    health = HealthMonitor()
    for _ in range(scheduler.LLM_ALERT_CYCLES + 1):
        await scheduler.scrape_and_notify(repo, bot, health)
    assert len(alerts(bot)) == 1 and "402" in alerts(bot)[0]


async def test_crash_is_reported_and_does_not_escape(env, monkeypatch):
    repo, bot, _ = env
    monkeypatch.setattr(scheduler, "get_all_scrapers", AsyncMock(side_effect=OSError("disk full")))
    await scheduler.scrape_and_notify(repo, bot, HealthMonitor())
    assert "disk full" in alerts(bot)[0]


async def test_without_admin_nothing_is_sent(env, monkeypatch):
    repo, bot, _ = env
    monkeypatch.setattr(scheduler.settings, "admin_telegram_id", None)
    monkeypatch.setattr(scheduler, "get_all_scrapers", AsyncMock(side_effect=OSError("x")))
    await scheduler.scrape_and_notify(repo, bot, HealthMonitor())
    bot.send_message.assert_not_awaited()


async def test_low_credit_is_reported_once_with_the_costs(env, monkeypatch):
    repo, bot, _ = env
    health = HealthMonitor()
    credit = AsyncMock(return_value=2.1)
    monkeypatch.setattr(scheduler, "remaining_credit", credit)
    await repo.add_llm_usage({("relevance", "x"): Usage(1, 1, 1, 0.1)})
    for _ in range(2):  # added up
        await repo.add_llm_usage({("thread", "x"): Usage(1, 1, 1, 0.15)})
    await scheduler.check_llm_credit(repo, health)
    await scheduler.scrape_and_notify(repo, bot, health)
    assert alerts(bot) == [], "enough for five days"

    credit.return_value = 1.2
    for _ in range(3):
        await scheduler.check_llm_credit(repo, health)
        await scheduler.scrape_and_notify(repo, bot, health)
    [text] = alerts(bot)
    assert "1\\.20 left, enough for about 3 days" in text
    assert text.index("thread: $0\\.30") < text.index("relevance: $0\\.10")

    credit.side_effect = LLMError("down")  # unknown isn't good news
    await scheduler.check_llm_credit(repo, health)
    credit.side_effect = None
    credit.return_value = 20
    await scheduler.check_llm_credit(repo, health)
    await scheduler.scrape_and_notify(repo, bot, health)
    assert len(alerts(bot)) == 2 and "fine again" in alerts(bot)[1]


async def test_daily_costs_are_averaged_over_the_days_with_data(env):
    repo, *_ = env
    for day, cost in ((0, 1.0), (1, 2.0), (3, 3.0), (30, 99.0)):
        await repo._conn.execute(
            "INSERT INTO llm_usage VALUES (date('now', ?), 'x', 'm', 1, 1, 1, ?)",
            (f"-{day} days", cost),
        )
    assert await repo.get_daily_llm_costs() == {"x": 1.5}
