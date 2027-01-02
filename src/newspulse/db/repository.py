import hashlib
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

import aiosqlite

from newspulse.db.migrations import init_db
from newspulse.db.models import Article, TelegramChannel, Thread, Topic, User
from newspulse.llm_client import Usage


class Repository:
    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn
        self._batching: bool = False

    @asynccontextmanager
    async def batch(self) -> AsyncIterator[None]:
        """Defer all commits until the end of the block.

        Useful for bulk-write phases (scrape storage, notification sends)
        where many individual writes happen and committing once at the end
        is more efficient than committing after every row.

        On any exception, commits whatever was written so far (partial
        progress is better than losing an entire cycle for idempotent data).
        """
        self._batching = True
        try:
            yield
        finally:
            self._batching = False
            await self._conn.commit()

    async def _commit(self) -> None:
        """Commit unless a batch is in progress."""
        if not self._batching:
            await self._conn.commit()

    @classmethod
    async def create(cls, db_path: Path) -> "Repository":
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(db_path)
        conn.row_factory = aiosqlite.Row
        await init_db(conn)
        return cls(conn)

    async def close(self) -> None:
        await self._conn.close()

    # --- Users ---

    _USER_COLS = (
        "id, telegram_id, created_at, languages_json, sources_json,"
        " digest_mode, digest_hour, spoken_json"
    )

    def _row_to_user(self, row: aiosqlite.Row) -> User:
        return User(
            id=row["id"],
            telegram_id=row["telegram_id"],
            created_at=row["created_at"],
            languages_json=row["languages_json"],
            sources_json=row["sources_json"],
            digest_mode=bool(row["digest_mode"]),
            digest_hour=row["digest_hour"],
            spoken_json=row["spoken_json"],
        )

    async def get_or_create_user(self, telegram_id: int) -> User:
        async with self._conn.execute(
            f"SELECT {self._USER_COLS} FROM users WHERE telegram_id = ?",
            (telegram_id,),
        ) as cur:
            row = await cur.fetchone()
        if row:
            return self._row_to_user(row)
        await self._conn.execute(
            "INSERT OR IGNORE INTO users (telegram_id) VALUES (?)", (telegram_id,)
        )
        await self._commit()
        async with self._conn.execute(
            f"SELECT {self._USER_COLS} FROM users WHERE telegram_id = ?",
            (telegram_id,),
        ) as cur:
            row = await cur.fetchone()
        return self._row_to_user(row)

    async def set_user_languages(self, user_id: int, languages: list[str]) -> None:
        await self._conn.execute(
            "UPDATE users SET languages_json = ? WHERE id = ?",
            (json.dumps(languages, ensure_ascii=False), user_id),
        )
        await self._commit()

    async def get_user_languages(self, user_id: int) -> list[str]:
        async with self._conn.execute(
            "SELECT languages_json FROM users WHERE id = ?", (user_id,)
        ) as cur:
            row = await cur.fetchone()
        if not row:
            return ["en", "hy"]
        return json.loads(row["languages_json"])

    async def set_user_spoken(self, user_id: int, languages: list[str]) -> None:
        """Set the languages the user speaks, the one to translate into first."""
        await self._conn.execute(
            "UPDATE users SET spoken_json = ? WHERE id = ?", (json.dumps(languages), user_id)
        )
        await self._commit()

    async def get_users_to_ask_languages(self) -> list[User]:
        """Users with topics who were never shown the language screen with translation."""
        async with self._conn.execute(
            f"SELECT {self._USER_COLS} FROM users WHERE languages_asked = 0 "
            "AND spoken_json IS NULL AND id IN (SELECT user_id FROM topics WHERE active = 1)"
        ) as cur:
            return [self._row_to_user(r) for r in await cur.fetchall()]

    async def mark_languages_asked(self, user_id: int) -> None:
        await self._conn.execute(
            "UPDATE users SET languages_asked = 1 WHERE id = ?", (user_id,)
        )
        await self._commit()

    async def set_user_sources(self, user_id: int, sources: list[str] | None) -> None:
        value = None if sources is None else json.dumps(sources, ensure_ascii=False)
        await self._conn.execute(
            "UPDATE users SET sources_json = ? WHERE id = ?",
            (value, user_id),
        )
        await self._commit()

    async def get_user_sources(self, user_id: int) -> list[str] | None:
        async with self._conn.execute(
            "SELECT sources_json FROM users WHERE id = ?", (user_id,)
        ) as cur:
            row = await cur.fetchone()
        if not row or row["sources_json"] is None:
            return None  # None means all sources
        return json.loads(row["sources_json"])

    # --- Topics ---

    async def add_topic(self, user_id: int, topic_text: str, scope: str = "") -> Topic:
        await self._conn.execute(
            "INSERT INTO topics (user_id, topic_text, scope) VALUES (?, ?, ?)",
            (user_id, topic_text, scope),
        )
        await self._commit()
        async with self._conn.execute(
            "SELECT id, user_id, topic_text, active, "
            "created_at, paused, scope "
            "FROM topics WHERE user_id = ? ORDER BY id DESC LIMIT 1",
            (user_id,),
        ) as cur:
            row = await cur.fetchone()
        return Topic(
            id=row["id"],
            user_id=row["user_id"],
            topic_text=row["topic_text"],
            active=bool(row["active"]),
            created_at=row["created_at"],
            paused=bool(row["paused"]),
            scope=row["scope"],
        )

    async def count_active_topics(self, user_id: int) -> int:
        async with self._conn.execute(
            "SELECT COUNT(*) FROM topics WHERE user_id = ? AND active = 1",
            (user_id,),
        ) as cur:
            row = await cur.fetchone()
        return row[0]

    async def get_active_topics(
        self, user_id: int | None = None, include_paused: bool = False
    ) -> list[Topic]:
        paused_filter = "" if include_paused else " AND paused = 0"
        if user_id is not None:
            query = (
                "SELECT id, user_id, topic_text, active, "
                "created_at, paused, scope "
                f"FROM topics WHERE user_id = ? AND active = 1{paused_filter}"
                " ORDER BY id"
            )
            params = (user_id,)
        else:
            query = (
                "SELECT id, user_id, topic_text, active, "
                "created_at, paused, scope "
                f"FROM topics WHERE active = 1{paused_filter} ORDER BY id"
            )
            params = ()
        async with self._conn.execute(query, params) as cur:
            rows = await cur.fetchall()
        return [
            Topic(
                id=r["id"],
                user_id=r["user_id"],
                topic_text=r["topic_text"],
                active=bool(r["active"]),
                created_at=r["created_at"],
                paused=bool(r["paused"]),
                scope=r["scope"],
            )
            for r in rows
        ]

    async def deactivate_topic(self, topic_id: int, user_id: int) -> bool:
        result = await self._conn.execute(
            "UPDATE topics SET active = 0 WHERE id = ? AND user_id = ? AND active = 1",
            (topic_id, user_id),
        )
        await self._commit()
        return result.rowcount > 0

    async def reactivate_topics(self, user_id: int) -> int:
        """Reactivate topics that were deactivated because the user blocked the bot.

        Topics the user removed themselves stay removed. Returns number reactivated.
        """
        result = await self._conn.execute(
            "UPDATE topics SET active = 1, auto_deactivated = 0 "
            "WHERE user_id = ? AND active = 0 AND auto_deactivated = 1",
            (user_id,),
        )
        await self._commit()
        return result.rowcount

    async def pause_topic(self, topic_id: int, user_id: int) -> bool:
        """Pause an active topic. Returns True if paused."""
        result = await self._conn.execute(
            "UPDATE topics SET paused = 1 "
            "WHERE id = ? AND user_id = ? AND active = 1 AND paused = 0",
            (topic_id, user_id),
        )
        await self._commit()
        return result.rowcount > 0

    async def resume_topic(self, topic_id: int, user_id: int) -> bool:
        """Resume a paused topic. Returns True if resumed."""
        result = await self._conn.execute(
            "UPDATE topics SET paused = 0 "
            "WHERE id = ? AND user_id = ? AND active = 1 AND paused = 1",
            (topic_id, user_id),
        )
        await self._commit()
        return result.rowcount > 0

    async def get_paused_topics(self, user_id: int) -> list[Topic]:
        """Get all paused (but active) topics for a user."""
        async with self._conn.execute(
            "SELECT id, user_id, topic_text, active, created_at, paused, scope "
            "FROM topics WHERE user_id = ? AND active = 1 AND paused = 1 "
            "ORDER BY id",
            (user_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [
            Topic(
                id=r["id"], user_id=r["user_id"],
                topic_text=r["topic_text"],
                active=bool(r["active"]),
                created_at=r["created_at"],
                paused=bool(r["paused"]),
                scope=r["scope"],
            )
            for r in rows
        ]

    async def deactivate_all_topics(self, user_id: int) -> int:
        """Deactivate all topics of a user who blocked the bot.

        reactivate_topics() restores them. Returns number deactivated.
        """
        result = await self._conn.execute(
            "UPDATE topics SET active = 0, auto_deactivated = 1 "
            "WHERE user_id = ? AND active = 1",
            (user_id,),
        )
        await self._commit()
        return result.rowcount

    async def get_telegram_id(self, user_id: int) -> int | None:
        """Get telegram_id for an internal user ID."""
        async with self._conn.execute(
            "SELECT telegram_id FROM users WHERE id = ?", (user_id,)
        ) as cur:
            row = await cur.fetchone()
        return row["telegram_id"] if row else None

    async def get_user_by_id(self, user_id: int) -> User | None:
        """Get a user by internal ID."""
        async with self._conn.execute(
            f"SELECT {self._USER_COLS} FROM users WHERE id = ?", (user_id,)
        ) as cur:
            row = await cur.fetchone()
        return self._row_to_user(row) if row else None

    # --- Articles ---

    @staticmethod
    def _url_hash(url: str) -> str:
        return hashlib.sha256(url.encode()).hexdigest()

    _ARTICLE_COLS = (
        "id, url_hash, source, title, url, summary, published_at, created_at, content,"
        " forwarded_from, media_url, content_hash, story_id, event, thread_id, major"
    )

    async def upsert_article(
        self,
        source: str,
        title: str,
        url: str,
        summary: str,
        published_at: str | None,
        content: str = "",
        forwarded_from: str | None = None,
        media_url: str | None = None,
        content_hash: str | None = None,
        needs_match: bool = False,
    ) -> tuple[Article, bool]:
        url_hash = self._url_hash(url)
        async with self._conn.execute(
            f"SELECT {self._ARTICLE_COLS} FROM articles WHERE url_hash = ?",
            (url_hash,),
        ) as cur:
            existing = await cur.fetchone()
        if existing:
            return Article(**existing), False

        await self._conn.execute(
            "INSERT INTO articles "
            "(url_hash, source, title, url, summary, published_at, content,"
            " forwarded_from, media_url, content_hash, needs_match) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                url_hash, source, title, url, summary[:500], published_at,
                content[:5000], forwarded_from, media_url, content_hash, int(needs_match),
            ),
        )
        await self._commit()
        async with self._conn.execute(
            f"SELECT {self._ARTICLE_COLS} FROM articles WHERE url_hash = ?",
            (url_hash,),
        ) as cur:
            row = await cur.fetchone()
        return Article(**row), True

    async def get_known_urls(self, urls: list[str]) -> set[str]:
        """Return the subset of urls that are already stored."""
        by_hash = {self._url_hash(u): u for u in urls}
        hashes = list(by_hash)
        known: set[str] = set()
        for i in range(0, len(hashes), 500):
            chunk = hashes[i : i + 500]
            marks = ",".join("?" * len(chunk))
            async with self._conn.execute(
                f"SELECT url_hash FROM articles WHERE url_hash IN ({marks})", chunk
            ) as cur:
                known.update(by_hash[r["url_hash"]] for r in await cur.fetchall())
        return known

    async def get_articles_to_match(self, max_age_hours: int = 24) -> list[Article]:
        """Articles not fully matched/delivered yet, oldest first."""
        async with self._conn.execute(
            f"SELECT {self._ARTICLE_COLS} FROM articles "
            "WHERE needs_match = 1 AND created_at >= datetime('now', ? || ' hours') "
            "ORDER BY id",
            (f"-{max_age_hours}",),
        ) as cur:
            return [Article(**r) for r in await cur.fetchall()]

    async def get_recent_articles(self, hours: int) -> list[Article]:
        """All articles of the last hours, latest first."""
        async with self._conn.execute(
            f"SELECT {self._ARTICLE_COLS} FROM articles "
            "WHERE created_at >= datetime('now', ? || ' hours') ORDER BY id DESC",
            (f"-{hours}",),
        ) as cur:
            return [Article(**r) for r in await cur.fetchall()]

    async def mark_article_matched(self, article_id: int) -> None:
        await self._conn.execute(
            "UPDATE articles SET needs_match = 0 WHERE id = ?", (article_id,)
        )
        await self._commit()

    async def update_article_summary(self, article_id: int, summary: str) -> None:
        await self._conn.execute(
            "UPDATE articles SET summary = ? WHERE id = ?",
            (summary[:500], article_id),
        )
        await self._commit()

    async def is_article_sent(self, article_id: int, user_id: int) -> bool:
        """Whether the user already received the article, or has it in their digest queue."""
        async with self._conn.execute(
            "SELECT 1 FROM sent_articles s JOIN topics t ON t.id = s.topic_id "
            "WHERE s.article_id = ? AND t.user_id = ? LIMIT 1",
            (article_id, user_id),
        ) as cur:
            return await cur.fetchone() is not None

    async def mark_article_sent(self, article_id: int, topic_id: int) -> None:
        await self._conn.execute(
            "INSERT OR IGNORE INTO sent_articles (article_id, topic_id) VALUES (?, ?)",
            (article_id, topic_id),
        )
        await self._commit()

    # --- Stories (articles reporting the same event) ---

    async def set_article_story(
        self,
        article_id: int,
        story_id: int,
        event: str,
        thread_id: int | None = None,
        major: bool = False,
    ) -> None:
        await self._conn.execute(
            "UPDATE articles SET story_id = ?, event = ?, thread_id = ?, major = ? WHERE id = ?",
            (story_id, event, thread_id, int(major), article_id),
        )
        await self._commit()

    async def get_recent_stories(self, hours: int = 36) -> list[tuple[int, str]]:
        """(story_id, event) of each story that started in the last hours."""
        async with self._conn.execute(
            "SELECT id, event FROM articles "
            "WHERE story_id = id AND created_at >= datetime('now', ? || ' hours') ORDER BY id",
            (f"-{hours}",),
        ) as cur:
            return [(r["id"], r["event"]) for r in await cur.fetchall()]

    async def is_story_queued(self, story_id: int, user_id: int) -> bool:
        """Whether the next update of a thread will contain the story."""
        async with self._conn.execute(
            "SELECT 1 FROM thread_queue q JOIN articles a ON a.id = q.article_id "
            "WHERE a.story_id = ? AND q.user_id = ? LIMIT 1",
            (story_id, user_id),
        ) as cur:
            return await cur.fetchone() is not None

    async def get_told_stories(self, user_id: int, story_ids: set[int | None]) -> set[int]:
        """Those of the stories that the user already got an article about."""
        marks = ",".join("?" * len(story_ids))
        async with self._conn.execute(
            "SELECT DISTINCT a.story_id FROM sent_articles s "
            "JOIN topics t ON t.id = s.topic_id JOIN articles a ON a.id = s.article_id "
            f"WHERE t.user_id = ? AND a.story_id IN ({marks}) "
            # sent_articles also has what is still waiting in a queue
            "AND a.id NOT IN (SELECT article_id FROM thread_queue WHERE user_id = ? "
            "UNION SELECT article_id FROM digest_queue WHERE user_id = ?)",
            (user_id, *story_ids, user_id, user_id),
        ) as cur:
            return {r["story_id"] for r in await cur.fetchall()}

    # --- Threads (ongoing events that stories belong to) ---

    async def create_thread(self, title: str) -> int:
        cur = await self._conn.execute("INSERT INTO threads (title) VALUES (?)", (title,))
        await self._commit()
        return cur.lastrowid

    async def get_active_threads(
        self, hours: int = 72, limit: int = 60, max_major: int = 5
    ) -> list[Thread]:
        """Threads with news in the last hours, latest first, with their last major events."""
        async with self._conn.execute(
            "SELECT t.id, t.title FROM threads t JOIN articles a ON a.thread_id = t.id "
            "WHERE a.created_at >= datetime('now', ? || ' hours') "
            "GROUP BY t.id ORDER BY MAX(a.id) DESC LIMIT ?",
            (f"-{hours}", limit),
        ) as cur:
            threads = {r["id"]: Thread(r["id"], r["title"]) for r in await cur.fetchall()}
        async with self._conn.execute(
            "SELECT thread_id, event FROM articles "
            "WHERE major = 1 AND story_id = id AND thread_id IS NOT NULL ORDER BY id"
        ) as cur:
            for r in await cur.fetchall():
                if r["thread_id"] in threads:
                    threads[r["thread_id"]].major_events.append(r["event"])
        for thread in threads.values():
            thread.major_events = thread.major_events[-max_major:]
        return list(threads.values())

    async def get_thread_events(self, thread_id: int, limit: int = 40) -> tuple[int, list[str]]:
        """Number of stories in the thread and the latest ones, oldest first."""
        async with self._conn.execute(
            "SELECT event FROM articles WHERE thread_id = ? AND story_id = id ORDER BY id",
            (thread_id,),
        ) as cur:
            events = [r["event"] for r in await cur.fetchall()]
        return len(events), events[-limit:]

    async def rename_thread(self, thread_id: int, title: str) -> None:
        await self._conn.execute(
            "UPDATE threads SET title = ? WHERE id = ?", (title, thread_id)
        )
        await self._commit()

    async def get_story_thread(self, story_id: int) -> tuple[int | None, bool]:
        """(thread_id, major) of a story, from its first article."""
        async with self._conn.execute(
            "SELECT thread_id, major FROM articles WHERE id = ?", (story_id,)
        ) as cur:
            row = await cur.fetchone()
        return (row["thread_id"], bool(row["major"])) if row else (None, False)

    async def get_thread_titles(self, thread_ids: set[int]) -> dict[int, str]:
        marks = ",".join("?" * len(thread_ids))
        async with self._conn.execute(
            f"SELECT id, title FROM threads WHERE id IN ({marks})", list(thread_ids)
        ) as cur:
            return {r["id"]: r["title"] for r in await cur.fetchall()}

    async def count_thread_news(
        self, user_id: int, thread_id: int, hours: int
    ) -> tuple[int, int]:
        """(stories, articles) of the thread the user got (or has queued) in the last hours."""
        async with self._conn.execute(
            "SELECT COUNT(DISTINCT a.story_id), COUNT(DISTINCT a.id) FROM sent_articles s "
            "JOIN topics t ON t.id = s.topic_id JOIN articles a ON a.id = s.article_id "
            "WHERE t.user_id = ? AND a.thread_id = ? "
            "AND s.sent_at >= datetime('now', ? || ' hours')",
            (user_id, thread_id, f"-{hours}"),
        ) as cur:
            return tuple(await cur.fetchone())

    async def get_thread_message(self, user_id: int, thread_id: int) -> int | None:
        """Telegram ID of the last message the user got about the thread."""
        async with self._conn.execute(
            "SELECT message_id FROM thread_messages WHERE user_id = ? AND thread_id = ?",
            (user_id, thread_id),
        ) as cur:
            row = await cur.fetchone()
        return row["message_id"] if row else None

    async def set_thread_message(self, user_id: int, thread_id: int, message_id: int) -> None:
        await self._conn.execute(
            "INSERT OR REPLACE INTO thread_messages (user_id, thread_id, message_id) "
            "VALUES (?, ?, ?)",
            (user_id, thread_id, message_id),
        )
        await self._commit()

    async def queue_thread_article(self, user_id: int, article_id: int) -> None:
        """Keep an article for the next update of its thread."""
        await self._conn.execute(
            "INSERT OR IGNORE INTO thread_queue (user_id, article_id) VALUES (?, ?)",
            (user_id, article_id),
        )
        await self._commit()

    async def get_due_thread_updates(self, wait_minutes: int) -> list[tuple[int, int]]:
        """(user_id, thread_id) pairs whose oldest queued article has waited long enough."""
        async with self._conn.execute(
            "SELECT q.user_id, a.thread_id FROM thread_queue q "
            "JOIN articles a ON a.id = q.article_id GROUP BY q.user_id, a.thread_id "
            "HAVING MIN(q.queued_at) <= datetime('now', ? || ' minutes')",
            (f"-{wait_minutes}",),
        ) as cur:
            return [(r["user_id"], r["thread_id"]) for r in await cur.fetchall()]

    async def get_thread_queue(
        self, user_id: int, thread_id: int
    ) -> list[tuple[Article, list[Topic]]]:
        """Articles waiting for the thread's next update, with the topics they match."""
        async with self._conn.execute(
            f"SELECT {self._QUEUE_COLS} FROM thread_queue q "
            "JOIN articles a ON a.id = q.article_id "
            "JOIN sent_articles s ON s.article_id = a.id "
            "JOIN topics t ON t.id = s.topic_id AND t.user_id = q.user_id "
            "WHERE q.user_id = ? AND a.thread_id = ? ORDER BY a.id, t.id",
            (user_id, thread_id),
        ) as cur:
            return self._group_queue(await cur.fetchall())

    async def remove_from_thread_queue(self, user_id: int, article_ids: list[int]) -> None:
        await self._conn.executemany(
            "DELETE FROM thread_queue WHERE user_id = ? AND article_id = ?",
            [(user_id, a) for a in article_ids],
        )
        await self._commit()

    async def clear_thread_queue(self, user_id: int) -> None:
        await self._conn.execute("DELETE FROM thread_queue WHERE user_id = ?", (user_id,))
        await self._commit()

    # --- Translations ---

    async def get_translations(self, texts: list[str], language: str) -> dict[str, str]:
        found: dict[str, str] = {}
        for i in range(0, len(texts), 500):
            chunk = texts[i : i + 500]
            marks = ",".join("?" * len(chunk))
            async with self._conn.execute(
                "SELECT text, translation FROM translations "
                f"WHERE language = ? AND text IN ({marks})",
                [language, *chunk],
            ) as cur:
                found |= {r["text"]: r["translation"] for r in await cur.fetchall()}
        return found

    async def save_translations(self, translations: dict[str, str], language: str) -> None:
        await self._conn.executemany(
            "INSERT OR REPLACE INTO translations (text, language, translation) VALUES (?, ?, ?)",
            [(text, language, translation) for text, translation in translations.items()],
        )
        await self._commit()

    # --- LLM usage ---

    async def add_llm_usage(self, usage: dict[tuple[str, str], Usage]) -> None:
        """Add to today's totals, given by (purpose, model)."""
        await self._conn.executemany(
            "INSERT INTO llm_usage (purpose, model, calls, prompt_tokens, completion_tokens, cost)"
            " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(day, purpose, model) DO UPDATE SET"
            " calls = calls + excluded.calls,"
            " prompt_tokens = prompt_tokens + excluded.prompt_tokens,"
            " completion_tokens = completion_tokens + excluded.completion_tokens,"
            " cost = cost + excluded.cost",
            [
                (purpose, model, u.calls, u.prompt_tokens, u.completion_tokens, u.cost)
                for (purpose, model), u in usage.items()
            ],
        )
        await self._commit()

    async def get_daily_llm_costs(self, days: int = 7) -> dict[str, float]:
        """Average cost per day of each purpose in the last days, highest first."""
        async with self._conn.execute(
            "SELECT purpose, SUM(cost) / (SELECT julianday(date('now')) - julianday(MIN(day)) + 1"
            "   FROM llm_usage WHERE day > date('now', :since)) AS daily "
            "FROM llm_usage WHERE day > date('now', :since) GROUP BY purpose ORDER BY daily DESC",
            {"since": f"-{days} days"},
        ) as cur:
            return {r["purpose"]: r["daily"] for r in await cur.fetchall()}

    # --- Sent messages ---

    async def save_message(
        self, user_id: int, message_id: int, stories: list[tuple[int, int | None]]
    ) -> None:
        """Remember a message and the (story_id, thread_id) pairs it stands for."""
        await self._conn.execute(
            "INSERT OR IGNORE INTO sent_messages (user_id, message_id) VALUES (?, ?)",
            (user_id, message_id),
        )
        await self._conn.executemany(
            "INSERT OR REPLACE INTO message_stories "
            "(user_id, message_id, position, story_id, thread_id) VALUES (?, ?, ?, ?, ?)",
            [(user_id, message_id, i, *story) for i, story in enumerate(stories)],
        )
        await self._commit()

    async def get_story_message(self, user_id: int, story_id: int) -> int | None:
        """Telegram ID of the message that first told the user about the story."""
        async with self._conn.execute(
            "SELECT MIN(message_id) AS message_id FROM message_stories "
            "WHERE user_id = ? AND story_id = ?",
            (user_id, story_id),
        ) as cur:
            row = await cur.fetchone()
        return row["message_id"]

    async def get_message_thread(
        self, user_id: int, message_id: int, thread_id: int
    ) -> list[tuple[Article, list[Topic]]]:
        """Articles of all stories a message stands for in a thread, in its order.

        Includes sources that came after the message.
        """
        async with self._conn.execute(
            f"SELECT {self._QUEUE_COLS} FROM message_stories m "
            "JOIN articles a ON a.story_id = m.story_id "
            "JOIN sent_articles s ON s.article_id = a.id "
            "JOIN topics t ON t.id = s.topic_id AND t.user_id = m.user_id "
            "WHERE m.user_id = ? AND m.message_id = ? AND m.thread_id = ? "
            "ORDER BY m.position, a.id, t.id",
            (user_id, message_id, thread_id),
        ) as cur:
            return self._group_queue(await cur.fetchall())

    # --- Scrape log ---

    async def get_last_scrape_time(self, source: str) -> str | None:
        async with self._conn.execute(
            "SELECT last_scraped_at FROM scrape_log WHERE source = ?", (source,)
        ) as cur:
            row = await cur.fetchone()
        return row["last_scraped_at"] if row else None

    async def update_scrape_time(self, source: str) -> None:
        await self._conn.execute(
            "INSERT INTO scrape_log (source, last_scraped_at) VALUES (?, datetime('now'))"
            " ON CONFLICT(source) DO UPDATE SET last_scraped_at = datetime('now')",
            (source,),
        )
        await self._commit()

    # --- Stats ---

    async def get_user_stats(
        self, user_id: int, days: int = 7
    ) -> list[tuple[str, int]]:
        """Get per-topic article match counts for a user over the last N days.

        Returns list of (topic_text, count) for active topics.
        """
        async with self._conn.execute(
            "SELECT t.topic_text, COUNT(sa.id) as cnt "
            "FROM topics t "
            "LEFT JOIN sent_articles sa ON sa.topic_id = t.id "
            "  AND sa.sent_at >= datetime('now', ? || ' days') "
            "WHERE t.user_id = ? AND t.active = 1 "
            "GROUP BY t.id ORDER BY cnt DESC",
            (f"-{days}", user_id),
        ) as cur:
            rows = await cur.fetchall()
        return [(r["topic_text"], r["cnt"]) for r in rows]

    async def get_total_articles_count(self, days: int = 7) -> int:
        """Total articles scraped in the last N days."""
        async with self._conn.execute(
            "SELECT COUNT(*) FROM articles "
            "WHERE created_at >= datetime('now', ? || ' days')",
            (f"-{days}",),
        ) as cur:
            row = await cur.fetchone()
        return row[0]

    # --- Feedback ---

    async def save_feedback(
        self, user_id: int, article_id: int, relevant: bool
    ) -> None:
        """Save user feedback on an article's relevance."""
        await self._conn.execute(
            "INSERT INTO article_feedback (user_id, article_id, relevant) "
            "VALUES (?, ?, ?) "
            "ON CONFLICT(user_id, article_id) DO UPDATE SET relevant = ?",
            (user_id, article_id, int(relevant), int(relevant)),
        )
        await self._commit()

    async def get_feedback_stats(
        self, user_id: int
    ) -> tuple[int, int]:
        """Get (positive, negative) feedback counts for a user."""
        async with self._conn.execute(
            "SELECT "
            "  SUM(CASE WHEN relevant = 1 THEN 1 ELSE 0 END) as pos, "
            "  SUM(CASE WHEN relevant = 0 THEN 1 ELSE 0 END) as neg "
            "FROM article_feedback WHERE user_id = ?",
            (user_id,),
        ) as cur:
            row = await cur.fetchone()
        return (row["pos"] or 0, row["neg"] or 0)

    # --- Digest ---

    async def set_digest_mode(
        self, user_id: int, enabled: bool, hour: int = 9
    ) -> None:
        """Enable or disable digest mode for a user."""
        await self._conn.execute(
            "UPDATE users SET digest_mode = ?, digest_hour = ? WHERE id = ?",
            (int(enabled), hour, user_id),
        )
        await self._commit()

    async def get_users_for_digest(self, current_hour: int) -> list[User]:
        """Users whose digest is due now.

        Users who turned digest mode off get what is still queued at the next run.
        """
        async with self._conn.execute(
            f"SELECT {self._USER_COLS} FROM users "
            "WHERE (digest_mode = 1 AND digest_hour = ?) "
            "OR (digest_mode = 0 AND id IN (SELECT user_id FROM digest_queue))",
            (current_hour,),
        ) as cur:
            rows = await cur.fetchall()
        return [self._row_to_user(r) for r in rows]

    async def queue_digest_article(
        self, user_id: int, article_id: int, topic_id: int
    ) -> None:
        """Add an article to a user's digest queue."""
        await self._conn.execute(
            "INSERT OR IGNORE INTO digest_queue "
            "(user_id, article_id, topic_id) VALUES (?, ?, ?)",
            (user_id, article_id, topic_id),
        )
        await self._commit()

    _QUEUE_COLS = (
        "a.id, a.url_hash, a.source, a.title, a.url, a.summary, a.published_at, a.created_at,"
        " a.content, a.forwarded_from, a.story_id, a.event, a.thread_id,"
        " t.id as t_id, t.user_id as t_user_id, t.topic_text, t.active,"
        " t.created_at as t_created, t.paused, t.scope"
    )

    async def get_digest_queue(
        self, user_id: int
    ) -> list[tuple[Article, list[Topic]]]:
        """Return pending digest items grouped by article for a user."""
        async with self._conn.execute(
            f"SELECT {self._QUEUE_COLS} FROM digest_queue dq "
            "JOIN articles a ON a.id = dq.article_id "
            "JOIN topics t ON t.id = dq.topic_id "
            "WHERE dq.user_id = ? "
            "ORDER BY a.id, t.id",
            (user_id,),
        ) as cur:
            return self._group_queue(await cur.fetchall())

    @staticmethod
    def _group_queue(rows) -> list[tuple[Article, list[Topic]]]:
        """Combine rows with the _QUEUE_COLS of one article and one topic each."""
        grouped: dict[int, tuple[Article, list[Topic]]] = {}
        for r in rows:
            art_id = r["id"]
            if art_id not in grouped:
                grouped[art_id] = (
                    Article(
                        id=r["id"], url_hash=r["url_hash"], source=r["source"],
                        title=r["title"], url=r["url"], summary=r["summary"],
                        published_at=r["published_at"], created_at=r["created_at"],
                        content=r["content"], forwarded_from=r["forwarded_from"],
                        story_id=r["story_id"], event=r["event"], thread_id=r["thread_id"],
                    ),
                    [],
                )
            grouped[art_id][1].append(
                Topic(
                    id=r["t_id"], user_id=r["t_user_id"],
                    topic_text=r["topic_text"],
                    active=bool(r["active"]),
                    created_at=r["t_created"],
                    paused=bool(r["paused"]),
                    scope=r["scope"],
                )
            )
        return list(grouped.values())

    async def remove_from_digest_queue(self, user_id: int, article_ids: list[int]) -> None:
        """Remove delivered articles, leaving anything queued in the meantime."""
        await self._conn.executemany(
            "DELETE FROM digest_queue WHERE user_id = ? AND article_id = ?",
            [(user_id, a) for a in article_ids],
        )
        await self._commit()

    async def clear_digest_queue(self, user_id: int) -> None:
        """Clear all queued digest items for a user after sending."""
        await self._conn.execute(
            "DELETE FROM digest_queue WHERE user_id = ?", (user_id,)
        )
        await self._commit()

    async def find_repost_story(self, article: Article, window_minutes: int) -> int | None:
        """Story of an article with the same text from within the window before this one."""
        if not article.content_hash:
            return None
        async with self._conn.execute(
            "SELECT story_id FROM articles WHERE content_hash = ? AND id < ? "
            "AND created_at >= datetime(?, ? || ' minutes') AND story_id IS NOT NULL "
            "ORDER BY id LIMIT 1",
            (article.content_hash, article.id, article.created_at, f"-{window_minutes}"),
        ) as cur:
            row = await cur.fetchone()
        return row["story_id"] if row else None

    # --- Telegram channels ---

    async def add_telegram_channel(
        self, username: str, title: str, added_by_user_id: int
    ) -> int:
        await self._conn.execute(
            "INSERT INTO telegram_channels (username, title, added_by_user_id) "
            "VALUES (?, ?, ?) "
            "ON CONFLICT(username) DO UPDATE SET active = 1, title = excluded.title, "
            "added_by_user_id = excluded.added_by_user_id",
            (username, title, added_by_user_id),
        )
        await self._commit()
        async with self._conn.execute(
            "SELECT id FROM telegram_channels WHERE username = ?", (username,)
        ) as cur:
            row = await cur.fetchone()
        return row["id"]

    async def get_active_telegram_channels(self) -> list[TelegramChannel]:
        async with self._conn.execute(
            "SELECT id, username, title, added_by_user_id, active, created_at "
            "FROM telegram_channels WHERE active = 1 ORDER BY id"
        ) as cur:
            rows = await cur.fetchall()
        return [
            TelegramChannel(
                id=r["id"], username=r["username"], title=r["title"],
                added_by_user_id=r["added_by_user_id"],
                active=bool(r["active"]), created_at=r["created_at"],
            )
            for r in rows
        ]

    async def get_telegram_channel_by_username(
        self, username: str
    ) -> TelegramChannel | None:
        async with self._conn.execute(
            "SELECT id, username, title, added_by_user_id, active, created_at "
            "FROM telegram_channels WHERE username = ?",
            (username,),
        ) as cur:
            row = await cur.fetchone()
        if not row:
            return None
        return TelegramChannel(
            id=row["id"], username=row["username"], title=row["title"],
            added_by_user_id=row["added_by_user_id"],
            active=bool(row["active"]), created_at=row["created_at"],
        )

    async def deactivate_telegram_channel(self, username: str) -> None:
        await self._conn.execute(
            "UPDATE telegram_channels SET active = 0 WHERE username = ?", (username,)
        )
        await self._commit()

    async def list_channels_added_by(self, user_id: int) -> list[TelegramChannel]:
        async with self._conn.execute(
            "SELECT id, username, title, added_by_user_id, active, created_at "
            "FROM telegram_channels WHERE added_by_user_id = ? AND active = 1 ORDER BY id",
            (user_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [
            TelegramChannel(
                id=r["id"], username=r["username"], title=r["title"],
                added_by_user_id=r["added_by_user_id"],
                active=bool(r["active"]), created_at=r["created_at"],
            )
            for r in rows
        ]

    async def set_user_channel_mode(
        self, user_id: int, channel_id: int, mode: str
    ) -> None:
        await self._conn.execute(
            "INSERT INTO user_channel_modes (user_id, channel_id, mode) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id, channel_id) DO UPDATE SET mode = ?",
            (user_id, channel_id, mode, mode),
        )
        await self._commit()

    async def get_user_channel_mode(self, user_id: int, channel_id: int) -> str:
        async with self._conn.execute(
            "SELECT mode FROM user_channel_modes WHERE user_id = ? AND channel_id = ?",
            (user_id, channel_id),
        ) as cur:
            row = await cur.fetchone()
        return row["mode"] if row else "filter"

    async def get_users_with_forward_all(
        self, channel_id: int
    ) -> list[tuple[int, int]]:
        """Return [(user_id, telegram_id)] for users with forward_all mode on this channel."""
        async with self._conn.execute(
            "SELECT ucm.user_id, u.telegram_id "
            "FROM user_channel_modes ucm "
            "JOIN users u ON u.id = ucm.user_id "
            "WHERE ucm.channel_id = ? AND ucm.mode = 'forward_all'",
            (channel_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [(r["user_id"], r["telegram_id"]) for r in rows]

    # --- Forward-sent dedup ---

    async def is_article_forward_sent(self, user_id: int, article_id: int) -> bool:
        async with self._conn.execute(
            "SELECT 1 FROM forward_sent WHERE user_id = ? AND article_id = ?",
            (user_id, article_id),
        ) as cur:
            return await cur.fetchone() is not None

    async def mark_article_forward_sent(self, user_id: int, article_id: int) -> None:
        await self._conn.execute(
            "INSERT OR IGNORE INTO forward_sent (user_id, article_id) VALUES (?, ?)",
            (user_id, article_id),
        )
        await self._commit()

    # --- Cleanup ---

    async def delete_old_articles(self, days: int = 30) -> int:
        """Delete articles older than N days and their sent_articles records.

        Returns number of articles deleted.
        """
        old_clause = "SELECT id FROM articles WHERE created_at < datetime('now', ? || ' days')"
        # Delete child rows referencing old articles before deleting articles (FK constraints)
        for child_table in (
            "digest_queue", "thread_queue", "article_feedback", "sent_articles", "forward_sent"
        ):
            await self._conn.execute(
                f"DELETE FROM {child_table} WHERE article_id IN ({old_clause})",
                (f"-{days}",),
            )
        result = await self._conn.execute(
            "DELETE FROM articles "
            "WHERE created_at < datetime('now', ? || ' days')",
            (f"-{days}",),
        )
        # Threads go with their last article
        await self._conn.execute(
            "DELETE FROM translations WHERE created_at < datetime('now', ? || ' days')",
            (f"-{days}",),
        )
        old_messages = "sent_at < datetime('now', ? || ' days')"
        await self._conn.execute(
            "DELETE FROM message_stories WHERE (user_id, message_id) IN "
            f"(SELECT user_id, message_id FROM sent_messages WHERE {old_messages})",
            (f"-{days}",),
        )
        await self._conn.execute(f"DELETE FROM sent_messages WHERE {old_messages}", (f"-{days}",))
        in_use = "SELECT thread_id FROM articles WHERE thread_id IS NOT NULL"
        await self._conn.execute(f"DELETE FROM thread_messages WHERE thread_id NOT IN ({in_use})")
        await self._conn.execute(f"DELETE FROM threads WHERE id NOT IN ({in_use})")
        await self._commit()
        return result.rowcount
