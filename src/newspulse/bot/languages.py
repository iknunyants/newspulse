"""The screen where users choose the languages they speak and those of their sources."""
import json

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from newspulse.db.models import User
from newspulse.db.repository import Repository
from newspulse.formatting import escape_md
from newspulse.scrapers import SOURCE_LANGUAGES, SUPPORTED_LANGUAGES
from newspulse.translation import SPOKEN_LANGUAGES

SCREEN_TEXT = (
    "🌐 *Languages*\n\n"
    "🗣 *I speak* — news in any other language is translated for you\\.\n"
    "📰 *News sources in* — you get news from sources in these languages\\.\n\n"
    "To follow sources in a language you don't speak, just switch it on below\\."
)
ANNOUNCEMENT = (
    "🆕 *I can now translate news for you*\n\n"
    "So you can also follow sources in languages you don't speak\\. "
    "Nothing changes until you choose\\.\n\n"
)


def spoken_or_guess(user: User) -> list[str]:
    """The languages the user speaks, or a first guess: the ones they get news in."""
    guess = [c for c in json.loads(user.languages_json) if c in SPOKEN_LANGUAGES]
    return user.spoken or guess or ["en"]


def source_languages(user: User) -> list[str]:
    return [c for c in json.loads(user.languages_json) if c in SUPPORTED_LANGUAGES]


def language_keyboard(user: User) -> InlineKeyboardMarkup:
    spoken, sources = spoken_or_guess(user), source_languages(user)

    def header(text: str) -> list[InlineKeyboardButton]:
        return [InlineKeyboardButton(f"── {text} ──", callback_data="src_noop")]

    def toggles(names: dict[str, str], chosen: list[str], action: str):
        return [
            InlineKeyboardButton(
                f"{'✅' if code in chosen else '⬜'} {name}", callback_data=f"{action}:{code}"
            )
            for code, name in names.items()
        ]

    rows = [header("🗣 I speak"), toggles(SPOKEN_LANGUAGES, spoken, "lang_spoken")]
    if len(spoken) > 1:
        rows.append(header("Translate other news into"))
        rows.append([
            InlineKeyboardButton(
                f"{'🔘' if code == spoken[0] else '⚪'} {name}", callback_data=f"lang_main:{code}"
            )
            for code, name in SPOKEN_LANGUAGES.items()
            if code in spoken
        ])
    rows.append(header("📰 News sources in"))
    rows.append(toggles(SUPPORTED_LANGUAGES, sources, "lang_toggle"))
    rows.append([InlineKeyboardButton("Done ✓", callback_data="lang_done")])
    return InlineKeyboardMarkup(rows)


async def languages_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    repo: Repository = context.bot_data["repo"]
    user = await repo.get_or_create_user(update.effective_user.id)
    if update.message.text and update.message.text.startswith("/start") and not user.spoken:
        # A new user most likely speaks the language of their Telegram app
        code = (update.effective_user.language_code or "")[:2]
        if code in SPOKEN_LANGUAGES and not await repo.count_active_topics(user.id):
            await repo.set_user_spoken(user.id, [code])
            user = await repo.get_user_by_id(user.id)
    await repo.mark_languages_asked(user.id)
    await update.message.reply_text(
        SCREEN_TEXT, parse_mode="MarkdownV2", reply_markup=language_keyboard(user)
    )


async def language_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle the buttons of the language screen."""
    query = update.callback_query
    repo: Repository = context.bot_data["repo"]
    user = await repo.get_or_create_user(query.from_user.id)
    spoken, sources = spoken_or_guess(user), source_languages(user)
    action, _, code = query.data.partition(":")

    if action == "lang_spoken" and code in SPOKEN_LANGUAGES:
        if spoken == [code]:
            await query.answer("You must keep at least one language.", show_alert=True)
            return
        spoken = [c for c in spoken if c != code] if code in spoken else [*spoken, code]
    elif action == "lang_main" and code in spoken:
        spoken = [code, *(c for c in spoken if c != code)]
    elif action == "lang_toggle" and code in SUPPORTED_LANGUAGES:
        if sources == [code]:
            await query.answer("You must keep at least one language.", show_alert=True)
            return
        if code in sources:
            sources.remove(code)
        else:
            sources.append(code)
            await _follow_sources_in(repo, user, code)
        await repo.set_user_languages(user.id, sources)
    # What the screen shows is the user's choice from the first touch on. Saved before
    # answering, so that a failed request to Telegram doesn't lose the choice
    await repo.set_user_spoken(user.id, spoken)
    user = await repo.get_user_by_id(user.id)
    await query.answer()

    if action == "lang_done":
        await query.edit_message_text(_confirmation(user), parse_mode="MarkdownV2")
    elif query.message.reply_markup != (keyboard := language_keyboard(user)):
        await query.edit_message_reply_markup(reply_markup=keyboard)


async def _follow_sources_in(repo: Repository, user: User, code: str) -> None:
    """Add the sources in a language if the user's own selection has none of them."""
    if user.sources_json is None:
        return  # follows all sources
    selected = json.loads(user.sources_json)
    available = [s for s, language in SOURCE_LANGUAGES.items() if language == code]
    if not set(available) & set(selected):
        await repo.set_user_sources(user.id, selected + available)


def _confirmation(user: User) -> str:
    names = ", ".join(SPOKEN_LANGUAGES[c] for c in user.spoken)
    sources = ", ".join(SUPPORTED_LANGUAGES[c] for c in source_languages(user))
    return (
        f"✅ You speak: *{escape_md(names)}*\n"
        f"🌐 Other news is translated into: *{escape_md(SPOKEN_LANGUAGES[user.spoken[0]])}*\n"
        f"📰 News sources in: *{escape_md(sources)}*"
    )
