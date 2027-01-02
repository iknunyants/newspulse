"""Helps users phrase a topic: suggests a name and description, and previews its news."""
import asyncio
import json
import logging
from dataclasses import dataclass, field

from newspulse.config import settings
from newspulse.db.models import Article, Topic
from newspulse.llm_client import LLMError, complete, parse_json
from newspulse.matching.relevance import (
    RELEVANCE_RULES,
    RelevanceUnavailable,
    describe_topic,
    find_relevant_topics,
)

logger = logging.getLogger(__name__)

MAX_NAME = 60
MAX_SCOPE = 250

# A preview looks for this many headlines at most, and checks the newest of them closely
MAX_CANDIDATES = 40
CHECKED_CANDIDATES = 10


@dataclass
class TopicProposal:
    name: str
    scope: str  # one sentence: what news belongs to the topic
    covered_by: str | None = None  # a topic the user has that includes all of this one
    covers: list[str] = field(default_factory=list)  # topics that this one includes


async def propose_topic(
    request: str, existing: list[Topic], previous: TopicProposal | None = None, change: str = ""
) -> TopicProposal:
    """Turn a user's words into a topic, or adapt the previous proposal to their change.

    Raises LLMError if there is no usable answer.
    """
    numbered = "\n".join(f"{i}. {describe_topic(t)}" for i, t in enumerate(existing, 1))
    wish = f"A user of a news alert bot wants to follow a topic. They wrote: \"{request}\"\n"
    if previous:
        wish += (
            f"You suggested the name \"{previous.name}\" and the description "
            f"\"{previous.scope}\". They want this change: \"{change}\"\n"
        )
    prompt = (
        f"{wish}\n"
        f"Topics they already follow:\n{numbered or '(none)'}\n\n"
        "Later, every news article is compared with the name and description of the topic. "
        "Write both in the same language and alphabet as the user's own words.\n\n"
        "Return ONLY a JSON object with these keys:\n"
        '"name": a short, clear name for the topic, up to 5 words. Fix spelling '
        "mistakes, but keep the meaning and don't add subjects.\n"
        '"scope": what news belongs to the topic, in one sentence of up to 30 words. '
        "Mention the main kinds of news that someone who writes these words "
        "expects, as examples and not as a complete list. Exclude something only if the user "
        "asked for that. Start directly with the content, without \"News about\".\n"
        '"covered_by": the number of a topic they already follow that includes everything in '
        "the new one, or 0.\n"
        '"covers": a JSON array with the numbers of the topics they already follow that the '
        "new one includes completely, or []."
    )
    text = await complete(
        prompt, purpose="new topic", model=settings.llm_model_stories, temperature=0, max_tokens=600
    )
    try:
        answer = parse_json(text)
        name, scope = (" ".join(str(answer[k] or "").split()) for k in ("name", "scope"))
        numbers = [answer.get("covered_by"), *(answer.get("covers") or [])]
    except (json.JSONDecodeError, KeyError, TypeError, AttributeError) as e:
        raise LLMError(f"unexpected topic proposal: {text[:200]!r}") from e
    if not name or not scope or len(name) > MAX_NAME or len(scope) > MAX_SCOPE:
        raise LLMError(f"unusable topic proposal: {text[:200]!r}")
    covered_by, *covers = [
        existing[n - 1].topic_text if type(n) is int and 1 <= n <= len(existing) else None
        for n in numbers
    ]
    return TopicProposal(
        name, scope, covered_by, [c for c in dict.fromkeys(covers) if c and c != covered_by]
    )


@dataclass
class TopicPreview:
    articles: list[Article]  # some that the topic would have brought, latest first
    count: int  # how many there were in all
    exact: bool  # False if the count is only an estimate


async def preview_topic(topic: Topic, articles: list[Article]) -> TopicPreview:
    """Find out which of the articles, latest first, the topic would have brought.

    One call over all headlines finds candidates; the newest then go through the check
    that decides about real alerts. Raises LLMError if there is no usable answer.
    """
    if not articles:
        return TopicPreview([], 0, True)
    numbered = "\n".join(f"{i}. {(a.event or a.title)[:200]}" for i, a in enumerate(articles, 1))
    prompt = (
        f"You filter news for a reader who follows this topic:\n{describe_topic(topic)}\n\n"
        f"Recent headlines, in any language, latest first:\n{numbered}\n\n"
        "Which of them are about the topic? A headline counts only if someone following the "
        f"topic would expect it in their feed:\n{RELEVANCE_RULES}\n"
        "Return ONLY a JSON array with the numbers of the matching headlines, or [] if none "
        f"match. If more than {MAX_CANDIDATES} match, return only the first {MAX_CANDIDATES}."
    )
    text = await complete(
        prompt, purpose="topic preview", model=settings.llm_model_fallback,  # a long list
        temperature=0, max_tokens=1000,
    )
    try:
        found = [
            articles[n - 1] for n in dict.fromkeys(parse_json(text))
            if type(n) is int and 1 <= n <= len(articles)
        ][:MAX_CANDIDATES]
    except (json.JSONDecodeError, TypeError) as e:
        raise LLMError(f"unexpected topic preview: {text[:200]!r}") from e
    checked = found[:CHECKED_CANDIDATES]
    try:
        answers = await asyncio.gather(*[find_relevant_topics(a, [topic]) for a in checked])
    except RelevanceUnavailable as e:
        raise LLMError(str(e)) from e
    relevant = [a for a, answer in zip(checked, answers) if answer]
    exact = len(found) == len(checked)
    count = len(relevant) if exact else round(len(found) * len(relevant) / len(checked))
    return TopicPreview(relevant, count, exact)
