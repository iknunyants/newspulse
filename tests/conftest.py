import asyncio
from unittest.mock import AsyncMock

import pytest

from newspulse.scrapers.base import create_client


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "live: marks tests that hit live external URLs (deselect with -m 'not live')",
    )
    config.addinivalue_line(
        "markers", "asks_languages: the bot may ask users for their languages in this test"
    )


@pytest.fixture(autouse=True)
def reset_fetch_semaphore():
    """Recreate the module-level asyncio.Semaphore in web.py before each test.

    The semaphore is created at import time and binds to the first event loop.
    With per-function event loops (pytest-asyncio default) it must be reset so
    each test gets a semaphore bound to its own loop.
    """
    import newspulse.scrapers.base as base_mod
    base_mod._FETCH_SEMAPHORE = asyncio.Semaphore(5)


@pytest.fixture(autouse=True)
def no_admin(monkeypatch):
    """Settings load the developer's .env; tests must not depend on its admin ID."""
    from newspulse.config import settings
    monkeypatch.setattr(settings, "admin_telegram_id", None)


@pytest.fixture(autouse=True)
def no_comparison(monkeypatch):
    """Tests must not ask the real decision models."""
    import datetime

    from newspulse.matching import comparison
    monkeypatch.setattr(
        comparison, "UNTIL", datetime.datetime(2000, 1, 1, tzinfo=datetime.timezone.utc)
    )


@pytest.fixture(autouse=True)
def languages_already_asked(request, monkeypatch):
    """Most tests are about news, not about the one-time question for existing users."""
    if "asks_languages" not in request.keywords:
        from newspulse import scheduler
        monkeypatch.setattr(scheduler, "_ask_languages", AsyncMock())


@pytest.fixture
async def http_client():
    async with create_client() as client:
        yield client
