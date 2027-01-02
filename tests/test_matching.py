"""Tests for the LLM steps: relevance, story matching and digest ranking."""
from unittest.mock import AsyncMock

import pytest

from newspulse import digest, translation
from newspulse.db.models import Article, Thread, Topic
from newspulse.llm_client import TRUST_THE_TEXT, LLMError
from newspulse.matching import relevance, stories, threads, topics
from newspulse.matching.relevance import RelevanceUnavailable


def topic(text, scope=""):
    return Topic(1, 1, text, True, "", scope=scope)


def article(id=1, title="Title", source="BBC World", **kw):
    return Article(id, str(id), source, title, f"https://e.com/{id}", "", None, "", **kw)


@pytest.fixture
def answer(monkeypatch):
    """Sets what the LLM returns; the mock is returned to inspect the prompt."""
    def set_answer(value):
        fake = AsyncMock(side_effect=[value])
        for module in (relevance, stories, threads, topics, digest):
            monkeypatch.setattr(module, "complete", fake)
        return fake
    return set_answer


async def test_relevant_topics_by_number(answer):
    fake = answer("```json\n[2]\n```")
    ai = topic("AI  in Armenia")
    found = await relevance.find_relevant_topics(article(), [topic("Iran"), ai, topic("iran ")])
    assert found == {relevance.topic_key(ai)}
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
        await relevance.find_relevant_topics(article(), [topic("a"), topic("b")])
    assert exc.value.outage is outage


async def test_describe_article(answer):
    fake = answer('{"event": "A\\n happened.", "summary": " Ա. "}')
    assert await stories.describe_article(article()) == stories.Description("A happened.", "Ա.")
    assert "title_" not in fake.await_args.args[0]


@pytest.mark.parametrize("title,content,language", [
    ("Erdoğan və Əliyev meet in Baku", "The presidents spoke.", "English"),
    ("Կամուրջ", "Նոր կամուրջ է բացվել", "Armenian"),
    ("🇦🇲 2027", "", "the language of the article"),
])
async def test_summary_language_is_named(answer, title, content, language):
    fake = answer('{"event": "E", "summary": "S"}')
    await stories.describe_article(article(title=title, content=content))
    assert f"sentence summary in {language}." in fake.await_args.args[0]


async def test_describe_article_for_readers_of_other_languages(answer):
    reply = '{"event": "E", "title_en": "T", "summary_en": "S", "title_ru": "Т", "summary_ru": ""}'
    fake = answer(reply)
    found = await stories.describe_article(article(), ["en", "ru"], original=False)
    assert found == stories.Description("E", "S", {"en": ("T", "S")}), "no unusable Russian"
    assert '"summary"' not in fake.await_args.args[0], "nobody needs the original language"

    answer('{"event": "E", "summary": "Ա.", "title_en": "T", "summary_en": "S"}')
    found = await stories.describe_article(article(), ["en"])
    assert found == stories.Description("E", "Ա.", {"en": ("T", "S")})


@pytest.mark.parametrize("reply", ["sorry", "[]", '{"event": "x"}'])
async def test_unusable_description_is_empty(answer, reply):
    for languages in ([], ["en"]):
        answer(reply)
        found = await stories.describe_article(article(), languages, original=not languages)
        assert found == stories.Description()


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


async def test_prompts_that_retell_news_trust_the_text(answer, monkeypatch):
    """Otherwise the LLM replaces new facts, such as who leads a country, with outdated ones."""
    for languages in ([], ["ru"]):
        fake = answer('{"event": "E", "summary": "S"}')
        await stories.describe_article(article(), languages, original=not languages)
        assert fake.await_args.args[0].endswith(TRUST_THE_TEXT), "it covers all keys"
    fake = answer('{"overview": "x", "top": []}')
    await digest.summarise_thread(
        digest.DigestThread(1, "War", digest.group_stories(queue())), "Armenian"
    )
    assert TRUST_THE_TEXT in fake.await_args.args[0]
    fake = answer('["T"]')
    monkeypatch.setattr(translation, "complete", fake)
    await translation._translate(["Թ"], "en")
    assert TRUST_THE_TEXT in fake.await_args.args[0]


async def test_known_stories_come_last(answer):
    stories = digest.group_stories(queue())
    known = stories[0].articles[0].story_id or stories[0].articles[0].id
    numbers = list(range(1, len(stories) + 1))

    answer(str(numbers))
    ranked = await digest.rank_stories(digest.group_stories(queue(), {known}))
    assert [s.told for s in ranked] == [False] * (len(stories) - 1) + [True]

    overview = f'{{"overview": "x", "top": {numbers}}}'
    fake = answer(overview)
    thread = digest.DigestThread(1, "War", digest.group_stories(queue(), {known}))
    await digest.summarise_thread(thread, "Armenian")
    assert [s.told for s in thread.stories] == [False] * (len(stories) - 1) + [True]
    assert fake.await_args.args[0].count("[known]") == 2, "the story and the rule about it"

    fake = answer(overview)
    everything = {s.articles[0].story_id or s.articles[0].id for s in stories}
    thread = digest.DigestThread(1, "War", digest.group_stories(queue(), everything))
    await digest.summarise_thread(thread, "Armenian")
    assert "[known]" not in fake.await_args.args[0], "there is nothing else to tell"


THREADS = [Thread(7, "War", ["It starts"]), Thread(8, "Election")]


