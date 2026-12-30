"""Tests for bot handlers."""
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from newspulse.bot import handlers
from newspulse.db.repository import Repository


@pytest.fixture
async def repo(tmp_path: Path):
    r = await Repository.create(tmp_path / "test.db")
    yield r
    await r.close()


async def test_own_channel_label_is_escaped_once(repo):
    user = await repo.get_or_create_user(1)
    await repo.add_telegram_channel("foo", "Foo", user.id)
    update = MagicMock()
    update.effective_user.id = 1
    update.message.reply_text = AsyncMock()
    await handlers.list_channels(update, MagicMock(bot_data={"repo": repo}))
    text = update.message.reply_text.await_args.args[0]
    assert r"\(yours\)" in text
    assert r"\\" not in text


@pytest.mark.parametrize("queued", [True, False])
async def test_digest_off_message_mentions_waiting_articles(repo, queued):
    user = await repo.get_or_create_user(1)
    if queued:
        topic = await repo.add_topic(user.id, "t", [])
        article, _ = await repo.upsert_article("BBC World", "t", "u", "", None)
        await repo.queue_digest_article(user.id, article.id, topic.id)
    update = MagicMock()
    update.callback_query.from_user.id = 1
    update.callback_query.answer = AsyncMock()
    update.callback_query.edit_message_text = AsyncMock()
    await handlers.digest_done_callback(update, MagicMock(bot_data={"repo": repo}))
    text = update.callback_query.edit_message_text.await_args.args[0]
    assert ("last digest" in text) is queued
