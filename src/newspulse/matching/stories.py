"""Recognises articles from different sources that report the same event."""
import json
import logging
import math
import re
from collections import Counter

from newspulse.config import settings
from newspulse.db.models import Article
from newspulse.llm_client import TRUST_THE_TEXT, complete, parse_json
from newspulse.matching.relevance import article_prompt

logger = logging.getLogger(__name__)

# How many earlier stories the LLM compares an article with
_SHORTLIST = 8
_STOPWORDS = frozenset(
    "the and for has have had was were are been that this with from will its his her their "
    "after before into over under about than not but who which while during amid said says "
    "stated announced reported new".split()
)


async def describe_article(article: Article) -> tuple[str, str]:
    """Return (event, summary) for an article.

    The event is one English sentence whatever the article's language, so articles in
    different languages can be compared. The summary is in the article's language.
    Both are empty if the answer is unusable; raises LLMError if there is no answer.
    """
    prompt = (
        f"{article_prompt(article)}\n\n"
        "Return ONLY a JSON object with these keys:\n"
        '"event": the news in one short English sentence with the key names, places and '
        "numbers.\n"
        '"summary": a concise 2-3 sentence summary in the same language as the article.\n'
        f"{TRUST_THE_TEXT}"
    )
    text = await complete(prompt, model=settings.llm_model, temperature=0, max_tokens=1024)
    try:
        answer = parse_json(text)
        event, summary = answer["event"], answer["summary"]
    except (json.JSONDecodeError, KeyError, TypeError):
        logger.error("Unexpected description of %r: %r", article.title, text[:200])
        return "", ""
    return " ".join(str(event).split())[:300], str(summary or "").strip()


def _words(event: str) -> set[str]:
    return {w for w in re.findall(r"\w{3,}", event.lower()) if w not in _STOPWORDS}


def shortlist(event: str, stories: list[tuple[int, str]]) -> list[tuple[int, str]]:
    """The stories sharing the most (and the rarest) words with the event, best first."""
    words = _words(event)
    by_story = [(story, _words(story[1])) for story in stories]
    frequency = Counter(w for _, story_words in by_story for w in story_words)
    scored = []
    for story, story_words in by_story:
        shared = words & story_words
        if len(shared) >= 2:
            score = sum(math.log(1 + len(stories) / frequency[w]) for w in shared)
            scored.append((score, story))
    scored.sort(key=lambda s: s[0], reverse=True)
    return [story for _, story in scored[:_SHORTLIST]]


async def find_same_story(event: str, stories: list[tuple[int, str]]) -> int | None:
    """Return the id of the story that reports the same event, or None.

    stories holds (story_id, event) pairs. Raises LLMError if there is no answer.
    """
    candidates = shortlist(event, stories)
    if not candidates:
        return None
    numbered = "\n".join(f"{i}. {text}" for i, (_, text) in enumerate(candidates, 1))
    prompt = (
        "A reader has already seen these news stories:\n"
        f"{numbered}\n\n"
        f"New article: {event}\n\n"
        "Does the new article report the same news as one of the stories?\n"
        "Same news: the same announcement, statement, decision or incident, told by another "
        "source, in other words or with updated figures (\"Fire kills 10\" and \"Fire death "
        "toll rises to 12\").\n"
        "Different news, even though the subject is shared: the next step of a process "
        "(\"Ceasefire agreed\" and \"Ceasefire takes effect\"), someone else's reaction, "
        "another statement by the same person, a separate incident.\n\n"
        "Return ONLY the number of the story with the same news, or 0 if there is none."
    )
    text = await complete(
        prompt, model=settings.llm_model_stories, temperature=0, max_tokens=512
    )
    match = re.fullmatch(r"\D*(\d+)\D*", text)
    if not match or int(match[1]) > len(candidates):
        logger.error("Unexpected same-story answer: %r", text[:200])
        return None
    return candidates[int(match[1]) - 1][0] if int(match[1]) else None
