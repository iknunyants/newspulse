"""Message formatting utilities for Telegram MarkdownV2 notifications."""
from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from newspulse.digest import DigestStory

# Stories shown with a summary in a digest; the others are listed as headlines
DIGEST_TOP_STORIES = 10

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
    sentences = re.split(r"(?<=[.!?։])\s+", text)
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
) -> str:
    """Build a MarkdownV2 Telegram notification message."""
    parts: list[str] = []

    if forwarded_from:
        parts.append(f"↪ _{escape_md(forwarded_from)}_")

    parts.append(f"*{escape_md(_truncate(title, 300))}*")

    summary = extract_summary(content)
    if summary:
        parts.append(escape_md(summary))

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


def _source_links(story: DigestStory, limit: int = 5) -> str:
    by_source = {a.source: a.url for a in reversed(story.articles)}  # first article wins
    sources = list(dict.fromkeys(a.source for a in story.articles))
    return " · ".join(
        f"[{escape_md(source_name(s))}]({escape_url(by_source[s])})" for s in sources[:limit]
    )


def format_digest_chunks(
    stories: list[DigestStory], max_len: int = 4096
) -> list[tuple[str, int]]:
    """Build MarkdownV2 digest messages split to stay under Telegram's character limit.

    The first DIGEST_TOP_STORIES stories get a summary, the rest one line each.
    Returns (message, number of stories in it) pairs.
    """
    parts: list[tuple[str, int]] = []
    current = "📰 *Your Daily Digest*"
    count = 0

    for i, story in enumerate(stories):
        article = story.articles[0]
        title = escape_md(_truncate(article.title, 300))
        if i < DIGEST_TOP_STORIES:
            summary = escape_md(extract_summary(article.summary or article.content))
            topics = escape_md(_truncate(", ".join(story.topic_texts), 300))
            lines = [f"*{i + 1}\\. {title}*", summary, f"🏷 _{topics}_", _source_links(story)]
            entry = "\n\n" + "\n".join(line for line in lines if line)
        else:
            entry = f"\n• {title} — {_source_links(story)}"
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
