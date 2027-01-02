import asyncio
import datetime
import json
import logging
import re
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from enum import Enum

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, ReplyParameters
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError

from newspulse.bot.languages import ANNOUNCEMENT, SCREEN_TEXT, language_keyboard
from newspulse.config import settings
from newspulse.db.models import Article, SentMessage, Topic, User
from newspulse.db.repository import Repository
from newspulse.digest import (
    DigestEntry,
    DigestStory,
    DigestThread,
    group_stories,
    group_threads,
    rank_stories,
    summarise_thread,
)
from newspulse.formatting import (
    DIGEST_TOP_STORIES,
    MAX_MESSAGE_LENGTH,
    READ_ARTICLE,
    THREAD_HEADLINES,
    add_source,
    escape_md,
    format_digest_chunks,
    format_notification,
    format_thread_update,
    hides_something,
    source_name,
    visible_length,
)
from newspulse.health import HealthMonitor
from newspulse.llm_client import LLMError
from newspulse.matching.relevance import (
    RelevanceUnavailable,
    find_relevant_topics,
    topic_key,
)
from newspulse.matching.stories import describe_article, find_same_story
from newspulse.matching.threads import RENAME_AT, improve_title, place_story
from newspulse.scrapers import follows_source, get_all_source_names_with_channels
from newspulse.scrapers.base import create_client
from newspulse.scrapers.web import get_all_scrapers
from newspulse.translation import ENGLISH_NAMES, translate_articles, translate_titles

logger = logging.getLogger(__name__)


# Articles published longer ago than this are stored but not announced, so a feed
# coming back after downtime doesn't flood users with old news.
MAX_NEWS_AGE = datetime.timedelta(hours=24)
# After a gap this long, articles whose date can't be parsed are treated as old too.
LONG_SCRAPE_GAP = datetime.timedelta(hours=6)


# Once a user got this many stories of a thread within these hours, the thread counts as
# busy: its further stories are collected into updates, except major ones.
THREAD_BUSY_STORIES = 3
THREAD_BUSY_HOURS = 3


def _cycles(duration: datetime.timedelta) -> int:
    return max(1, round(duration / datetime.timedelta(minutes=settings.scrape_interval_minutes)))


# Cycles in a row without articles before a source counts as broken. Single failures
# are common and usually fix themselves.
SOURCE_ALERT_CYCLES = _cycles(datetime.timedelta(hours=3))
LLM_ALERT_CYCLES = _cycles(datetime.timedelta(minutes=30))


class SendResult(Enum):
    SENT = "sent"
    BLOCKED = "blocked"  # user blocked the bot
    FAILED = "failed"  # temporary problem, worth retrying later


async def _send(bot: Bot, telegram_id: int, text: str, **kwargs) -> SendResult:
    return (await _send_message(bot, telegram_id, text, **kwargs))[0]


async def _send_message(
    bot: Bot, telegram_id: int, text: str, reply_to: int | None = None, **kwargs
) -> tuple[SendResult, int | None]:
    """Send a MarkdownV2 message, waiting out rate limits. Also returns its Telegram ID."""
    if reply_to is not None:
        kwargs["reply_parameters"] = ReplyParameters(reply_to, allow_sending_without_reply=True)
    parse_mode: str | None = "MarkdownV2"
    for _ in range(4):
        try:
            message = await bot.send_message(
                chat_id=telegram_id, text=text, parse_mode=parse_mode, **kwargs
            )
            return SendResult.SENT, message.message_id
        except RetryAfter as e:
            wait = e.retry_after
            if isinstance(wait, datetime.timedelta):
                wait = wait.total_seconds()
            if wait > 120:
                logger.error("Rate limited for %ds sending to %d.", wait, telegram_id)
                return SendResult.FAILED, None
            await asyncio.sleep(wait + 1)
        except Forbidden:
            logger.warning("User %d blocked the bot.", telegram_id)
            return SendResult.BLOCKED, None
        except BadRequest as e:
            logger.error("Telegram rejected a message to %d: %s", telegram_id, e)
            if parse_mode is None:
                # Retrying can't help; treat as done so it doesn't block the queue
                return SendResult.SENT, None
            parse_mode = None
            text = re.sub(r"\\(.)", r"\1", text)
        except TelegramError as e:
            logger.error("Failed to send message to %d: %s", telegram_id, e)
            return SendResult.FAILED, None
    return SendResult.FAILED, None


