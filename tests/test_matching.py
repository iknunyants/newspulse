"""Tests for the LLM steps: relevance, story matching and digest ranking."""
from unittest.mock import AsyncMock

import pytest

from newspulse import digest
from newspulse.db.models import Article, Topic
from newspulse.llm_client import LLMError
from newspulse.matching import relevance, stories
from newspulse.matching.relevance import RelevanceUnavailable


def article(id=1, title="Title", source="BBC World", **kw):
    return Article(id, str(id), source, title, f"https://e.com/{id}", "", None, "", **kw)


@pytest.fixture
def answer(monkeypatch):
    """Sets what the LLM returns; the mock is returned to inspect the prompt."""
    def set_answer(value):
        fake = AsyncMock(side_effect=[value])
        for module in (relevance, stories, digest):
            monkeypatch.setattr(module, "complete", fake)
        return fake
    return set_answer


async def test_relevant_topics_by_number(answer):
    fake = answer("```json\n[2]\n```")
    found = await relevance.find_relevant_topics(article(), ["Iran", "AI  in Armenia", "iran "])
    assert found == {"ai in armenia"}
    prompt = fake.await_args.args[0]
    assert "2. AI in Armenia" in prompt and "3." not in prompt, "duplicates are asked once"


async def test_no_topics_needs_no_call(answer):
    fake = answer("[]")
    assert await relevance.find_relevant_topics(article(), []) == set()
    fake.assert_not_awaited()


@pytest.mark.parametrize("reply,outage", [
    (LLMError("HTTP 402: credits depleted"), True),
    ("", False),
    ("[3]", False),
    ("[true]", False),
    ('{"1": "yes"}', False),
])
async def test_relevance_failure_raises(answer, reply, outage):
    answer(reply)
    with pytest.raises(RelevanceUnavailable) as exc:
        await relevance.find_relevant_topics(article(), ["a", "b"])
    assert exc.value.outage is outage


async def test_describe_article(answer):
    answer('{"event": "A\\n happened.", "summary": " Ա. "}')
    assert await stories.describe_article(article()) == ("A happened.", "Ա.")


@pytest.mark.parametrize("reply", ["sorry", "[]", '{"event": "x"}'])
async def test_unusable_description_is_empty(answer, reply):
    answer(reply)
    assert await stories.describe_article(article()) == ("", "")


STORIES = [
    (10, "Turkey and Armenia open the Margara border crossing."),
    (20, "The Central Bank of Armenia keeps its rate at 6.5%."),
    (30, "A flood kills 10 people in Spain."),
]


def test_shortlist_ranks_by_shared_rare_words():
    event = "Armenia and Turkey reopen Margara crossing after 30 years."
    assert [i for i, _ in stories.shortlist(event, STORIES)] == [10]


@pytest.mark.parametrize("reply,expected", [
    ("1", 10), ("**1**", 10), ("0", None), ("7", None), ("none", None),
])
async def test_find_same_story(answer, reply, expected):
    answer(reply)
    assert await stories.find_same_story("Margara crossing opens.", STORIES) == expected


async def test_unrelated_event_needs_no_call(answer):
    fake = answer("1")
    assert await stories.find_same_story("Arsenal beat Chelsea.", STORIES) is None
    fake.assert_not_awaited()


def queue():
    def topic(text):
        return Topic(1, 1, text, True, "")
    return [
        (article(1, "One", story_id=1), [topic("Iran")]),
        (article(2, "Two", story_id=2), [topic("Iran")]),
        (article(3, "Two again", "APA", story_id=2), [topic("Iran"), topic("Russia")]),
        (article(4, "Before stories existed"), [topic("Russia")]),
    ]


def test_group_stories():
    grouped = digest.group_stories(queue())
    assert [[a.id for a in s.articles] for s in grouped] == [[1], [2, 3], [4]]
    assert grouped[1].topic_texts == ["Iran", "Russia"]


@pytest.mark.parametrize("reply,expected", [
    # Before ranking the order is 2, 1, 4 (most sources first)
    ("[3, 1, 2]", [4, 2, 1]),
    ("[2, 2, 9]", [1, 2, 4]),
    ("sorry", [2, 1, 4]),
    ("5", [2, 1, 4]),
    (LLMError("HTTP 402"), [2, 1, 4]),
])
async def test_rank_stories_never_loses_one(answer, reply, expected):
    answer(reply)
    ranked = await digest.rank_stories(digest.group_stories(queue()))
    assert [s.articles[0].id for s in ranked] == expected
