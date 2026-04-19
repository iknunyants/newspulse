"""Regenerate topic keywords using each topic owner's selected languages.

Run this once after updating the keyword generation prompt (or whenever users
add new languages and want their existing topics to match content in those languages).
Does NOT introduce a periodic refresh job — just a one-off admin tool.

Usage:
    uv run python scripts/regenerate_keywords.py              # all active topics
    uv run python scripts/regenerate_keywords.py --user-id 2  # one user's topics
    uv run python scripts/regenerate_keywords.py --topic-id 14
    uv run python scripts/regenerate_keywords.py --dry-run    # log what would happen, write nothing
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys

sys.path.insert(0, "src")

from newspulse.config import settings
from newspulse.db.repository import Repository
from newspulse.matching.keywords import generate_keywords

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
logger = logging.getLogger(__name__)


async def run(user_id: int | None, topic_id: int | None, dry_run: bool) -> None:
    repo = await Repository.create(settings.database_path)

    topics = await repo.get_active_topics()
    if user_id is not None:
        topics = [t for t in topics if t.user_id == user_id]
    if topic_id is not None:
        topics = [t for t in topics if t.id == topic_id]

    if not topics:
        logger.info("No matching active topics found.")
        return

    logger.info("Processing %d topic(s)%s.", len(topics), " [DRY RUN]" if dry_run else "")

    for topic in topics:
        langs = await repo.get_user_languages(topic.user_id)
        old_count = len(json.loads(topic.keywords_json))
        logger.info(
            "Topic %d (user %d, langs=%s): %r — %d existing keywords",
            topic.id, topic.user_id, langs, topic.topic_text, old_count,
        )

        if dry_run:
            continue

        try:
            new_keywords = await generate_keywords(topic.topic_text, langs)
        except Exception as e:
            logger.error(
                "  Failed to generate keywords for topic %d: %s — keeping old", topic.id, e
            )
            await asyncio.sleep(0.5)
            continue

        if not new_keywords:
            logger.warning("  Got empty keyword list for topic %d — keeping old", topic.id)
            await asyncio.sleep(0.5)
            continue

        await repo.update_topic_keywords(topic.id, new_keywords)
        logger.info("  Updated: %d → %d keywords", old_count, len(new_keywords))
        await asyncio.sleep(0.5)

    logger.info("Done.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Regenerate topic keywords with language-aware prompt"
    )
    parser.add_argument("--user-id", type=int, metavar="ID", help="Restrict to one user's topics")
    parser.add_argument("--topic-id", type=int, metavar="ID", help="Restrict to a single topic")
    parser.add_argument(
        "--dry-run", action="store_true", help="Log what would be updated, write nothing"
    )
    args = parser.parse_args()

    asyncio.run(run(user_id=args.user_id, topic_id=args.topic_id, dry_run=args.dry_run))


if __name__ == "__main__":
    main()