async def _edit_message(
    bot: Bot, telegram_id: int, message_id: int, text: str, **kwargs
) -> SendResult:
    """Change a sent message. Telegram doesn't notify the user about it."""
    for _ in range(4):
        try:
            await bot.edit_message_text(
                chat_id=telegram_id, message_id=message_id, text=text,
                parse_mode="MarkdownV2", **kwargs,
            )
            return SendResult.SENT
        except RetryAfter as e:
            wait = e.retry_after
            if isinstance(wait, datetime.timedelta):
                wait = wait.total_seconds()
            if wait > 120:
                return SendResult.FAILED
            await asyncio.sleep(wait + 1)
        except Forbidden:
            return SendResult.BLOCKED
        except BadRequest as e:
            # Usually the user deleted the message; retrying can't help
            logger.warning("Could not edit message %d of %d: %s", message_id, telegram_id, e)
            return SendResult.SENT
        except TelegramError as e:
            logger.error("Failed to edit message %d of %d: %s", message_id, telegram_id, e)
            return SendResult.FAILED
    return SendResult.FAILED


async def _send_stories(
    repo: Repository,
    bot: Bot,
    user_id: int,
    telegram_id: int,
    text: str,
    stories: list[tuple[int, int | None]],
    thread_id: int | None = None,
    reply_markup: InlineKeyboardMarkup | None = None,
    **kwargs,
) -> SendResult:
    """Send a message about stories, given as (story_id, thread_id) pairs, and remember it.

    With a thread_id, it replies to the last message the user got about that thread.
    """
    previous = await repo.get_thread_message(user_id, thread_id) if thread_id else None
    result, message_id = await _send_message(
        bot, telegram_id, text, reply_to=previous, reply_markup=reply_markup, **kwargs
    )
    if message_id is not None:
        if thread_id:
            await repo.set_thread_message(user_id, thread_id, message_id)
        markup_json = reply_markup.to_json() if reply_markup else None
        await repo.save_message(user_id, SentMessage(message_id, text, markup_json), stories)
    return result


async def _send_notification(
    repo: Repository, bot: Bot, user_id: int, telegram_id: int, topics: list[Topic],
    articles: list[Article],
) -> SendResult:
    """Send a notification about one story. The first article is shown, others are linked."""
    spoken = (await repo.get_user_by_id(user_id)).spoken
    [article] = await translate_articles(repo, articles[:1], spoken, summaries=True)
    others = await translate_articles(repo, articles[1:], spoken)
    text = format_notification(
        title=article.title,
        content=article.summary or article.content,
        source=source_name(article.source),
        url=article.url,
        topic_texts=[t.topic_text for t in topics],
        forwarded_from=article.forwarded_from,
        translated_from=article.translated_from,
    )
    for i, other in enumerate(others, 1):
        text = add_source(text, other, articles[:i])
    feedback_kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("👍", callback_data=f"fb:1:{article.id}"),
        InlineKeyboardButton("👎", callback_data=f"fb:0:{article.id}"),
    ]])
    return await _send_stories(
        repo, bot, user_id, telegram_id, text,
        stories=[(article.story_id, None)] if article.story_id else [],
        thread_id=article.thread_id,
        disable_web_page_preview=False, reply_markup=feedback_kb,
    )


