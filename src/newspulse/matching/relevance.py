import json
import logging
from typing import TYPE_CHECKING

from newspulse.config import settings
from newspulse.db.models import Article
from newspulse.llm_client import LLMError, complete

if TYPE_CHECKING:
    from newspulse.db.models import Topic

logger = logging.getLogger(__name__)

# How much of the article body is used for matching (keyword filter and LLM)
MATCH_TEXT_CHARS = 1000


class RelevanceUnavailable(Exception):
    """The relevance check gave no answer; the article should be retried later.

    outage is True when the API itself failed (quota, billing, network), so
    further calls in the same cycle would be pointless.
    """

    def __init__(self, message: str, outage: bool) -> None:
        super().__init__(message)
        self.outage = outage


def _as_unavailable(e: Exception) -> RelevanceUnavailable:
    return RelevanceUnavailable(str(e), outage=isinstance(e, LLMError))


async def batch_check_relevance(topic_text: str, articles: list[Article]) -> list[Article]:
    """
    Ask the LLM whether each article is relevant to the topic.
    Processes up to 10 articles per API call.
    Returns the relevant articles. Raises RelevanceUnavailable if there is no answer.
    """
    if not articles:
        return []

    relevant: list[Article] = []
    batch_size = 10
    for i in range(0, len(articles), batch_size):
        relevant.extend(await _check_batch(topic_text, articles[i : i + batch_size]))
    return relevant


async def _check_batch(topic_text: str, articles: list[Article]) -> list[Article]:
    numbered = "\n".join(
        f'{idx + 1}. Title: "{a.title}" | Content: "{(a.content or a.summary)[:MATCH_TEXT_CHARS]}"'
        for idx, a in enumerate(articles)
    )
    prompt = (
        f'Topic to monitor: "{topic_text}"\n\n'
        f"For each article below, reply 'yes' if it is relevant to the topic, "
        f"or 'no' if not. Return ONLY a JSON array of 'yes'/'no' strings "
        f"with exactly {len(articles)} elements.\n\n"
        f"{numbered}\n\n"
        f'Example output: ["yes", "no", "yes"]'
    )
    try:
        text = await complete(
            prompt, model=settings.llm_model, temperature=0.1, max_tokens=128
        )
        text = text.strip()
        if text.startswith("```"):
            text = text.split("```")[1]
            if text.startswith("json"):
                text = text[4:]
        decisions = json.loads(text)
        if isinstance(decisions, list) and len(decisions) == len(articles):
            return [a for a, d in zip(articles, decisions) if str(d).lower().strip() == "yes"]
    except Exception as e:
        raise _as_unavailable(e) from e

    raise RelevanceUnavailable(f"unexpected answer: {text[:200]!r}", outage=False)


async def batch_check_multi_topic_relevance(
    article: Article, topics: list["Topic"]
) -> list["Topic"]:
    """Check one article against multiple topics in a single LLM call.

    Returns the subset of topics the article is relevant to.
    Raises RelevanceUnavailable if there is no answer.
    """
    if not topics:
        return []
    if len(topics) == 1:
        results = await batch_check_relevance(topics[0].topic_text, [article])
        return topics if results else []

    numbered = "\n".join(
        f'{i + 1}. "{t.topic_text}"' for i, t in enumerate(topics)
    )
    snippet = (article.content or article.summary)[:MATCH_TEXT_CHARS]
    article_text = f'Title: "{article.title}" | Content: "{snippet}"'
    prompt = (
        f"Article: {article_text}\n\n"
        f"For each topic below, reply 'yes' if the article is relevant to it, "
        f"or 'no' if not. Return ONLY a JSON array of 'yes'/'no' strings "
        f"with exactly {len(topics)} elements.\n\n"
        f"{numbered}\n\n"
        f'Example output: ["yes", "no", "yes"]'
    )
    try:
        text = await complete(
            prompt,
            model=settings.llm_model,
            temperature=0.1,
            max_tokens=max(128, len(topics) * 8),
        )
        text = text.strip()
        if text.startswith("```"):
            text = text.split("```")[1]
            if text.startswith("json"):
                text = text[4:]
        decisions = json.loads(text)
        if isinstance(decisions, list) and len(decisions) == len(topics):
            return [
                t for t, d in zip(topics, decisions)
                if str(d).lower().strip() == "yes"
            ]
    except Exception as e:
        raise _as_unavailable(e) from e

    raise RelevanceUnavailable(f"unexpected answer: {text[:200]!r}", outage=False)
