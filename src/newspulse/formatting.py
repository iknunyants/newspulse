"""Message formatting utilities for Telegram MarkdownV2 notifications."""
from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from newspulse.db.models import Article
    from newspulse.digest import DigestEntry, DigestStory, DigestThread

# Stories shown with a summary in a digest; the others are listed as headlines
DIGEST_TOP_STORIES = 10
# Stories listed under the overview of a thread
THREAD_HEADLINES = 5
# Sources linked per headline there
THREAD_LINKS = 3
# Stories per page of the full list behind "Show all"
PAGE_STORIES = 10


ALSO_REPORTED = "➕ *Also reported by*"
# With more sources than this, a notification links them without their headlines
MAX_SOURCE_HEADLINES = 8

_MD_SPECIAL = r"\_*[]()~`>#+-=|{}.!"


def escape_md(text: str) -> str:
    """Escape special characters for Telegram MarkdownV2."""
    return "".join(f"\\{c}" if c in _MD_SPECIAL else c for c in text)


def escape_url(url: str) -> str:
    """Escape characters that must be escaped inside a MarkdownV2 link URL."""
    return url.replace("\\", "\\\\").replace(")", "\\)")


def _truncate(text: str, max_chars: int) -> str:
    return text if len(text) <= max_chars else text[: max_chars - 1].rstrip() + "…"


def extract_summary(text: str, max_sentences: int = 2, max_chars: int = 700) -> str:
    """Extract up to max_sentences sentences (at most max_chars) from text.

    Returns an empty string if text is empty.
    """
    text = text.strip()
    if not text:
        return ""
    # The dot of an initial, as in "U.S.", doesn't end a sentence
    sentences = re.split(r"(?<=[.!?։])(?<!\b[A-Z]\.)\s+", text)
    chosen = sentences[:max_sentences]
    result = _truncate(" ".join(chosen).strip(), max_chars)
    # Ensure it ends with punctuation (a colon is often typed for the Armenian full stop)
    if result and result[-1] not in ".!?։:…":
        result += "."
    return result


def format_notification(
    title: str,
    content: str,
    source: str,
    url: str,
    topic_texts: list[str],
    forwarded_from: str | None = None,
    translated_from: str | None = None,
) -> str:
    """Build a MarkdownV2 Telegram notification message."""
    parts: list[str] = []

    if forwarded_from:
        parts.append(f"↪ _{escape_md(forwarded_from)}_")

    parts.append(f"*{escape_md(_truncate(title, 300))}*")

    summary = extract_summary(content)
    if summary:
        parts.append(escape_md(summary))

    if translated_from:
        parts.append(f"🌐 _Translated from {escape_md(translated_from)}_")

    if topic_texts:
        label = "Topics" if len(topic_texts) > 1 else "Topic"
        topics_str = escape_md(_truncate(", ".join(topic_texts), 300))
        parts.append(
            f"📰 _{escape_md(source)}_\n"
            f"🏷 _{label}: {topics_str}_"
        )
    else:
        parts.append(f"📰 _{escape_md(source)}_")

    parts.append(f"[Read article]({escape_url(url)})")

    return "\n\n".join(parts)


def source_name(source: str) -> str:
    """Name shown to users: Telegram channels are stored as tg:<username>."""
    return "@" + source[3:] if source.startswith("tg:") else source


def _source_link(article: Article, earlier: list[Article]) -> str:
    """Link to an article; further ones of the same source are numbered."""
    name = source_name(article.source)
    number = 1 + sum(a.source == article.source for a in earlier)
    label = f"{name} {number}" if number > 1 else name
    return f"[{escape_md(label)}]({escape_url(article.url)})"


def _source_links(story: DigestStory, limit: int | None = None) -> str:
    links = [_source_link(a, story.articles[:i]) for i, a in enumerate(story.articles)]
    return " · ".join(links[:limit])


def add_sources(text: str, articles: list[Article]) -> str:
    """Add the other articles of a story to a notification about its first one."""
    links = [_source_link(a, articles[:i]) for i, a in enumerate(articles)][1:]
    if not links:
        return text
    if len(links) > MAX_SOURCE_HEADLINES:
        return f"{text}\n\n{ALSO_REPORTED}\n{' · '.join(links)}"
    lines = [
        f"• {link}: {escape_md(_truncate(a.title, 200))}" for link, a in zip(links, articles[1:])
    ]
    return "\n".join([f"{text}\n\n{ALSO_REPORTED}", *lines])