async def _add_source(
    repo: Repository,
    bot: Bot,
    user_id: int,
    telegram_id: int,
    article: Article,
    message: SentMessage,
) -> SendResult:
    """Add an article to the message in which the user got its story."""
    earlier = [a for a, _ in await repo.get_story_articles(user_id, article.story_id)]
    spoken = (await repo.get_user_by_id(user_id)).spoken
    [translated] = await translate_articles(repo, [article], spoken)
    text = add_source(message.text, translated, earlier)
    # If the message only counts the story, its "Show all" list has the article
    if text == message.text or visible_length(text) > MAX_MESSAGE_LENGTH:
        return SendResult.SENT
    markup = None
    if message.markup_json:
        markup = InlineKeyboardMarkup.de_json(json.loads(message.markup_json), bot)
    result = await _edit_message(
        bot, telegram_id, message.message_id, text, reply_markup=markup,
        disable_web_page_preview=READ_ARTICLE not in text,
    )
    if result is SendResult.SENT:
        await repo.update_message(user_id, message.message_id, text)
    return result


def _show_all_keyboard(threads: list[DigestThread]) -> InlineKeyboardMarkup | None:
    """Buttons that open the full story lists of threads, see handlers.show_all_callback."""
    rows = [
        [InlineKeyboardButton(
            f"📋 All {len(t.stories)} stories: {t.title}"[:60],
            callback_data=f"all:0:{t.thread_id}:0",
        )]
        for t in threads
    ]
    return InlineKeyboardMarkup(rows) if rows else None


def _story_ids(entries: list[DigestEntry]) -> list[tuple[int, int | None]]:
    """(story_id, thread_id) of all stories in the entries."""
    pairs = []
    for entry in entries:
        in_thread = isinstance(entry, DigestThread)
        for story in entry.stories if in_thread else [entry]:
            if story.articles[0].story_id:
                pairs.append((story.articles[0].story_id, entry.thread_id if in_thread else None))
    return pairs


async def _send_alerts(bot: Bot, health: HealthMonitor) -> None:
    async def send(text: str) -> bool:
        if settings.admin_telegram_id is None:
            return True  # already logged
        text = escape_md(f"NewsPulse status\n\n{text}"[:2000])
        return await _send(bot, settings.admin_telegram_id, text) is SendResult.SENT

    await health.flush(send)


def _is_old_news(published_at: str | None, gap: datetime.timedelta) -> bool:
    """Whether an article is too old to announce, given the time since the last scrape."""
    published = None
    if published_at:
        for parse in (datetime.datetime.fromisoformat, parsedate_to_datetime):
            try:
                published = parse(published_at)
                break
            except ValueError:
                continue
    if published is None:
        return gap > LONG_SCRAPE_GAP
    if published.tzinfo is None:
        published = published.replace(tzinfo=datetime.timezone.utc)
    return datetime.datetime.now(datetime.timezone.utc) - published > MAX_NEWS_AGE


@dataclass
class _UserPrefs:
    telegram_id: int
    languages: list[str]
    sources: set[str] | None
    digest: bool
    topics: list[Topic] = field(default_factory=list)

    def allows(self, article: Article) -> bool:
        return follows_source(article.source, self.languages, self.sources)


async def _load_user_prefs(repo: Repository) -> dict[int, _UserPrefs]:
    users: dict[int, _UserPrefs] = {}
    for topic in await repo.get_active_topics():
        if topic.user_id not in users:
            user = await repo.get_user_by_id(topic.user_id)
            if user is None:
                continue
            users[user.id] = _UserPrefs(
                telegram_id=user.telegram_id,
                languages=json.loads(user.languages_json),
                sources=set(json.loads(user.sources_json)) if user.sources_json else None,
                digest=user.digest_mode,
            )
        users[topic.user_id].topics.append(topic)
    return users


