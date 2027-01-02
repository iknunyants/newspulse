"""Minimal async client for the OpenRouter chat completions API."""
import asyncio
import json
import logging
from typing import Any

import httpx

from newspulse.config import settings

logger = logging.getLogger(__name__)

_URL = "https://openrouter.ai/api/v1/chat/completions"
_TIMEOUT = 60.0
_ATTEMPTS = 4
_RETRY_STATUSES = {408, 429, 500, 502, 503, 504}


# For prompts that retell news. Without it, models "correct" what changed after their training:
# a new leader became "the son of the leader" again.
TRUST_THE_TEXT = (
    "The news is more recent than your knowledge, so the text is right where they differ. "
    "Give people exactly the offices, titles and family ties that the text gives them, and "
    "don't add any that it doesn't mention."
)


class LLMError(Exception):
    """The API gave no completion (network, quota, billing or provider failure)."""

    def __init__(self, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


async def complete(
    prompt: str, *, model: str, temperature: float, max_tokens: int | None = None
) -> str:
    """Send one prompt and return the answer text (may be empty).

    Temporary failures are retried with backoff. Raises LLMError if there is no answer.
    """
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": temperature,
    }
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens

    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        for attempt in range(1, _ATTEMPTS + 1):
            try:
                return await _request(client, payload)
            except LLMError as e:
                if not e.retryable or attempt == _ATTEMPTS:
                    raise
                logger.warning("LLM call failed (attempt %d/%d): %s", attempt, _ATTEMPTS, e)
                await asyncio.sleep(2 ** (attempt - 1))
    raise AssertionError("unreachable")


def parse_json(text: str) -> Any:
    """Parse a JSON answer, with or without a Markdown code fence around it.

    Raises json.JSONDecodeError if it isn't JSON.
    """
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json")
    return json.loads(text)


async def _request(client: httpx.AsyncClient, payload: dict) -> str:
    try:
        response = await client.post(
            _URL,
            json=payload,
            headers={"Authorization": f"Bearer {settings.openrouter_api_key}"},
        )
    except httpx.HTTPError as e:
        raise LLMError(f"{type(e).__name__}: {e}", retryable=True) from e

    if response.status_code != 200:
        raise LLMError(
            f"HTTP {response.status_code}: {response.text[:300]}",
            retryable=response.status_code in _RETRY_STATUSES,
        )

    try:
        data = response.json()
        # A provider failure can arrive with HTTP 200 and an error in the body
        error = data.get("error") or data["choices"][0].get("error")
        if error:
            raise LLMError(f"provider error: {error}", error.get("code") in _RETRY_STATUSES)
        return data["choices"][0]["message"].get("content") or ""
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
        raise LLMError(f"malformed response: {response.text[:300]!r}") from e
