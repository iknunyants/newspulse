"""Tests for bot handlers."""
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from newspulse.bot import handlers
from newspulse.db.models import SentMessage
from newspulse.db.repository import Repository
from newspulse.llm_client import LLMError
from newspulse.matching.topics import TopicPreview, TopicProposal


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
        topic = await repo.add_topic(user.id, "t")
        article, _ = await repo.upsert_article("BBC World", "t", "u", "", None)
        await repo.queue_digest_article(user.id, article.id, topic.id)
    update = MagicMock()
    update.callback_query.from_user.id = 1
    update.callback_query.answer = AsyncMock()
    update.callback_query.edit_message_text = AsyncMock()
    await handlers.digest_done_callback(update, MagicMock(bot_data={"repo": repo}))
    text = update.callback_query.edit_message_text.await_args.args[0]
    assert ("last digest" in text) is queued


class Chat:
    """One user talking to the handlers; background tasks run when waited for."""

    def __init__(self, repo):
        self.tasks = []
        self.message = MagicMock(message_id=50, chat_id=1, edit_text=AsyncMock())
        self.context = MagicMock(bot_data={"repo": repo}, user_data={}, args=[])
        self.context.bot.send_message = AsyncMock(return_value=self.message)
        self.context.application.create_task = self.tasks.append
        self.query = MagicMock(
            message=self.message, answer=AsyncMock(), edit_message_text=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
        )
        self.query.from_user.id = 1

    async def type(self, text, handler=handlers.add_topic_receive):
        update = MagicMock()
        update.effective_user.id = update.effective_chat.id = 1
        update.message.text = text
        update.message.reply_text = AsyncMock()
        await handler(update, self.context)
        while self.tasks:
            await self.tasks.pop()

    async def press(self, data, handler=handlers.topic_draft_callback):
        self.query.data = data
        await handler(MagicMock(callback_query=self.query), self.context)

    @property
    def shown(self):
        return self.message.edit_text.await_args.args[0]


@pytest.fixture
def suggest(monkeypatch):
    propose = AsyncMock(return_value=TopicProposal("AI in Armenia", "Start-ups.", "Tech", ["Ai"]))
    monkeypatch.setattr(handlers, "propose_topic", propose)
    preview = AsyncMock(return_value=TopicPreview([], 0, True))
    monkeypatch.setattr(handlers, "preview_topic", preview)
    return propose


async def topics_of(repo):
    user = await repo.get_or_create_user(1)
    return [(t.topic_text, t.scope) for t in await repo.get_active_topics(user.id)]


@pytest.mark.parametrize("button,expected", [
    ("topic:add", [("AI in Armenia", "Start-ups.")]),
    ("topic:typed", [("ai in armenia", "")]),
    ("topic:cancel", []),
])
async def test_suggested_topic(repo, suggest, button, expected):
    chat = Chat(repo)
    await chat.type("ai in armenia")
    assert "*AI in Armenia*\nStart\\-ups\\." in chat.shown
    assert "already follow *Tech*" in chat.shown and "includes *Ai*" in chat.shown
    assert "No matching news in the last 2 days" in chat.shown
    assert await topics_of(repo) == [], "nothing is added before the user decides"
    await chat.press(button)
    assert await topics_of(repo) == expected
    await chat.press(button)
    assert "expired" in chat.query.edit_message_text.await_args.args[0]
    assert await topics_of(repo) == expected


async def test_preview_shows_news_from_the_users_sources(repo, suggest):
    user = await repo.get_or_create_user(1)
    await repo.set_user_sources(user.id, ["APA", "tg:mine"])
    for i, source in enumerate(["APA", "BBC World", "tg:mine", "tg:other", "APA"]):
        a, _ = await repo.upsert_article(source, f"T{i}", f"https://e.com/{i}", "", None)
        if source == "APA":
            await repo.set_article_story(a.id, 1, "Same.")
    handlers.preview_topic.side_effect = lambda topic, news: TopicPreview(news, 12, False)
    chat = Chat(repo)
    await chat.type("x")
    assert "about 12 stories" in chat.shown
    assert "• T4 — [APA](https://e.com/4)\n• T2 — [@mine](https://e.com/2)" in chat.shown
    assert "T0" not in chat.shown and "BBC" not in chat.shown and "other" not in chat.shown


async def test_change_a_suggestion(repo, suggest):
    chat = Chat(repo)
    await chat.type("ai in armenia")
    first = suggest.return_value
    await chat.press("topic:change")
    suggest.return_value = TopicProposal("AI deals", "Only deals.")
    await chat.type("only deals", handlers.free_text_handler)
    assert suggest.await_args.args[0] == "ai in armenia"
    assert suggest.await_args.args[2:] == (first, "only deals")
    await chat.press("topic:add")
    assert await topics_of(repo) == [("AI deals", "Only deals.")]


@pytest.mark.parametrize("reason", ["outage", "limit"])
async def test_topic_can_be_added_without_suggestion(repo, suggest, monkeypatch, reason):
    if reason == "outage":
        suggest.side_effect = LLMError("HTTP 402")
    else:
        monkeypatch.setattr(handlers, "SUGGESTIONS_PER_DAY", 0)
    chat = Chat(repo)
    await chat.type("Armenia!")
    assert "Add *Armenia\\!* as you typed it" in chat.shown
    await chat.press("topic:typed")
    assert await topics_of(repo) == [("Armenia!", "")]


async def test_preview_failure_keeps_the_suggestion(repo, suggest):
    handlers.preview_topic.side_effect = LLMError("HTTP 402")
    chat = Chat(repo)
    await chat.type("x")
    assert "AI in Armenia" in chat.shown and "Looking" not in chat.shown


async def test_topic_limit(repo, suggest, monkeypatch):
    monkeypatch.setattr(handlers.settings, "max_topics_per_user", 1)
    chat = Chat(repo)
    await chat.type("a")
    user = await repo.get_or_create_user(1)
    await repo.add_topic(user.id, "b")
    await chat.press("topic:add")
    assert await topics_of(repo) == [("b", "")]
    suggest.reset_mock()
    await chat.type("c")
    suggest.assert_not_awaited()


async def test_show_all_pages(repo):
    user = await repo.get_or_create_user(1)
    topic = await repo.add_topic(user.id, "t")
    thread = await repo.create_thread("The War")
    pairs = []
    for i in range(12):
        a, _ = await repo.upsert_article("APA", f"Title {i}", f"https://e.com/{i}", "", None)
        await repo.set_article_story(a.id, a.id, "E", thread)
        await repo.mark_article_sent(a.id, topic.id)
        pairs.append((a.id, thread))
    await repo.save_message(user.id, SentMessage(50, "text", None), pairs[::-1])

    chat = Chat(repo)
    chat.message.reply_text = AsyncMock()
    await chat.press(f"all:0:{thread}:0", handlers.show_all_callback)
    call = chat.message.reply_text.await_args
    assert "The War" in call.args[0] and "1\\. Title 11" in call.args[0], "in the message's order"
    [[button]] = call.kwargs["reply_markup"].inline_keyboard
    assert button.callback_data == f"all:50:{thread}:1"

    chat.message.message_id = 51  # the list is a message of its own
    await chat.press(button.callback_data, handlers.show_all_callback)
    text = chat.query.edit_message_text.await_args.args[0]
    assert "12\\. Title 0" in text and "page 2 of 2" in text

    await chat.press("all:99:1:0", handlers.show_all_callback)
    assert "no longer" in chat.query.answer.await_args.args[0]