async def _identify_story(repo: Repository, article: Article) -> None:
    """Summarise the article, link it to an earlier story with the same news, or else find
    the thread (ongoing event) the new story belongs to."""
    event, summary = await describe_article(article)
    story_id = await repo.find_repost_story(article, settings.telegram_dedup_window_minutes)
    if event and not story_id:
        story_id = await find_same_story(event, await repo.get_recent_stories())
    if summary and len(article.content) > 100:
        article.summary = summary
        await repo.update_article_summary(article.id, summary)
    article.event = event or article.title
    if story_id:
        article.thread_id, article.major = await repo.get_story_thread(story_id)
    elif event:
        place = await place_story(event, await repo.get_active_threads())
        article.thread_id = place.thread_id or await repo.create_thread(place.title)
        article.major = place.major
    article.story_id = story_id or article.id
    await repo.set_article_story(
        article.id, article.story_id, article.event, article.thread_id, article.major
    )
    if story_id:
        logger.info("Article %r repeats story %d.", article.title, story_id)
    elif article.thread_id:
        await _check_thread_title(repo, article.thread_id)


async def _check_thread_title(repo: Repository, thread_id: int) -> None:
    """Rename a growing thread if its name, taken from the first story, no longer fits."""
    count, events = await repo.get_thread_events(thread_id)
    if count not in RENAME_AT:
        return
    title = (await repo.get_thread_titles({thread_id}))[thread_id]
    new_title = await improve_title(title, events)
    if new_title != title:
        logger.info("Thread %d renamed from %r to %r.", thread_id, title, new_title)
        await repo.rename_thread(thread_id, new_title)


async def _match_article(
    repo: Repository, article: Article, users: dict[int, _UserPrefs]
) -> dict[int, list[Topic]]:
    """Return the relevant topics of each user the article should go to.

    Raises RelevanceUnavailable if the LLM gives no answer.
    """
    relevant = await find_relevant_topics(
        article, [t for prefs in users.values() for t in prefs.topics]
    )
    matches = {
        user_id: topics
        for user_id, prefs in users.items()
        if (topics := [t for t in prefs.topics if topic_key(t) in relevant])
    }
    if matches and article.story_id is None:
        try:
            await _identify_story(repo, article)
        except LLMError as e:
            raise RelevanceUnavailable(str(e), outage=True) from e
    return matches


async def _is_thread_busy(repo: Repository, user_id: int, article: Article) -> bool:
    if article.thread_id is None:
        return False
    count = await repo.count_thread_stories(user_id, article.thread_id, THREAD_BUSY_HOURS)
    return count >= THREAD_BUSY_STORIES


async def _deliver(
    repo: Repository,
    bot: Bot,
    article: Article,
    user_id: int,
    prefs: _UserPrefs,
    topics: list[Topic],
) -> SendResult | None:
    """Send the article, or queue it for the digest or the next update of a busy thread.

    Returns None if the user knows the story; the article is then added to the message in
    which they got it.
    """
    if await repo.is_story_queued(article.story_id, user_id, prefs.digest):
        queue = True
    elif message := await repo.get_story_message(user_id, article.story_id):
        result = await _add_source(repo, bot, user_id, prefs.telegram_id, article, message)
        if result is not SendResult.SENT:
            return result
        async with repo.batch():
            for t in topics:
                await repo.mark_article_sent(article.id, t.id)
        return None
    else:
        # A new story, or one the user got before messages were remembered
        queue = prefs.digest or (
            not article.major and await _is_thread_busy(repo, user_id, article)
        )

    if not queue:
        result = await _send_notification(
            repo, bot, user_id, prefs.telegram_id, topics, [article]
        )
        if result is not SendResult.SENT:
            return result
    async with repo.batch():
        if queue and not prefs.digest:
            await repo.queue_thread_article(user_id, article.id)
        for t in topics:
            if prefs.digest:
                await repo.queue_digest_article(user_id, article.id, t.id)
            await repo.mark_article_sent(article.id, t.id)
    return SendResult.SENT


