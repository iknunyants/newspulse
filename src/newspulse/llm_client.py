"""Minimal async client for the OpenRouter chat completions API."""
import asyncio
import json
import logging
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

import httpx

from newspulse.config import settings

logger = logging.getLogger(__name__)

_API = "https://openrouter.ai/api/v1"
_URL = f"{_API}/chat/completions"
_TIMEOUT = 60.0
_ATTEMPTS = 2  # per model
_RETRY_STATUSES = {408, 429, 500, 502, 503, 504}
_ACCOUNT_STATUSES = {401, 402}  # bad key or no credit: another model wouldn't help
# Mistral can't answer without thinking, and that counts towards the limit of a call. Gemini
# doesn't think unless it is told to, which makes it slower and costs three times as much.
_THINKING = {"effort": "low"}
_THINKING_TOKENS = 3000
_ALPHABETS = {"ARMENIAN", "CYRILLIC", "LATIN"}


# For prompts that retell news. Without it, models "correct" what changed after their training:
# a new leader became "the son of the leader" again.
TRUST_THE_TEXT = (
    "The news is more recent than your knowledge, so the text is right where they differ. "
    "Give people exactly the offices, titles and family ties that the text gives them, and "
    "don't add any that it doesn't mention."
)


class LLMError(Exception):
    """The API gave no completion (network, quota, billing or provider failure)."""

    def __init__(self, message: str, retryable: bool = False, account: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.account = account  # the key or the credit is the problem, not the model


@dataclass
class Usage:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost: float = 0.0  # dollars


_usage: dict[tuple[str, str], Usage] = {}


def take_usage() -> dict[tuple[str, str], Usage]:
    """What the calls since the last time used, by (purpose, model)."""
    global _usage
    taken, _usage = _usage, {}
    return taken


def _count_usage(purpose: str, model: str, used: dict) -> None:
    total = _usage.setdefault((purpose, model), Usage())
    total.calls += 1
    total.prompt_tokens += used.get("prompt_tokens") or 0
    total.completion_tokens += used.get("completion_tokens") or 0
    total.cost += used.get("cost") or 0.0


async def remaining_credit() -> float:
    """Dollars left before calls start to fail.

    The key can have a limit of its own besides the credit of the account; the lower one
    counts. Raises LLMError if they can't be read.
    """
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        try:
            key, account = [
                (await client.get(
                    f"{_API}/{path}",
                    headers={"Authorization": f"Bearer {settings.openrouter_api_key}"},
                )).raise_for_status().json()["data"]
                for path in ("key", "credits")
            ]
            left = [account["total_credits"] - account["total_usage"]]
            if key["limit_remaining"] is not None:
                left.append(key["limit_remaining"])
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
            raise LLMError(f"{type(e).__name__}: {e}") from e
    return min(left)


async def complete(
    prompt: str, *, purpose: str, model: str, temperature: float, max_tokens: int | None = None
) -> str:
    """Send one prompt and return the answer text (may be empty).

    The purpose is the name under which the cost is counted. Temporary failures are retried.
    If the model still fails, or its answer is empty or has letters that don't belong there,
    the fallback model is asked. Raises LLMError if there is no answer.

    Use the fallback model directly for prompts with long lists: the others think about every
    item until they reach the limit, and answer nothing.
    """
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": temperature,
    }
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    fallback = settings.llm_model_fallback
    thinking = payload | {"reasoning": _THINKING}
    if max_tokens is not None:
        thinking["max_tokens"] = max_tokens + _THINKING_TOKENS

    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        if model == fallback:
            return await _ask(client, payload, purpose)
        try:
            answer = await _ask(client, thinking, purpose)
            problem = "empty answer" if not answer.strip() else _stray_word(answer, prompt)
            if not problem:
                return answer
        except LLMError as e:
            if e.account:
                raise
            problem = str(e)
        logger.warning("%s failed (%s: %s), asking %s.", model, purpose, problem, fallback)
        return await _ask(client, payload | {"model": fallback}, purpose)


async def _ask(client: httpx.AsyncClient, payload: dict, purpose: str) -> str:
    """Ask one model, and once more after a temporary failure."""
    for attempt in range(1, _ATTEMPTS + 1):
        try:
            return await _request(client, payload, purpose)
        except LLMError as e:
            if not e.retryable or attempt == _ATTEMPTS:
                raise
            logger.warning("LLM call failed (attempt %d/%d): %s", attempt, _ATTEMPTS, e)
            await asyncio.sleep(2 * attempt)
    raise AssertionError("unreachable")


def _alphabets(text: str) -> set[str]:
    return {unicodedata.name(c, "?").split()[0] for c in text}


def _stray_word(answer: str, prompt: str) -> str:
    """A word with letters that don't belong there, or "".

    Mistral sometimes puts an Arabic letter in an Armenian word. Words that the prompt has
    too are fine, and so are alphabets that it uses.
    """
    words = re.findall(r"[^\W\d_]+", answer)
    for word in dict.fromkeys(w for w in words if not w.isascii()):
        alphabets = _alphabets(word)
        if len(alphabets) == 1 and alphabets <= _ALPHABETS or word in prompt:
            continue
        if len(alphabets) > 1 or not alphabets <= _alphabets(prompt):
            return word
    return ""


def parse_json(text: str) -> Any:
    """Parse a JSON answer, with or without a Markdown code fence around it.

    Raises json.JSONDecodeError if it isn't JSON.
    """
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json")
    return json.loads(text)


async def _request(client: httpx.AsyncClient, payload: dict, purpose: str) -> str:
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
            account=response.status_code in _ACCOUNT_STATUSES,
        )

    try:
        data = response.json()
        # A provider failure can arrive with HTTP 200 and an error in the body
        error = data.get("error") or data["choices"][0].get("error")
        if error:
            raise LLMError(
                f"provider error: {error}",
                retryable=error.get("code") in _RETRY_STATUSES,
                account=error.get("code") in _ACCOUNT_STATUSES,
            )
        answer = data["choices"][0]["message"].get("content") or ""
        _count_usage(purpose, payload["model"], data.get("usage") or {})
        return answer
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
        raise LLMError(f"malformed response: {response.text[:300]!r}") from e
