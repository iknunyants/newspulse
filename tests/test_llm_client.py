"""Tests for the OpenRouter client against a fake HTTP transport."""
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from newspulse import llm_client
from newspulse.llm_client import LLMError, Usage, complete, remaining_credit, take_usage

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
    return await complete("q", purpose="test", model="google/x", temperature=0.1, max_tokens=5)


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


async def test_usage_is_counted_once(api):
    take_usage()
    used = {"prompt_tokens": 100, "completion_tokens": 10, "cost": 0.5}
    answer = {"choices": [{"message": {"content": "hi"}}], "usage": used}
    api[0].extend([httpx.Response(503), *[httpx.Response(200, json=answer) for _ in range(2)], OK])
    for _ in range(3):
        await ask()
    assert take_usage() == {("test", "google/x"): Usage(3, 200, 20, 1.0)}
    assert take_usage() == {}


@pytest.mark.parametrize("limit,expected", [(None, 7.0), (2.5, 2.5), (9, 7.0)])
async def test_remaining_credit_is_the_lower_limit(api, limit, expected):
    api[0].extend([
        httpx.Response(200, json={"data": {"limit_remaining": limit}}),
        httpx.Response(200, json={"data": {"total_credits": 10, "total_usage": 3}}),
    ])
    assert await remaining_credit() == expected
    assert [r.url.path for r in api[1]] == ["/api/v1/key", "/api/v1/credits"]


@pytest.mark.parametrize("failure", [
    httpx.Response(401), httpx.Response(200, json={}), httpx.ConnectError("no network"),
])
async def test_unknown_credit_raises(api, failure):
    api[0].append(failure)
    with pytest.raises(LLMError):
        await remaining_credit()
