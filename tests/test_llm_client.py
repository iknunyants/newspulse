"""Tests for the OpenRouter client against a fake HTTP transport."""
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from newspulse import llm_client
from newspulse.llm_client import LLMError, complete

OK = httpx.Response(200, json={"choices": [{"message": {"content": "hi"}}]})


@pytest.fixture
def api(monkeypatch):
    """Queue of responses (or exceptions) to serve; returns (queue, received requests)."""
    queue, requests = [], []

    def handler(request):
        requests.append(request)
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    real = httpx.AsyncClient
    monkeypatch.setattr(
        llm_client.httpx, "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )
    monkeypatch.setattr(llm_client.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(llm_client.settings, "openrouter_api_key", "test-key")
    return queue, requests


async def ask():
    return await complete("q", model="google/x", temperature=0.1, max_tokens=5)


async def test_request_and_answer(api):
    queue, requests = api
    queue.append(OK)
    assert await ask() == "hi"
    assert str(requests[0].url) == "https://openrouter.ai/api/v1/chat/completions"
    assert requests[0].headers["authorization"] == "Bearer test-key"
    assert json.loads(requests[0].content) == {
        "model": "google/x",
        "messages": [{"role": "user", "content": "q"}],
        "temperature": 0.1,
        "max_tokens": 5,
    }


@pytest.mark.parametrize("failure", [
    httpx.Response(429, text="slow down"),
    httpx.ConnectError("no network"),
    httpx.Response(200, json={"error": {"code": 502, "message": "provider down"}}),
])
async def test_temporary_failure_is_retried(api, failure):
    queue, requests = api
    queue += [failure, OK]
    assert await ask() == "hi"
    assert len(requests) == 2


async def test_gives_up_after_four_attempts(api):
    queue, requests = api
    queue += [httpx.Response(503) for _ in range(5)]
    with pytest.raises(LLMError):
        await ask()
    assert len(requests) == 4


@pytest.mark.parametrize("failure", [
    httpx.Response(401, text="bad key"),
    httpx.Response(402, text="no credits"),
    httpx.Response(200, text="not json"),
    httpx.Response(200, json={"choices": []}),
])
async def test_permanent_failure_is_not_retried(api, failure):
    queue, requests = api
    queue += [failure, OK]
    with pytest.raises(LLMError):
        await ask()
    assert len(requests) == 1


async def test_empty_content_is_empty_string(api):
    api[0].append(httpx.Response(200, json={"choices": [{"message": {"content": None}}]}))
    assert await ask() == ""
