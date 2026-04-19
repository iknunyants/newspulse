"""Unit tests for keyword matching logic."""
from unittest.mock import AsyncMock, MagicMock, patch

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
    """Keywords match as substrings."""
    assert article_matches_keywords("Armenian politics", "", ["Armenian"]) is True


def test_empty_keywords():
    assert article_matches_keywords("Some article", "Some summary", []) is False


def test_empty_text():
    assert article_matches_keywords("", "", ["keyword"]) is False


def test_multiple_keywords_any_match():
    assert article_matches_keywords("Tech news", "", ["politics", "tech"]) is True


def _make_fake_client(response_text: str) -> MagicMock:
    fake_response = MagicMock()
    fake_response.text = response_text
    fake_model = MagicMock()
    fake_model.generate_content = AsyncMock(return_value=fake_response)
    fake_client = MagicMock()
    fake_client.aio.models.generate_content = AsyncMock(return_value=fake_response)
    return fake_client


@pytest.mark.asyncio
async def test_generate_keywords_includes_russian_when_requested():
    fake_client = _make_fake_client('["Armenia", "Армения", "Հայաստան"]')
    with patch("newspulse.matching.keywords.get_client", return_value=fake_client):
        keywords = await generate_keywords("Armenia news", ["en", "ru", "hy"])
    # Verify the prompt sent to Gemini contained Russian and Armenian instructions
    call_args = fake_client.aio.models.generate_content.call_args
    prompt = call_args.kwargs.get("contents") or call_args.args[1]
    assert "Russian (Русский)" in prompt
    assert "Armenian (Հայerén)" in prompt or "Armenian" in prompt
    assert len(keywords) > 0


@pytest.mark.asyncio
async def test_generate_keywords_excludes_russian_when_not_requested():
    fake_client = _make_fake_client('["Armenia", "Հայаstану"]')
    with patch("newspulse.matching.keywords.get_client", return_value=fake_client):
        await generate_keywords("Armenia news", ["en", "hy"])
    call_args = fake_client.aio.models.generate_content.call_args
    prompt = call_args.kwargs.get("contents") or call_args.args[1]
    assert "Russian" not in prompt
    assert "Armenian" in prompt
