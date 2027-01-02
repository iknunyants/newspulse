"""Recognises articles from different sources that report the same event."""
import json
import logging
import math
import re
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass, field

from newspulse.config import settings
from newspulse.db.models import Article
from newspulse.llm_client import TRUST_THE_TEXT, complete, parse_json
from newspulse.matching.relevance import article_prompt
from newspulse.translation import ENGLISH_NAMES, text_language

logger = logging.getLogger(__name__)

# How many earlier stories the LLM compares an article with
_SHORTLIST = 8
_STOPWORDS = frozenset(
    "the and for has have had was were are been that this with from will its his her their "
    "after before into over under about than not but who which while during amid said says "
    "stated announced reported new".split()
)


@dataclass
class Description:
    # The news in one English sentence, so that articles in any language can be compared
    event: str = ""
    # In the article's language, or in the first one of the translations if no reader
    # needs the original
    summary: str = ""
    translations: dict[str, tuple[str, str]] = field(default_factory=dict)  # (title, summary)


async def describe_article(
    article: Article, translate_to: Collection[str] = (), original: bool = True
) -> Description:
    """Summarise an article for its readers.

    translate_to are the languages of readers who can't read the original; original tells
    whether others can. Writing in their languages right away saves translating later.
    The description is empty if the answer is unusable; raises LLMError if there is none.
    """
    keys = [
        '"event": the news in one short English sentence with the key names, places and numbers.'
    ]
    original = original or not translate_to
    if original:
        # Named, because the LLM can take an English article about Turkey for a Turkish one
        code = text_language(f"{article.title} {article.content}")
        language = ENGLISH_NAMES.get(code, "the language of the article")
        keys.append(f'"summary": a concise 2-3 sentence summary in {language}.')
    for code in translate_to:
        language = ENGLISH_NAMES[code]
        keys += [
            f'"title_{code}": the article title translated into {language}, as a {language} news '
            "agency would write it. Keep every fact, number, emoji and attribution, and add "
            "nothing.",
            f'"summary_{code}": a concise 2-3 sentence summary in {language}.',
        ]
    prompt = (
        f"{article_prompt(article)}\n\n"
        "Return ONLY a JSON object with these keys:\n" + "\n".join(keys) + f"\n{TRUST_THE_TEXT}"
    )
    text = await complete(
        prompt, purpose="description", model=settings.llm_model, temperature=0, max_tokens=1024
    )
    try:
        answer = {k: " ".join(str(v or "").split()) for k, v in parse_json(text).items()}
        event, summary = answer["event"], answer["summary"] if original else ""
        translations = {c: (answer[f"title_{c}"], answer[f"summary_{c}"]) for c in translate_to}
    except (json.JSONDecodeError, KeyError, AttributeError):
        logger.error("Unexpected description of %r: %r", article.title, text[:200])
        return Description()
    translations = {c: texts for c, texts in translations.items() if all(texts)}
    if not original and translations:
        summary = next(iter(translations.values()))[1]
    return Description(event[:300], summary, translations)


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
        prompt, purpose="same story", model=settings.llm_model_stories, temperature=0,
        max_tokens=512,
    )
    match = re.fullmatch(r"\D*(\d+)\D*", text)
    if not match or int(match[1]) > len(candidates):
        logger.error("Unexpected same-story answer: %r", text[:200])
        return None
    return candidates[int(match[1]) - 1][0] if int(match[1]) else None
