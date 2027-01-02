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
from newspulse.db.models import Article, Topic, User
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
    THREAD_HEADLINES,
    add_sources,
    escape_md,
    extract_summary,
    format_digest_chunks,
    format_notification,
    format_thread_update,
    hides_something,
    source_name,
)
from newspulse.health import HealthMonitor
from newspulse.llm_client import LLMError, remaining_credit, take_usage
from newspulse.matching import comparison
from newspulse.matching.relevance import (
    RelevanceUnavailable,
    find_relevant_topics,
    topic_key,
)
from newspulse.matching.stories import Description, describe_article, find_same_story
from newspulse.matching.threads import RENAME_AT, improve_title, place_story
from newspulse.scrapers import follows_source, get_all_source_names_with_channels
from newspulse.scrapers.base import create_client
from newspulse.scrapers.web import get_all_scrapers
from newspulse.translation import (
    ENGLISH_NAMES,
    translate_articles,
    translate_titles,
    translation_target,
)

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

# The admin is warned when the LLM credit lasts for fewer days than this, or is below this
# many dollars
LOW_CREDIT_DAYS = 5
LOW_CREDIT = 1.0

# Articles the LLM reads at the same time
ANALYSES_AT_ONCE = 5
# Shorter texts are shown as they are, without a summary
MIN_SUMMARISED_CHARS = 100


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


async def _send_stories(
    repo: Repository,
    bot: Bot,
    user_id: int,
    telegram_id: int,
    text: str,
    stories: list[tuple[int, int | None]],
    thread_id: int | None = None,
    reply_to: int | None = None,
    **kwargs,
) -> SendResult:
    """Send a message about stories, given as (story_id, thread_id) pairs, and remember it.

    With a thread_id, it replies to the last message the user got about that thread,
    unless reply_to names another one.
    """
    if thread_id and reply_to is None:
        reply_to = await repo.get_thread_message(user_id, thread_id)
    result, message_id = await _send_message(bot, telegram_id, text, reply_to=reply_to, **kwargs)
    if message_id is not None:
        if thread_id:
            await repo.set_thread_message(user_id, thread_id, message_id)
        await repo.save_message(user_id, message_id, stories)
    return result


async def _send_notification(
    repo: Repository, bot: Bot, user_id: int, telegram_id: int, topics: list[Topic],
    articles: list[Article],
) -> SendResult:
    """Send a notification about one story. The first article is shown, others are linked.

    If the user knows the story from another article, it replies to the message about that
    one and arrives without a sound.
    """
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
    text = add_sources(text, [article, *others])
    told = bool(await repo.get_told_stories(user_id, {article.story_id}))
    feedback_kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("👍", callback_data=f"fb:1:{article.id}"),
        InlineKeyboardButton("👎", callback_data=f"fb:0:{article.id}"),
    ]])
    return await _send_stories(
        repo, bot, user_id, telegram_id, text,
        stories=[(article.story_id, None)] if article.story_id else [],
        thread_id=article.thread_id,
        reply_to=await repo.get_story_message(user_id, article.story_id) if told else None,
        disable_notification=told,
        disable_web_page_preview=False, reply_markup=feedback_kb,
    )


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
    spoken: list[str]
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
                spoken=user.spoken,
            )
        users[topic.user_id].topics.append(topic)
    return users


async def _store_description(
    repo: Repository, article: Article, description: Description
) -> None:
    """Store the summary, and the translations where translate_articles() finds them."""
    summary = description.summary if len(article.content) > MIN_SUMMARISED_CHARS else ""
    for language, (title, translated) in description.translations.items():
        texts = {article.title: title}
        if summary and translated != summary:
            texts[extract_summary(summary)] = translated
        await repo.save_translations(texts, language)
    if summary:
        article.summary = summary
        await repo.update_article_summary(article.id, summary)


async def _identify_story(repo: Repository, article: Article, event: str) -> None:
    """Link the article to an earlier story with the same news, or else find the thread
    (ongoing event) the new story belongs to."""
    story_id = await repo.find_repost_story(article, settings.telegram_dedup_window_minutes)
    if event and not story_id:
        story_id = await find_same_story(event, await repo.get_recent_stories())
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


