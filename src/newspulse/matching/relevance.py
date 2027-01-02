"""Decides which topics an article is relevant to."""
import json
import logging

from newspulse.config import settings
from newspulse.db.models import Article, Topic
from newspulse.llm_client import LLMError, complete, parse_json

logger = logging.getLogger(__name__)

# How much of the article body is sent to the LLM
MATCH_TEXT_CHARS = 1000


RELEVANCE_RULES = (
    "- The topic must be a main subject of the article. A passing mention, a "
    "person's nationality or the location of an unrelated event is not enough.\n"
    "- A topic that combines two subjects, like \"X and Y\" or \"X in Y\", needs "
    "both of them in the article.\n"
    "- A topic that is a country covers its politics, economy, wars, diplomacy and "
    "society. A topic that is a person covers what they say and do, and reactions "
    "to it.\n"
    "- Some topics have a description in brackets. It only gives examples: an article that "
    "fits the name of the topic counts even if the description doesn't mention its kind of "
    "news. Only what the description explicitly excludes doesn't count.\n"
)


class RelevanceUnavailable(Exception):
    """The LLM gave no usable answer; the article should be retried later.

    outage is True when the API itself failed (quota, billing, network), so
    further calls in the same cycle would be pointless.
    """

    def __init__(self, message: str, outage: bool) -> None:
        super().__init__(message)
        self.outage = outage


def describe_topic(topic: Topic) -> str:
    name = " ".join(topic.topic_text.split())
    return f"{name} ({topic.scope})" if topic.scope else name


def topic_key(topic: Topic) -> str:
    """Topics that differ only in case or spacing are checked once."""
    return describe_topic(topic).casefold()


def article_prompt(article: Article) -> str:
    text = (article.content or article.summary)[:MATCH_TEXT_CHARS]
    return f"Article title: {article.title}\nArticle text: {text}"


async def find_relevant_topics(article: Article, all_topics: list[Topic]) -> set[str]:
    """Check one article against all topics in a single LLM call.

    Returns the topic_key of each relevant topic. Raises RelevanceUnavailable if
    there is no answer.
    """
    topics = list({topic_key(t): describe_topic(t) for t in all_topics}.items())
    if not topics:
        return set()

    numbered = "\n".join(f"{i}. {text}" for i, (_, text) in enumerate(topics, 1))
    prompt = (
        "You filter news for readers who follow topics. The article can be in any "
        "language.\n\n"
        f"{article_prompt(article)}\n\n"
        f"Topics:\n{numbered}\n\n"
        "Which topics is this article about? A topic counts only if someone following it "
        f"would expect this article in their feed:\n{RELEVANCE_RULES}\n"
        "Return ONLY a JSON array with the numbers of the matching topics, for example "
        "[2, 5], or [] if none match."
    )
    try:
        text = await complete(
            prompt, purpose="relevance", model=settings.llm_model, temperature=0, max_tokens=256
        )
    except LLMError as e:
        raise RelevanceUnavailable(str(e), outage=True) from e
    try:
        numbers = parse_json(text)
    except json.JSONDecodeError:
        numbers = None
    if not isinstance(numbers, list) or not all(
        type(n) is int and 1 <= n <= len(topics) for n in numbers
    ):
        raise RelevanceUnavailable(f"unexpected answer: {text[:200]!r}", outage=False)
    return {topics[n - 1][0] for n in numbers}
