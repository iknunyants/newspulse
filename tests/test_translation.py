"""Tests for translation and the language screen."""
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram.error import NetworkError

from newspulse import scheduler, translation
from newspulse.bot import languages
from newspulse.db.models import Article
from newspulse.db.repository import Repository
from newspulse.formatting import format_notification
from newspulse.llm_client import LLMError

ARMENIAN = "Նոր կամուրջ է բացվել Գյումրիում"


@pytest.fixture
async def repo(tmp_path: Path):
    r = await Repository.create(tmp_path / "test.db")
    yield r
    await r.close()


@pytest.fixture
def llm(monkeypatch):
    """Answers with "EN 1", "EN 2"... for the texts of a call."""
    def answer(prompt, **_):
        count = int(prompt.split("JSON array of ")[1].split()[0])
        return str([f"EN {i}" for i in range(1, count + 1)]).replace("'", '"')

    fake = AsyncMock(side_effect=answer)
    monkeypatch.setattr(translation, "complete", fake)
    return fake


@pytest.mark.parametrize("text,language", [
    (ARMENIAN, "hy"), ("Новый мост в Гюмри", "ru"), ("New bridge in Gyumri", "en"),
    ("NYT․ Մեշհեդում հարված է հասցվել բունկերին", "hy"), ("🇨🇳 2027!", None), ("", None),
])
def test_text_language(text, language):
    assert translation.text_language(text) == language


async def test_only_foreign_texts_are_translated_and_only_once(repo, llm):
    texts = [ARMENIAN, "New bridge", "Новый мост", "42", ARMENIAN]
    assert await translation.translate_texts(repo, texts, ["en", "ru"]) == {ARMENIAN: "EN 1"}
    assert await translation.translate_texts(repo, texts, ["en", "ru"]) == {ARMENIAN: "EN 1"}
    assert llm.await_count == 1
    assert await translation.translate_texts(repo, texts, []) == {}, "nothing chosen yet"


async def test_many_texts_are_split_into_batches(repo, llm):
    texts = [f"{ARMENIAN} {i}" for i in range(45)]
    done = await translation.translate_texts(repo, texts, ["en"])
    assert len(done) == 45 and done[texts[20]] == "EN 1"
    assert llm.await_count == 3


@pytest.mark.parametrize(
    "reply", [LLMError("HTTP 402"), "sorry", "[]", '["a", "b"]', "[3]", '[" "]']
)
async def test_failed_translation_keeps_the_original(repo, llm, reply):
    llm.side_effect = [reply]
    article = Article(1, "", "Hetq", ARMENIAN, "u", "", None, "")
    assert await translation.translate_articles(repo, [article], ["en"]) == [article]
    llm.side_effect = ['["Bridge"]']
    [again] = await translation.translate_articles(repo, [article], ["en"])
    assert again.title == "Bridge", "a failure isn't remembered"


async def test_translated_article_keeps_its_link(repo, llm):
    article = Article(1, "", "Hetq", ARMENIAN, "https://e.com/1", f"{ARMENIAN}։", None, "")
    [done] = await translation.translate_articles(repo, [article], ["en"], summaries=True)
    assert (done.title, done.summary, done.translated_from) == ("EN 1", "EN 2", "Armenian")
    assert done.url == article.url and article.title == ARMENIAN
    text = format_notification(
        done.title, done.summary, "Hetq", done.url, ["t"], translated_from=done.translated_from
    )
    assert "🌐 _Translated from Armenian_" in text


async def test_news_reaches_each_user_in_their_language(repo, llm):
    bot = MagicMock(send_message=AsyncMock(return_value=MagicMock(message_id=7)))
    article, _ = await repo.upsert_article("Hetq", ARMENIAN, "https://e.com/1", "", None)
    for telegram_id, spoken in ((1, ["en"]), (2, ["hy", "en"]), (3, None)):
        user = await repo.get_or_create_user(telegram_id)
        if spoken:
            await repo.set_user_spoken(user.id, spoken)
        await scheduler._send_notification(repo, bot, user.id, telegram_id, [], [article])
    texts = [c.kwargs["text"] for c in bot.send_message.await_args_list]
    assert "*EN 1*" in texts[0] and "Translated from Armenian" in texts[0]
    assert ARMENIAN in texts[1] and ARMENIAN in texts[2]
    assert "Translated" not in texts[1] + texts[2]


def screen(repo, language_code="de", text="/languages"):
    update = MagicMock()
    update.effective_user.id = update.callback_query.from_user.id = 1
    update.effective_user.language_code = language_code
    update.message.text = text
    update.message.reply_text = AsyncMock()
    for name in ("answer", "edit_message_text", "edit_message_reply_markup"):
        setattr(update.callback_query, name, AsyncMock())
    return update, MagicMock(bot_data={"repo": repo})


