"""Unit tests for formatting utilities."""
import re

from newspulse.db.models import Article
from newspulse.digest import DigestStory, DigestThread
from newspulse.formatting import (
    DIGEST_TOP_STORIES,
    add_source,
    format_digest_chunks,
    format_notification,
    format_story_page,
    format_thread_update,
    visible_length,
)


def story(i=1, title="Title", summary="Summary.", sources=("BBC World",), topics=("Armenia",)):
    return DigestStory(
        [
            Article(i, "", s, title, f"https://e.com/a_b/{i}/{n}", summary, None, "")
            for n, s in enumerate(sources)
        ],
        list(topics),
    )


def test_digest_story_has_all_sources_and_topics():
    [(msg, count)] = format_digest_chunks([
        story(1, "First", sources=("APA", "tg:foo", "APA"), topics=("Iran", "Russia")),
        story(2, "Second"),
    ])
    assert count == 2
    assert "*1\\. First*" in msg and "*2\\. Second*" in msg
    assert "Iran, Russia" in msg
    assert "[APA](https://e.com/a_b/1/0) · [@foo](https://e.com/a_b/1/1)" in msg
    assert "[APA 2](https://e.com/a_b/1/2)" in msg, "a source's second article isn't lost"
    assert "Also today" not in msg


def test_digest_shows_less_important_stories_as_headlines():
    [(msg, _)] = format_digest_chunks([story(i, f"Title {i}", "Details.") for i in range(12)])
    assert msg.count("Details") == DIGEST_TOP_STORIES
    assert msg.index("Also today") < msg.index("• Title 10")
    assert msg.count("Also today") == 1


def test_long_digest_is_split_without_losing_stories():
    chunks = format_digest_chunks([
        story(i, f"Title_{i} *x* " + "word " * 20, "A long summary. " * 20, topics=["T_1"])
        for i in range(100)
    ])
    assert len(chunks) > 2
    assert sum(count for _, count in chunks) == 100
    assert "continued" not in chunks[0][0]
    for text, _ in chunks:
        assert len(text) <= 4096
        assert _unclosed_entities(text) == []
    for text, _ in chunks[1:]:
        assert "continued" in text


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


def test_long_armenian_text_fits_in_one_message():
    msg = format_notification("Վերնագիր", "բառ " * 1500, "Hetq", "https://e.com", ["t"])
    assert len(msg) < 4096


def thread(size=7, **kw):
    stories = [story(i, f"Title_{i}", **kw) for i in range(size)]
    return DigestThread(1, "War (2027)", stories, "So. *x*")


def test_thread_update():
    msg = format_thread_update(thread())
    assert msg.startswith("🧵 *War \\(2027\\)*\n_7 new stories_\n\nSo\\. \\*x\\*")
    assert msg.count("• ") == 5 and "_and 2 more_" in msg
    assert _unclosed_entities(msg) == []
    assert "more" not in format_thread_update(thread(5))


def test_thread_in_digest_counts_as_one_entry():
    entries = [thread()] + [story(i) for i in range(DIGEST_TOP_STORIES)] + [thread()]
    [(msg, count)] = format_digest_chunks(entries)
    assert count == len(entries)
    assert "*1\\. 🧵 War \\(2027\\)* \\(7 stories\\)" in msg
    assert "• 🧵 War \\(2027\\) \\(7 stories\\) — [BBC World]" in msg
    assert msg.count("So\\.") == 1, "only top entries get an overview"
    assert _unclosed_entities(msg) == []


def test_add_source_to_notification():
    first, second, third = story(sources=("BBC World", "APA", "APA")).articles
    text = format_notification("Title", "Text.", "BBC World", first.url, ["Armenia"])
    text = add_source(text, second, [first])
    text = add_source(text, third, [first, second])
    assert text.count("Also reported by") == 1
    assert text.endswith(
        "• [APA](https://e.com/a_b/1/1): Title\n• [APA 2](https://e.com/a_b/1/2): Title"
    )
    assert _unclosed_entities(text) == []


def test_add_source_to_digest_goes_to_the_right_story():
    digest_story = story(2, sources=("BBC World", "Hetq"))
    [(text, _)] = format_digest_chunks([story(1), digest_story, story(3)])
    new = Article(9, "", "APA", "T", "https://e.com/(new)", "", None, "")
    changed = add_source(text, new, digest_story.articles)
    assert "[Hetq](https://e.com/a_b/2/1) · [APA](https://e.com/(new\\))\n\n*3" in changed
    assert add_source(text, new, [new]) == text, "a story that isn't shown changes nothing"


def test_story_page_lists_every_source():
    sources = ("APA", "Hetq", "tg:a", "BBC World")
    stories = [story(i, f"Title {i}", sources=sources) for i in range(23)]
    pages = [format_story_page("War", stories, p) for p in range(3)]
    assert "page 3 of 3" in pages[2] and "23\\. Title 22" in pages[2]
    assert sum(p.count("[BBC World]") for p in pages) == 23


def test_visible_length_ignores_urls_and_escapes():
    assert visible_length("a\\.b [x](https://e.com/(1\\)) c") == len("a.b [x] c")