def _thread_body(thread: DigestThread) -> str:
    """The overview of a thread and its first headlines."""
    headlines = [
        f"• {escape_md(_truncate(s.articles[0].title, 200))} — {_source_links(s, THREAD_LINKS)}"
        for s in thread.stories[:THREAD_HEADLINES]
    ]
    more = len(thread.stories) - len(headlines)
    if more:
        headlines.append(f"_and {more} more_")
    overview = escape_md(_truncate(thread.overview, 1000))
    return "\n\n".join(part for part in (overview, "\n".join(headlines)) if part)


def _count_stories(stories: list[DigestStory]) -> str:
    """Such as "4 new stories · 2 more reports on earlier ones"."""
    told = sum(s.told for s in stories)
    new = len(stories) - told
    parts = []
    if new:
        parts.append("1 new story" if new == 1 else f"{new} new stories")
    if told:
        reports = "1 more report" if told == 1 else f"{told} more reports"
        parts.append(f"{reports} on earlier {'ones' if new else 'stories'}")
    return " · ".join(parts)


def format_thread_update(thread: DigestThread) -> str:
    """Build a MarkdownV2 message with the news of one thread since its last message."""
    topics = escape_md(_truncate(", ".join(thread.topic_texts), 300))
    return (
        f"🧵 *{escape_md(thread.title)}*\n_{_count_stories(thread.stories)}_\n\n"
        f"{_thread_body(thread)}\n\n🏷 _{topics}_"
    )


def hides_something(thread: DigestThread) -> bool:
    """Whether a thread has stories or sources that its message doesn't show."""
    return len(thread.stories) > THREAD_HEADLINES or any(
        len(s.articles) > THREAD_LINKS for s in thread.stories
    )


def format_story_page(title: str, stories: list[DigestStory], page: int) -> str:
    """One page of the full list of a thread's stories, with all their sources."""
    pages = -(-len(stories) // PAGE_STORIES)
    lines = [
        f"{i}\\. {escape_md(_truncate(s.articles[0].title, 200))} — {_source_links(s)}"
        for i, s in enumerate(stories, 1)
    ][page * PAGE_STORIES : (page + 1) * PAGE_STORIES]
    return (
        f"📋 *{escape_md(title)}*\n_All {len(stories)} stories, page {page + 1} of {pages}_\n\n"
        + "\n".join(lines)
    )


def _digest_entry(number: int, entry: DigestEntry) -> str:
    topics = f"🏷 _{escape_md(_truncate(', '.join(entry.topic_texts), 300))}_"
    if hasattr(entry, "stories"):
        title = f"*{number}\\. 🧵 {escape_md(entry.title)}* \\({len(entry.stories)} stories\\)"
        return f"{title}\n{_thread_body(entry)}\n{topics}"
    article = entry.articles[0]
    title = f"*{number}\\. {escape_md(_truncate(article.title, 300))}*"
    summary = escape_md(extract_summary(article.summary or article.content))
    return "\n".join(line for line in (title, summary, topics, _source_links(entry)) if line)


def _digest_headline(entry: DigestEntry) -> str:
    if hasattr(entry, "stories"):
        return (
            f"🧵 {escape_md(entry.title)} \\({len(entry.stories)} stories\\) — "
            f"{_source_links(entry.stories[0])}"
        )
    return f"{escape_md(_truncate(entry.articles[0].title, 300))} — {_source_links(entry)}"


def format_digest_chunks(
    stories: list[DigestEntry], max_len: int = 4096
) -> list[tuple[str, int]]:
    """Build MarkdownV2 digest messages split to stay under Telegram's character limit.

    The first DIGEST_TOP_STORIES entries get a summary, the rest one line each.
    Returns (message, number of entries in it) pairs.
    """
    parts: list[tuple[str, int]] = []
    current = "📰 *Your Daily Digest*"
    count = 0

    for i, story in enumerate(stories):
        if i < DIGEST_TOP_STORIES:
            entry = "\n\n" + _digest_entry(i + 1, story)
        else:
            entry = f"\n• {_digest_headline(story)}"
            if i == DIGEST_TOP_STORIES:
                entry = "\n\n*Also today*" + entry
        if count and len(current) + len(entry) > max_len:
            parts.append((current, count))
            current = "📰 *Your Daily Digest \\(continued\\)*"
            count = 0
            entry = "\n\n" + entry.lstrip("\n")
        current += entry
        count += 1

    parts.append((current, count))
    return parts