@pytest.mark.parametrize("reply,expected", [
    ('{"thread": 2, "title": "", "major": true}', (8, "", True)),
    ('{"thread": 0, "title": " Big  flood ", "major": false}', (None, "Big flood", False)),
    ('{"thread": 9, "title": "Flood"}', (None, "Flood", False)),
    ('{"thread": true, "title": "", "major": "yes"}', (None, "It rains.", False)),
    ("sorry", (None, "It rains.", False)),
    ("[]", (None, "It rains.", False)),
])
async def test_place_story(answer, reply, expected):
    fake = answer(reply)
    place = await threads.place_story("It rains.", THREADS)
    assert (place.thread_id, place.title, place.major) == expected
    assert "1. War\n   - major news so far: It starts\n2. Election" in fake.await_args.args[0]


def test_only_threads_with_enough_stories_are_combined():
    items = [
        (article(i, f"T{i}", story_id=i, thread_id=thread), [Topic(1, 1, "Iran", True, "")])
        for i, thread in enumerate([1, 2, 1, None, 1, 2, 3, 3, 3], 1)
    ]
    entries = digest.group_threads(digest.group_stories(items), {1: "War", 2: "Election"})
    assert [[a.id for a in e.articles] for e in entries] == [
        [1, 3, 5], [2], [4], [6], [7], [8], [9]  # thread 3 has no title any more
    ]


@pytest.mark.parametrize("reply,overview,order", [
    ('{"overview": "New.", "top": [3, 3, 9]}', "New.", [4, 2, 1]),
    ("sorry", "", [2, 1, 4]),
    ('{"overview": "New.", "top": null}', "", [2, 1, 4]),
    (LLMError("HTTP 402"), "", [2, 1, 4]),
])
async def test_summarise_thread_never_loses_a_story(answer, reply, overview, order):
    fake = answer(reply)
    thread = digest.DigestThread(1, "War", digest.group_stories(queue()))
    await digest.summarise_thread(thread, "Armenian")
    assert thread.overview == overview
    assert [s.articles[0].id for s in thread.stories] == order
    assert "in Armenian" in fake.await_args.args[0]


@pytest.mark.parametrize("reply,expected", [
    ('{"wrong": true, "name": " Big  war"}', "Big war"),
    ('{"wrong": false, "name": "Big war"}', "Strike"),
    ('{"wrong": true, "name": ""}', "Strike"),
    ("Big war", "Strike"),
    (LLMError("HTTP 402"), "Strike"),
])
async def test_improve_title(answer, reply, expected):
    fake = answer(reply)
    assert await threads.improve_title("Strike", ["A strike.", "A war."]) == expected
    assert "- A strike.\n- A war." in fake.await_args.args[0]


async def test_same_name_with_another_scope_is_another_topic(answer):
    fake = answer("[2]")
    wide, narrow = topic("Iran"), topic("Iran", "only sanctions")
    found = await relevance.find_relevant_topics(article(), [wide, narrow])
    assert found == {relevance.topic_key(narrow)} and relevance.topic_key(wide) not in found
    assert "1. Iran\n2. Iran (only sanctions)" in fake.await_args.args[0]


FOLLOWED = [topic("Iran", "all news"), topic("War in Iran"), topic("Aviation")]


async def test_propose_topic(answer):
    fake = answer(
        '{"name": " Middle  East", "scope": "Wars.", "covered_by": 0, "covers": [1, 2, 2, 9]}'
    )
    proposal = await topics.propose_topic("midle east", FOLLOWED)
    assert proposal == topics.TopicProposal("Middle East", "Wars.", None, ["Iran", "War in Iran"])
    assert "1. Iran (all news)\n2. War in Iran" in fake.await_args.args[0]


async def test_change_of_a_proposal_mentions_the_first_one(answer):
    fake = answer('{"name": "X", "scope": "Deals.", "covered_by": 3}')
    first = topics.TopicProposal("X", "Everything.")
    proposal = await topics.propose_topic("x", FOLLOWED, first, "only deals")
    assert proposal.covered_by == "Aviation" and proposal.covers == []
    prompt = fake.await_args.args[0]
    assert "Everything." in prompt and "only deals" in prompt


@pytest.mark.parametrize("reply", [
    "sorry", "[]", '{"name": "X"}', '{"name": "", "scope": "x"}',
    '{"name": "X", "scope": "%s"}' % ("x" * 300), LLMError("HTTP 402"),
])
async def test_unusable_proposal_raises(answer, reply):
    answer(reply)
    with pytest.raises(LLMError):
        await topics.propose_topic("x", [])


@pytest.mark.parametrize("candidates,relevant,count,exact", [
    ([1, 3, 3, 99], {1}, 1, True),
    ([], set(), 0, True),
    (list(range(1, 31)), {1, 2, 3, 4, 5}, 15, False),
])
async def test_preview_counts_what_the_real_check_accepts(
    answer, monkeypatch, candidates, relevant, count, exact
):
    answer(str(candidates))

    async def check(article, all_topics):
        return {"x"} if article.id in relevant else set()

    monkeypatch.setattr(topics, "find_relevant_topics", check)
    preview = await topics.preview_topic(topic("x"), [article(i) for i in range(1, 41)])
    assert {a.id for a in preview.articles} == relevant
    assert (preview.count, preview.exact) == (count, exact)


async def test_preview_without_news_needs_no_call(answer):
    fake = answer("[1]")
    assert (await topics.preview_topic(topic("x"), [])).count == 0
    fake.assert_not_awaited()