async def press(repo, data):
    update, context = screen(repo)
    update.callback_query.data = data
    await languages.language_callback(update, context)
    return update.callback_query


def checked(keyboard):
    return [b.text for row in keyboard.inline_keyboard for b in row if b.text[0] in "✅🔘"]


async def test_language_screen(repo):
    user = await repo.get_or_create_user(1)
    update, context = screen(repo)
    await languages.languages_command(update, context)
    keyboard = update.message.reply_text.await_args.kwargs["reply_markup"]
    both = ["✅ English", "✅ Հայերեն"]
    assert checked(keyboard) == [*both, "🔘 English", *both]
    assert (await repo.get_user_by_id(user.id)).spoken == [], "looking changes nothing"

    await press(repo, "lang_spoken:ru")
    await press(repo, "lang_main:ru")
    await press(repo, "lang_spoken:en")
    query = await press(repo, "lang_toggle:en")
    assert checked(query.edit_message_reply_markup.await_args.kwargs["reply_markup"]) == [
        "✅ Հայերեն", "✅ Русский", "🔘 Русский", "✅ Հայերեն"
    ]
    user = await repo.get_user_by_id(user.id)
    assert user.spoken == ["ru", "hy"] and user.languages_json == '["hy"]'

    query = await press(repo, "lang_done")
    assert "translated into: *Русский*" in query.edit_message_text.await_args.args[0]


async def test_choice_is_saved_even_if_telegram_cannot_be_reached(repo):
    user = await repo.get_or_create_user(1)
    update, context = screen(repo)
    update.callback_query.data = "lang_spoken:ru"
    update.callback_query.answer.side_effect = NetworkError("down")
    with pytest.raises(NetworkError):
        await languages.language_callback(update, context)
    assert "ru" in (await repo.get_user_by_id(user.id)).spoken


async def test_source_language_change_keeps_the_guess_for_spoken(repo):
    """Else switching on Armenian sources would mean that the user speaks Armenian."""
    user = await repo.get_or_create_user(1)
    await repo.set_user_languages(user.id, ["en", "ru"])
    await press(repo, "lang_toggle:hy")
    user = await repo.get_user_by_id(user.id)
    assert user.spoken == ["en", "ru"] and user.languages_json == '["en", "hy"]'


@pytest.mark.parametrize("data", ["lang_spoken:en", "lang_toggle:en"])
async def test_last_language_stays(repo, data):
    user = await repo.get_or_create_user(1)
    await repo.set_user_languages(user.id, ["en", "ru"])
    await repo.set_user_spoken(user.id, ["en"])
    query = await press(repo, data)
    assert query.answer.await_args.kwargs["show_alert"] is True
    user = await repo.get_user_by_id(user.id)
    assert user.spoken == ["en"] and user.languages_json == '["en", "ru"]'


async def test_new_source_language_works_with_an_own_selection(repo):
    user = await repo.get_or_create_user(1)
    await repo.set_user_languages(user.id, ["en"])
    await repo.set_user_sources(user.id, ["APA", "tg:x"])
    await press(repo, "lang_toggle:hy")
    sources = await repo.get_user_sources(user.id)
    assert sources[:2] == ["APA", "tg:x"] and "Hetq" in sources and "BBC World" not in sources


@pytest.mark.parametrize("code,topics,expected", [
    ("ru", 0, ["ru"]), ("de", 0, []), (None, 0, []), ("ru", 1, []),
])
async def test_start_takes_the_language_of_the_app_for_new_users(repo, code, topics, expected):
    user = await repo.get_or_create_user(1)
    if topics:
        await repo.add_topic(user.id, "t")
    await languages.languages_command(*screen(repo, code, "/start"))
    assert (await repo.get_user_by_id(user.id)).spoken == expected


@pytest.mark.asks_languages
async def test_existing_users_are_asked_once(repo):
    bot = MagicMock(send_message=AsyncMock(return_value=MagicMock(message_id=7)))
    for telegram_id in (1, 2, 3):
        user = await repo.get_or_create_user(telegram_id)
        if telegram_id < 3:
            await repo.add_topic(user.id, "t")
    await languages.languages_command(*screen(repo))  # user 1 found the screen already
    await scheduler._ask_languages(repo, bot)
    await scheduler._ask_languages(repo, bot)
    [call] = bot.send_message.await_args_list
    assert call.kwargs["chat_id"] == 2 and "translate" in call.kwargs["text"]