async def _match_and_deliver(repo: Repository, bot: Bot, health: HealthMonitor) -> None:
    """Match pending articles to topics and deliver them.

    An article stays pending (and is retried next cycle, for up to 24h) until every
    user has been handled. If the relevance check is unavailable, articles are held
    back rather than sent unfiltered.
    """
    articles = await repo.get_articles_to_match()
    if not articles:
        return
    users = await _load_user_prefs(repo)
    blocked: set[int] = set()
    llm_down = False
    llm_error = ""
    llm_answered = False
    held = 0

    for article in articles:
        done = True
        delivered: set[int] = set()
        is_post = article.source.startswith("tg:")

        waiting: dict[int, _UserPrefs] = {}  # users this article may interest
        for user_id, prefs in users.items():
            if user_id in blocked or not prefs.allows(article):
                continue
            # Near-empty posts (emoji-only) aren't worth an LLM call
            if is_post and len(f"{article.title} {article.summary}") < 30:
                continue
            # Already handled in an earlier cycle, via topics or forward-all
            if await repo.is_article_forward_sent(user_id, article.id):
                continue
            if await repo.is_article_sent(article.id, user_id):
                delivered.add(user_id)
                continue
            waiting[user_id] = prefs

        matches: dict[int, list[Topic]] = {}
        if waiting and llm_down:
            done = False
        elif waiting:
            try:
                matches = await _match_article(repo, article, waiting)
                llm_answered = True
            except RelevanceUnavailable as e:
                logger.error("Relevance check unavailable, holding articles back: %s", e)
                llm_down = e.outage
                llm_error = str(e)[:300]
                done = False

        for user_id, topics in matches.items():
            result = await _deliver(repo, bot, article, user_id, waiting[user_id], topics)
            if result is None:
                continue
            logger.info(
                "Article %r for user %d: %s (%s).",
                article.title, user_id, result.value, ", ".join(t.topic_text for t in topics),
            )
            if result is SendResult.SENT:
                delivered.add(user_id)
            elif result is SendResult.BLOCKED:
                blocked.add(user_id)
                await repo.deactivate_all_topics(user_id)
            else:
                done = False

        # Raw-forward fan-out for Telegram channels
        if is_post:
            channel = await repo.get_telegram_channel_by_username(article.source[3:])
            forward_users = await repo.get_users_with_forward_all(channel.id) if channel else []
            for user_id, telegram_id in forward_users:
                if user_id in blocked or user_id in delivered:
                    continue
                if await repo.is_article_forward_sent(user_id, article.id):
                    continue
                result = await _send_notification(repo, bot, user_id, telegram_id, [], [article])
                if result is SendResult.SENT:
                    await repo.mark_article_forward_sent(user_id, article.id)
                elif result is SendResult.BLOCKED:
                    blocked.add(user_id)
                else:
                    done = False

        if done:
            await repo.mark_article_matched(article.id)
        else:
            held += 1

    # Odd answers for single articles don't count as long as others work
    if llm_down or (llm_error and not llm_answered):
        health.fail("Relevance check (LLM)", llm_error, threshold=LLM_ALERT_CYCLES)
    elif llm_answered:
        health.ok("Relevance check (LLM)")

    if held:
        logger.warning("%d articles held back; will retry next cycle.", held)


def _overview_language(user: User) -> str:
    if user.spoken:
        return ENGLISH_NAMES[user.spoken[0]]
    return "English" if "en" in json.loads(user.languages_json) else "Armenian"


async def _translate_entries(
    repo: Repository, user: User, entries: list[DigestEntry], with_summary: int = 0
) -> None:
    """Translate what the entries will show: the first with_summary ones with a summary."""
    titles_only: list[DigestStory] = []
    summaries: list[DigestStory] = []
    for i, entry in enumerate(entries):
        if isinstance(entry, DigestThread):
            titles_only += entry.stories[:THREAD_HEADLINES]
        else:
            (summaries if i < with_summary else titles_only).append(entry)
    for stories, full in ((titles_only, False), (summaries, True)):
        shown = await translate_articles(
            repo, [s.articles[0] for s in stories], user.spoken, summaries=full
        )
        for story, article in zip(stories, shown):
            story.articles[0] = article


