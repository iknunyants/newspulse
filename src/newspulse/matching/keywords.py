import json
import logging

from google.genai import types

from newspulse.config import settings
from newspulse.gemini_client import get_client

logger = logging.getLogger(__name__)


_LANG_NAMES: dict[str, str] = {
    "en": "English",
    "hy": "Armenian (Հայերեն)",
    "ru": "Russian (Русский)",
    "ar": "Arabic (العربية)",
    "fr": "French",
    "de": "German",
    "es": "Spanish",
}


async def generate_keywords(topic_text: str, languages: list[str] | None = None) -> list[str]:
    """Use Gemini to generate search keywords for a topic.

    Pass the user's selected language codes so the prompt produces keyword
    variants in each language (e.g. Cyrillic for ru, Armenian script for hy).
    """
    langs = languages or ["en", "hy"]
    lang_list = ", ".join(_LANG_NAMES.get(c, c) for c in langs)
    prompt = (
        f'Given the news monitoring topic: "{topic_text}"\n\n'
        "Generate a JSON array of 20-30 keywords and short phrases that would appear "
        "in relevant news articles. Include variations, abbreviations, related terms, "
        "and names of key people/places/organizations related to this topic.\n\n"
        f"IMPORTANT: Generate keywords in ALL of the following languages: {lang_list}. "
        "Distribute keywords roughly evenly across these languages. "
        "For proper nouns (people, places, organizations), include the native-script "
        "spelling in EVERY listed language.\n\n"
        "Be inclusive — it is better to cast a wide net.\n"
        "Return ONLY a valid JSON array of strings, no explanation."
    )
    client = get_client()
    try:
        response = await client.aio.models.generate_content(
            model=settings.gemini_model_keywords,
            contents=prompt,
            config=types.GenerateContentConfig(temperature=0.3),
        )
        text = response.text.strip()
        if text.startswith("```"):
            text = text.split("```")[1]
            if text.startswith("json"):
                text = text[4:]
        keywords = json.loads(text)
        if isinstance(keywords, list):
            return [str(k).strip() for k in keywords if k]
    except Exception as e:
        logger.error("Keyword generation failed for topic %r: %s", topic_text, e)
    # Fallback: split topic into words
    return [w for w in topic_text.split() if len(w) > 2]


def article_matches_keywords(title: str, summary: str, keywords: list[str]) -> bool:
    """Fast case-insensitive keyword pre-filter."""
    text = (title + " " + summary).lower()
    return any(kw.lower() in text for kw in keywords)