@dataclass
class _Analysis:
    """What the LLM says about an article without comparing it with others."""

    matches: dict[int, list[Topic]]  # the relevant topics of each user it should go to
    description: Description | None = None  # only if it is needed


async def _analyse_article(article: Article, users: dict[int, _UserPrefs]) -> _Analysis:
    """Raises RelevanceUnavailable if the LLM gives no answer."""
    all_topics = [t for prefs in users.values() for t in prefs.topics]
    relevant = await find_relevant_topics(article, all_topics)
    comparison.remember(article, all_topics, relevant)
    matches = {
        user_id: topics
        for user_id, prefs in users.items()
        if (topics := [t for t in prefs.topics if topic_key(t) in relevant])
    }
    if not matches or article.story_id is not None:
        return _Analysis(matches)
    targets = {translation_target(article.title, users[user_id].spoken) for user_id in matches}
    try:
        description = await describe_article(
            article,
            translate_to=sorted(t for t in targets if t),
            # Channel posts can also go to users who get everything from the channel
            original=None in targets or article.source.startswith("tg:"),
        )
    except LLMError as e:
        raise RelevanceUnavailable(str(e), outage=True) from e
    return _Analysis(matches, description)


class _Analyser:
    """Analyses several articles at the same time.

    Once the API fails, no further calls are made.
    """

    def __init__(self) -> None:
        self._slots = asyncio.Semaphore(ANALYSES_AT_ONCE)
        self.outage = ""  # the error, if the API failed

    def check(self) -> None:
        if self.outage:
            raise RelevanceUnavailable(self.outage, outage=True)

    async def analyse(self, article: Article, users: dict[int, _UserPrefs]) -> _Analysis:
        async with self._slots:
            self.check()
            try:
                return await _analyse_article(article, users)
            except RelevanceUnavailable as e:
                if e.outage:
                    self.outage = self.outage or str(e)
                raise


async def _get_waiting_users(
    repo: Repository, article: Article, users: dict[int, _UserPrefs]
) -> tuple[dict[int, _UserPrefs], set[int]]:
    """Users the article may interest, and those who already got it through a topic."""
    waiting: dict[int, _UserPrefs] = {}
    delivered: set[int] = set()
    # Near-empty posts (emoji-only) aren't worth an LLM call
    if article.source.startswith("tg:") and len(f"{article.title} {article.summary}") < 30:
        return waiting, delivered
    for user_id, prefs in users.items():
        if not prefs.allows(article):
            continue
        # Already handled in an earlier cycle, via topics or forward-all
        if await repo.is_article_forward_sent(user_id, article.id):
            continue
        if await repo.is_article_sent(article.id, user_id):
            delivered.add(user_id)
        else:
            waiting[user_id] = prefs
    return waiting, delivered


async def _should_wait(repo: Repository, user_id: int, article: Article) -> bool:
    """Whether the article should wait for the next update of its thread.

    New stories wait if the user recently got many stories of the thread. Further reports
    of a known story wait sooner: if the user recently got as many articles.
    """
    if article.thread_id is None:
        return False
    if await repo.is_story_queued(article.story_id, user_id):
        return True
    stories, articles = await repo.count_thread_news(
        user_id, article.thread_id, THREAD_BUSY_HOURS
    )
    if await repo.get_told_stories(user_id, {article.story_id}):
        return articles >= THREAD_BUSY_STORIES
    return stories >= THREAD_BUSY_STORIES and not article.major


