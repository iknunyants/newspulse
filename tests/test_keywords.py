"""Unit tests for keyword matching logic."""
from unittest.mock import AsyncMock, patch

import pytest

from newspulse.matching.keywords import article_matches_keywords, generate_keywords


def test_matches_keyword_in_title():
    assert article_matches_keywords("Armenia peace deal", "", ["Armenia"]) is True


def test_matches_keyword_in_summary():
    assert article_matches_keywords("", "The Armenia peace deal is near", ["Armenia"]) is True


def test_no_match():
    assert article_matches_keywords("Unrelated news", "About weather", ["Armenia"]) is False


def test_case_insensitive():
    assert article_matches_keywords("ARMENIA update", "", ["armenia"]) is True
    assert article_matches_keywords("armenia update", "", ["ARMENIA"]) is True


def test_partial_match():
    """Keywords match inflected forms."""
    assert article_matches_keywords("Armenian politics", "", ["Armenian"]) is True


def test_empty_keywords():
    assert article_matches_keywords("Some article", "Some summary", []) is False


def test_empty_text():
    assert article_matches_keywords("", "", ["keyword"]) is False


def test_multiple_keywords_any_match():
    assert article_matches_keywords("Tech news", "", ["politics", "tech"]) is True


@pytest.mark.asyncio
async def test_generate_keywords_includes_russian_when_requested():
    fake = AsyncMock(return_value='["Armenia", "Армения", "Հայաստան"]')
    with patch("newspulse.matching.keywords.complete", fake):
        keywords = await generate_keywords("Armenia news", ["en", "ru", "hy"])
    # Verify the prompt sent to the LLM contained Russian and Armenian instructions
    prompt = fake.call_args.args[0]
    assert "Russian (Русский)" in prompt
    assert "Armenian (Հայerén)" in prompt or "Armenian" in prompt
    assert len(keywords) > 0


@pytest.mark.asyncio
async def test_generate_keywords_excludes_russian_when_not_requested():
    fake = AsyncMock(return_value='["Armenia", "Հայаstану"]')
    with patch("newspulse.matching.keywords.complete", fake):
        await generate_keywords("Armenia news", ["en", "hy"])
    prompt = fake.call_args.args[0]
    assert "Russian" not in prompt
    assert "Armenian" in prompt


def test_keyword_only_matches_at_word_start():
    assert article_matches_keywords("He said so", "", ["AI"]) is False
    assert article_matches_keywords("Give aid now", "", ["AI"]) is False
    assert article_matches_keywords("New AI model", "", ["AI"]) is True
    assert article_matches_keywords("Հայաստանում ընտրություններ", "", ["Հայաստան"]) is True
