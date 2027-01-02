from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from newspulse.db.repository import Repository

# Language codes: "en" = English, "hy" = Armenian
SOURCE_LANGUAGES: dict[str, str] = {
    "BBC World": "en",
    "Al Jazeera": "en",
    "CivilNet": "hy",
    "1Lurer": "hy",
    "NEWS.am": "hy",
    "Azatutyun": "hy",
    "Hetq": "hy",
    "Mediamax": "hy",
    "Arka.am": "hy",
    "APA": "en",
}

SUPPORTED_LANGUAGES: dict[str, str] = {
    "en": "English",
    "hy": "Հայերեն",
}


def follows_source(source: str, languages: list[str], sources: Collection[str] | None) -> bool:
    """Whether a user with these settings gets news from the source (None = all sources)."""
    if source.startswith("tg:"):
        # Channels need explicit opt-in and bypass the language filter
        return sources is not None and source in sources
    if SOURCE_LANGUAGES.get(source, "en") not in languages:
        return False
    return sources is None or source in sources


def get_all_source_names() -> list[str]:
    """Return static (non-Telegram) source names."""
    return list(SOURCE_LANGUAGES.keys())


async def get_all_source_names_with_channels(repo: Repository) -> list[str]:
    """Return static source names plus tg:<username> for every active channel."""
    channels = await repo.get_active_telegram_channels()
    return list(SOURCE_LANGUAGES.keys()) + [f"tg:{ch.username}" for ch in channels]