async def _deliver(
    repo: Repository,
    bot: Bot,
    article: Article,
    user_id: int,
    prefs: _UserPrefs,
    topics: list[Topic],
) -> SendResult:
    """Send the article, or queue it for the digest or the next update of a busy thread."""
    queue = prefs.digest or await _should_wait(repo, user_id, article)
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

    The LLM reads several articles at once, but they are compared with each other and
    delivered one by one, oldest first, so that the first report of a story comes first.
    """
    articles = await repo.get_articles_to_match()
    if not articles:
        return
    users = await _load_user_prefs(repo)
    analyser = _Analyser()
    pending = []
    try:
        for article in articles:
            waiting, delivered = await _get_waiting_users(repo, article, users)
            task = asyncio.create_task(analyser.analyse(article, waiting)) if waiting else None
            pending.append((article, task, delivered))
        await _deliver_in_order(repo, bot, health, users, analyser, pending)
    finally:
        tasks = [task for _, task, _ in pending if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _deliver_in_order(
    repo: Repository,
    bot: Bot,
    health: HealthMonitor,
    users: dict[int, _UserPrefs],
    analyser: _Analyser,
    pending: list[tuple[Article, asyncio.Task[_Analysis] | None, set[int]]],
) -> None:
    """Deliver articles, given with their analysis and the users who already got them."""
    blocked: set[int] = set()
    llm_error = ""
    llm_answered = False
    held = 0

    for article, task, delivered in pending:
        done = True
        is_post = article.source.startswith("tg:")

        matches: dict[int, list[Topic]] = {}
        if task:
            try:
                analysis = await task
                if analysis.description:
                    analyser.check()
                    await _store_description(repo, article, analysis.description)
                    await _identify_story(repo, article, analysis.description.event)
                matches = analysis.matches
                llm_answered = True
            except (RelevanceUnavailable, LLMError) as e:
                if isinstance(e, LLMError):
                    analyser.outage = str(e)
                if str(e)[:300] != llm_error:  # an outage affects many articles
                    logger.error("Relevance check unavailable, holding articles back: %s", e)
                llm_error = str(e)[:300]
                done = False

        for user_id, topics in matches.items():
            if user_id in blocked:
                continue
            result = await _deliver(repo, bot, article, user_id, users[user_id], topics)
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
    if analyser.outage or (llm_error and not llm_answered):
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
        told = await repo.get_told_stories(user_id, {a.story_id for a, _ in items})
        stories = group_stories(items, told)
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
                disable_notification=thread.told,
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
    await comparison.compare()
    await save_llm_usage(repo)


async def save_llm_usage(repo: Repository) -> None:
    """Store what the LLM calls since the last time cost, by step."""
    used = take_usage()
    if not used:
        return
    await repo.add_llm_usage(used)
    logger.info(
        "LLM: $%.4f (%s).",
        sum(u.cost for u in used.values()),
        ", ".join(f"{purpose} {u.calls}x ${u.cost:.4f}" for (purpose, _), u in used.items()),
    )


async def check_llm_credit(repo: Repository, health: HealthMonitor) -> None:
    """Warn the admin some days before the LLM credit is used up and news would stop.

    The alert goes out with the next news check.
    """
    try:
        left = await remaining_credit()
    except LLMError as e:
        logger.warning("Could not check the LLM credit: %s", e)
        return
    costs = await repo.get_daily_llm_costs()
    daily = sum(costs.values())
    if left > max(LOW_CREDIT, LOW_CREDIT_DAYS * daily):
        health.ok("LLM credit")
        return
    left = max(0.0, left)
    lasts = ""
    if daily:
        lasts = ", enough for " + (
            f"about {left / daily:.0f} days" if left >= 1.5 * daily else "a day at most"
        )
    steps = "\n".join(f"• {purpose}: ${cost:.2f}" for purpose, cost in costs.items())
    health.warn(
        "LLM credit",
        f"${left:.2f} left{lasts}. Without credit no news is sent.\n"
        "Top up at openrouter.ai/settings/credits and check the limit of the key.\n\n"
        f"Cost per day: ${daily:.2f}\n{steps}",
    )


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
        told = await repo.get_told_stories(user.id, {a.story_id for a, _ in items})
        stories = await rank_stories(group_threads(group_stories(items, told), titles))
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
    scheduler.add_job(
        check_llm_credit,
        trigger=CronTrigger(minute=30),
        args=[repo, health],
        id="credit_job",
        replace_existing=True,
        misfire_grace_time=300,
    )
    return scheduler