async def _ask_languages(repo: Repository, bot: Bot) -> None:
    """Show each existing user once that news can be translated now."""
    for user in await repo.get_users_to_ask_languages():
        result = await _send(
            bot, user.telegram_id, ANNOUNCEMENT + SCREEN_TEXT, reply_markup=language_keyboard(user)
        )
        if result is not SendResult.FAILED:
            await repo.mark_languages_asked(user.id)


async def _send_thread_updates(repo: Repository, bot: Bot) -> None:
    """Send the collected stories of busy threads, one message per thread and user.

    What can't be sent stays queued for the next cycle.
    """
    for user_id, thread_id in await repo.get_due_thread_updates(settings.thread_update_minutes):
        user = await repo.get_user_by_id(user_id)
        items = await repo.get_thread_queue(user_id, thread_id)
        stories = group_stories(items)
        if len(stories) == 1:
            result = await _send_notification(
                repo, bot, user_id, user.telegram_id, items[0][1], stories[0].articles
            )
        else:
            titles = await translate_titles(
                repo, await repo.get_thread_titles({thread_id}), user.spoken
            )
            thread = DigestThread(thread_id, titles[thread_id], stories)
            await summarise_thread(thread, _overview_language(user))
            await _translate_entries(repo, user, [thread])
            result = await _send_stories(
                repo, bot, user_id, user.telegram_id, format_thread_update(thread),
                stories=_story_ids([thread]),
                thread_id=thread_id,
                reply_markup=_show_all_keyboard([thread] if hides_something(thread) else []),
                disable_web_page_preview=True,
            )
        logger.info(
            "Update of thread %d for user %d with %d stories: %s.",
            thread_id, user_id, len(stories), result.value,
        )
        if result is SendResult.SENT:
            await repo.remove_from_thread_queue(user_id, [a.id for a, _ in items])
        elif result is SendResult.BLOCKED:
            await repo.deactivate_all_topics(user_id)
            await repo.clear_thread_queue(user_id)


async def scrape_and_notify(
    repo: Repository, bot: Bot, health: HealthMonitor | None = None
) -> None:
    health = health or HealthMonitor()
    try:
        await _run_scrape_cycle(repo, bot, health)
        health.ok("News check")
    except Exception as e:
        logger.exception("Scrape cycle failed")
        health.fail("News check", f"{type(e).__name__}: {e}"[:300])
    await _send_alerts(bot, health)


async def _run_scrape_cycle(repo: Repository, bot: Bot, health: HealthMonitor) -> None:
    logger.info("Starting scrape cycle...")

    # 1. Scrape all sources concurrently
    scrapers = await get_all_scrapers(repo)
    async with create_client() as client:
        results = await asyncio.gather(
            *[s.scrape(client) for s in scrapers],
            return_exceptions=True,
        )

    seen_sources = {
        sa.source for result in results if not isinstance(result, BaseException) for sa in result
    }
    for source in await get_all_source_names_with_channels(repo):
        if source in seen_sources:
            health.ok(f"Source {source}")
        else:
            health.fail(f"Source {source}", "no articles received", SOURCE_ALERT_CYCLES)

    # 2. Store new articles; skip notification for sources being scraped for the first time
    new_count = 0
    for scraper, result in zip(scrapers, results):
        if isinstance(result, Exception):
            logger.error("Scraper %s raised: %s", scraper.__class__.__name__, result)
            continue
        scraped = result
        if not scraped:
            continue

        # Determine sources present in this batch (usually one per scraper)
        sources_in_batch: set[str] = {sa.source for sa in scraped}
        gaps: dict[str, datetime.timedelta | None] = {}  # None = first scrape
        for source in sources_in_batch:
            last = await repo.get_last_scrape_time(source)
            if last is not None:
                last_dt = datetime.datetime.fromisoformat(last).replace(
                    tzinfo=datetime.timezone.utc
                )
                gaps[source] = datetime.datetime.now(datetime.timezone.utc) - last_dt
            else:
                gaps[source] = None
                logger.info(
                    "Source %r: first scrape — storing baseline, skipping notifications.", source
                )

        async with repo.batch():
            for sa in scraped:
                try:
                    gap = gaps[sa.source]
                    notify = gap is not None and not _is_old_news(sa.published_at, gap)
                    _, is_new = await repo.upsert_article(
                        source=sa.source,
                        title=sa.title,
                        url=sa.url,
                        summary=sa.summary,
                        published_at=sa.published_at,
                        content=sa.content,
                        forwarded_from=sa.forwarded_from,
                        media_url=sa.media_url,
                        content_hash=sa.content_hash,
                        needs_match=notify,
                    )
                    if is_new and notify:
                        new_count += 1
                except Exception as e:
                    logger.error("Failed to store article %r: %s", sa.url, e)

            for source in sources_in_batch:
                await repo.update_scrape_time(source)

    logger.info("Scraped %d new articles.", new_count)

    # 3. Match and deliver, including articles held back by earlier failures
    await _match_and_deliver(repo, bot, health)
    await _send_thread_updates(repo, bot)
    await _ask_languages(repo, bot)

    # 4. Clean up old articles (older than 30 days)
    deleted = await repo.delete_old_articles(days=30)
    if deleted:
        logger.info("Cleaned up %d old articles.", deleted)


