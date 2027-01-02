"""Translates news for users who don't speak its language."""
import asyncio
import dataclasses
import logging

from newspulse.config import settings
from newspulse.db.models import Article
from newspulse.db.repository import Repository
from newspulse.formatting import extract_summary
from newspulse.llm_client import TRUST_THE_TEXT, LLMError, complete, parse_json

logger = logging.getLogger(__name__)

# Languages a user can speak, with their names on buttons. Each needs a script of its own
# for text_language() to recognise it.
SPOKEN_LANGUAGES = {"en": "English", "hy": "Հայերեն", "ru": "Русский"}
ENGLISH_NAMES = {"en": "English", "hy": "Armenian", "ru": "Russian"}

_BATCH = 20  # texts per LLM call
_TIMEOUT = 40  # seconds


def text_language(text: str) -> str | None:
    """Language of a text, judged by its letters. None if it has none."""
    counts = {
        "hy": sum("\u0531" <= c <= "\u0587" for c in text),
        "ru": sum("\u0400" <= c <= "\u04ff" for c in text),
        "en": sum(c.isascii() and c.isalpha() for c in text),
    }
    language = max(counts, key=counts.get)
    return language if counts[language] else None


def translation_target(text: str, spoken: list[str]) -> str | None:
    """Language to translate a text into for a user, or None if they can read it as it is."""
    if not spoken or text_language(text) in (None, *spoken):
        return None
    return spoken[0]


async def translate_texts(repo: Repository, texts: list[str], spoken: list[str]) -> dict[str, str]:
    """Translate the texts that are in none of the spoken languages into the first of them.

    Returns {text: translation}. Texts that need no translation are left out, and so are
    those that couldn't be translated: better the original than nothing.
    """
    foreign = [t for t in dict.fromkeys(texts) if translation_target(t, spoken)]
    if not foreign:
        return {}
    done = await repo.get_translations(foreign, spoken[0])
    missing = [t for t in foreign if t not in done]
    batches = [missing[i : i + _BATCH] for i in range(0, len(missing), _BATCH)]
    for new in await asyncio.gather(*[_translate(batch, spoken[0]) for batch in batches]):
        await repo.save_translations(new, spoken[0])
        done |= new
    return done


async def _translate(texts: list[str], target: str) -> dict[str, str]:
    language = ENGLISH_NAMES[target]
    numbered = "\n".join(f"{i}. {' '.join(t.split())}" for i, t in enumerate(texts, 1))
    prompt = (
        f"Translate these news texts into {language}:\n{numbered}\n\n"
        f"Write as a {language} news agency would: natural and correct, with the usual "
        f"{language} spelling of names. Keep every fact, number, emoji and attribution, and "
        f"add nothing. {TRUST_THE_TEXT}\n\n"
        f"Return ONLY a JSON array of {len(texts)} strings, in the same order."
    )
    try:
        async with asyncio.timeout(_TIMEOUT):
            text = await complete(
                prompt, purpose="translation", model=settings.llm_model, temperature=0,
                max_tokens=500 * len(texts) + 500,
            )
        answer = parse_json(text)
        if not isinstance(answer, list) or len(answer) != len(texts):
            raise ValueError(f"unexpected answer: {text[:200]!r}")
    except (LLMError, TimeoutError, ValueError) as e:
        logger.error("Could not translate %d texts into %s: %s", len(texts), language, e)
        return {}
    return {t: a.strip() for t, a in zip(texts, answer) if isinstance(a, str) and a.strip()}


async def translate_articles(
    repo: Repository, articles: list[Article], spoken: list[str], summaries: bool = False
) -> list[Article]:
    """Copies of the articles with the title (and summary) in a language the user speaks."""
    bodies = [extract_summary(a.summary or a.content) if summaries else "" for a in articles]
    done = await translate_texts(repo, [a.title for a in articles] + bodies, spoken)
    return [
        dataclasses.replace(
            a,
            title=done.get(a.title, a.title),
            summary=done.get(body, a.summary),
            translated_from=ENGLISH_NAMES[text_language(a.title if a.title in done else body)],
        )
        if a.title in done or body in done
        else a
        for a, body in zip(articles, bodies)
    ]


async def translate_titles(
    repo: Repository, titles: dict[int, str], spoken: list[str]
) -> dict[int, str]:
    """Thread titles by ID, which are in English, in a language the user speaks."""
    done = await translate_texts(repo, list(titles.values()), spoken)
    return {i: done.get(title, title) for i, title in titles.items()}
