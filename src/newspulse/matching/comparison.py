"""TEMPORARY: checks for one day how well decision models judge relevance.

They get the same articles and topics as the LLM, after all news is sent, and change nothing
for the users. The answers go to data/relevance-comparison.jsonl. Afterwards remove this
module, its uses in scheduler.py and conftest.py, and its tests.
"""
import asyncio
import datetime
import json
import logging

import httpx

from newspulse.config import settings
from newspulse.db.models import Article, Topic
from newspulse.llm_client import count_usage
from newspulse.matching.relevance import (
    MATCH_TEXT_CHARS,
    RELEVANCE_RULES,
    describe_topic,
    topic_key,
)

logger = logging.getLogger(__name__)

MODELS = ("perplexity/pplx-decider-v1.2", "google/gemini-decision-2")
UNTIL = datetime.datetime(2027, 1, 3, 18, 45, tzinfo=datetime.timezone.utc)
MAX_SECONDS = 60  # per news check
_URL = "https://openrouter.ai/api/v1/decisions"
_AT_ONCE = 5

_waiting: list[tuple[Article, list[Topic], set[str]]] = []


def remember(article: Article, topics: list[Topic], matched: set[str]) -> None:
    """Note what the LLM decided, to ask the other models about it later."""
    if topics and datetime.datetime.now(datetime.timezone.utc) < UNTIL:
        _waiting.append((article, topics, matched))


async def compare() -> None:
    """Ask the decision models about the remembered articles. Never raises an error."""
    items = _waiting[:]
    _waiting.clear()
    if not items:
        return
    slots = asyncio.Semaphore(_AT_ONCE)
    try:
        async with asyncio.timeout(MAX_SECONDS), httpx.AsyncClient(timeout=20) as client:
            await asyncio.gather(*[_compare_one(client, slots, *item) for item in items])
    except Exception as e:
        logger.warning("Comparison of decision models failed: %s: %s", type(e).__name__, e)


async def _compare_one(
    client: httpx.AsyncClient,
    slots: asyncio.Semaphore,
    article: Article,
    all_topics: list[Topic],
    matched: set[str],
) -> None:
    topics = {topic_key(t): describe_topic(t) for t in all_topics}
    answers = await asyncio.gather(*[_ask(client, slots, m, article, topics) for m in MODELS])
    line = {
        "article_id": article.id,
        "topics": list(topics),
        "matched": sorted(matched),
        "answers": dict(zip(MODELS, answers)),
    }
    path = settings.database_path.parent / "relevance-comparison.jsonl"
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(line, ensure_ascii=False) + "\n")


async def _ask(
    client: httpx.AsyncClient,
    slots: asyncio.Semaphore,
    model: str,
    article: Article,
    topics: dict[str, str],
) -> dict[str, float] | str:
    """The probability that the article fits, for each topic. An error is returned as text."""
    payload = {
        "model": model,
        "state": {
            "article_title": article.title,
            "article_text": (article.content or article.summary)[:MATCH_TEXT_CHARS],
            "rules": RELEVANCE_RULES,
        },
        "questions": {
            f"t{i}": {
                "type": "noul",
                "instructions": (
                    f'Is `article_text` about the topic "{text}", according to `rules`, so that '
                    "someone who follows this topic would expect the article in their feed?"
                ),
            }
            for i, text in enumerate(topics.values())
        },
    }
    try:
        async with slots:
            resp = await client.post(
                _URL,
                json=payload,
                headers={"Authorization": f"Bearer {settings.openrouter_api_key}"},
            )
        if resp.status_code != 200:
            return f"HTTP {resp.status_code}: {resp.text[:200]}"
        data = resp.json()
        used = data.get("usage") or {}
        count_usage(
            "relevance test", model,
            {"prompt_tokens": used.get("input_tokens"), "cost": used.get("cost")},
        )
        return {key: data["answers"][f"t{i}"]["noul"] for i, key in enumerate(topics)}
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
        return f"{type(e).__name__}: {e}"