async def send_digests(
    repo: Repository, bot: Bot, health: HealthMonitor | None = None
) -> None:
    """Send queued digest articles to users whose digest_hour matches the current UTC hour."""
    health = health or HealthMonitor()
    current_hour = datetime.datetime.now(datetime.timezone.utc).hour
    users = await repo.get_users_for_digest(current_hour)
    if not users:
        return

    logger.info("Sending digests for hour %d UTC (%d users).", current_hour, len(users))

    for user in users:
        items = await repo.get_digest_queue(user.id)
        if not items:
            continue

        # Remove each message's stories as soon as it is delivered, so a failure
        # halfway doesn't resend everything the next day.
        titles = await repo.get_thread_titles(
            {a.thread_id for a, _ in items if a.thread_id is not None}
        )
        titles = await translate_titles(repo, titles, user.spoken)
        stories = await rank_stories(group_threads(group_stories(items), titles))
        for entry in stories[:DIGEST_TOP_STORIES]:
            if isinstance(entry, DigestThread):
                await summarise_thread(entry, _overview_language(user))
        await _translate_entries(repo, user, stories, with_summary=DIGEST_TOP_STORIES)
        sent = 0
        for text, count in format_digest_chunks(stories):
            entries = stories[sent : sent + count]
            threads = [e for e in entries if isinstance(e, DigestThread)]
            result = await _send_stories(
                repo, bot, user.id, user.telegram_id, text,
                stories=_story_ids(entries),
                reply_markup=_show_all_keyboard(threads),
                disable_web_page_preview=True,
            )
            if result is SendResult.BLOCKED:
                await repo.deactivate_all_topics(user.id)
                await repo.clear_digest_queue(user.id)
            if result is not SendResult.SENT:
                break
            await repo.remove_from_digest_queue(
                user.id, [a.id for entry in entries for a in entry.articles]
            )
            sent += count
        if result is SendResult.SENT:
            health.ok(f"Digest for user {user.id}")
        elif result is SendResult.FAILED:
            health.fail(f"Digest for user {user.id}", f"sent {sent} of {len(stories)} stories")
        logger.info("Digest for user %d: sent %d/%d stories.", user.id, sent, len(stories))
    await _send_alerts(bot, health)


def setup_scheduler(repo: Repository, bot: Bot, interval_minutes: int) -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler()
    health = HealthMonitor()
    scheduler.add_job(
        scrape_and_notify,
        trigger=IntervalTrigger(minutes=interval_minutes),
        args=[repo, bot, health],
        id="scrape_job",
        replace_existing=True,
        misfire_grace_time=300,
    )
    scheduler.add_job(
        send_digests,
        trigger=CronTrigger(minute=0),
        args=[repo, bot, health],
        id="digest_job",
        replace_existing=True,
        misfire_grace_time=300,
    )
    return scheduler
