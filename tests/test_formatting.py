"""Unit tests for formatting utilities."""
import re

from newspulse.formatting import format_digest, format_digest_parts, format_notification


def test_format_digest_basic():
    items = [
        ("Article One", "First sentence. Second.", "BBC World",
         "https://example.com/1", ["Armenia"]),
        ("Article Two", "Another summary.", "Al Jazeera",
         "https://example.com/2", ["Politics", "Economy"]),
    ]
    msg = format_digest(items)
    assert "Daily Digest" in msg
    assert "Article One" in msg
    assert "Article Two" in msg
    assert "BBC World" in msg
    assert "example.com/1" in msg
    assert "example.com/2" in msg


def test_format_digest_numbered():
    items = [
        ("Title A", "Summary.", "Source", "https://example.com/a", ["topic"]),
        ("Title B", "Summary.", "Source", "https://example.com/b", ["topic"]),
    ]
    msg = format_digest(items)
    assert "1\\." in msg
    assert "2\\." in msg


def test_format_digest_empty():
    msg = format_digest([])
    assert "Daily Digest" in msg


def test_format_digest_parts_splits_large_digest():
    # Create enough articles to exceed 4096 chars in one message
    items = [
        (
            f"Article with a fairly long title number {i}",
            "This is a summary sentence that adds to the length of the message.",
            "BBC World",
            f"https://example.com/article/{i}",
            ["Armenia", "Politics"],
        )
        for i in range(30)
    ]
    parts = format_digest_parts(items)
    assert len(parts) > 1, "Large digest should be split into multiple parts"
    for part in parts:
        assert len(part) <= 4096, f"Part exceeds 4096 chars: {len(part)}"
    assert "Daily Digest" in parts[0]
    assert "continued" in parts[1]


def test_format_digest_parts_small_digest_single_part():
    items = [
        ("Short title", "Brief summary.", "Source", "https://example.com/x", ["topic"]),
    ]
    parts = format_digest_parts(items)
    assert len(parts) == 1
    assert "Short title" in parts[0]


def test_format_notification_structure():
    msg = format_notification(
        title="Test Article",
        content="First sentence. Second sentence.",
        source="BBC World",
        url="https://example.com/article",
        topic_texts=["Armenia"],
    )
    assert re.search(r"\*.+\*", msg)
    assert "BBC World" in msg
    assert "Armenia" in msg
    assert "Read article" in msg


def _unclosed_entities(text: str) -> list[str]:
    """Bold/italic markers left open, following MarkdownV2 nesting rules."""
    stack: list[str] = []
    for c in re.sub(r"\\.|\]\([^)]*\)", "", text):
        if c in "*_":
            if stack and stack[-1] == c:
                stack.pop()
            else:
                stack.append(c)
    return stack


def test_every_digest_part_has_balanced_formatting():
    items = [
        (f"Title_{i} *x*", "A summary.", "BBC", f"https://e.com/a_b/{i}", ["Topic"])
        for i in range(100)
    ]
    parts = format_digest_parts(items)
    assert len(parts) > 2
    for part in parts:
        assert _unclosed_entities(part) == []


def test_long_armenian_text_fits_in_one_message():
    msg = format_notification("Վերնագիր", "բառ " * 1500, "Hetq", "https://e.com", ["t"])
    assert len(msg) < 4096
