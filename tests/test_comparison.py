"""Tests for the temporary comparison of decision models (remove with the module)."""
import datetime
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from newspulse.llm_client import Usage, take_usage
from newspulse.matching import comparison
from tests.test_matching import article, topic

PERPLEXITY, GEMINI = comparison.MODELS


@pytest.fixture
def results(monkeypatch, tmp_path):
    """Turns the comparison on; returns a function that reads the stored lines."""
    later = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1)
    monkeypatch.setattr(comparison, "UNTIL", later)
    monkeypatch.setattr(comparison.settings, "database_path", tmp_path / "x.db")
    path = tmp_path / "relevance-comparison.jsonl"
    take_usage()
    yield lambda: [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []
    comparison._waiting.clear()
    take_usage()


def serve(monkeypatch, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(
        comparison.httpx, "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )


async def test_answers_and_errors_are_stored(monkeypatch, results):
    def handler(request):
        body = json.loads(request.content)
        if body["model"] == GEMINI:
            return httpx.Response(400, text="no")
        assert len(body["questions"]) == 2, "the same topic of two users is asked once"
        assert '"iran"' in body["questions"]["t0"]["instructions"].lower()
        return httpx.Response(200, json={
            "answers": {"t0": {"noul": 0.9}, "t1": {"noul": 0.1}},
            "usage": {"input_tokens": 50, "cost": 0.5},
        })

    serve(monkeypatch, handler)
    comparison.remember(article(7), [topic("Iran"), topic("Russia"), topic("iran ")], {"iran"})
    await comparison.compare()
    await comparison.compare()
    assert results() == [{
        "article_id": 7,
        "topics": ["iran", "russia"],
        "matched": ["iran"],
        "answers": {PERPLEXITY: {"iran": 0.9, "russia": 0.1}, GEMINI: "HTTP 400: no"},
    }], "each article is compared once"
    assert take_usage() == {("relevance test", PERPLEXITY): Usage(1, 50, 0, 0.5)}


async def test_a_failure_does_not_reach_the_news_check(monkeypatch, results):
    monkeypatch.setattr(comparison, "_compare_one", AsyncMock(side_effect=OSError("disk full")))
    comparison.remember(article(), [topic("Iran")], set())
    await comparison.compare()
    assert not comparison._waiting


async def test_it_ends_by_itself(monkeypatch, results):
    monkeypatch.setattr(comparison, "UNTIL", datetime.datetime.now(datetime.timezone.utc))
    comparison.remember(article(), [topic("Iran")], set())
    await comparison.compare()
    assert results() == []
