import aiosqlite

CREATE_USERS = """
CREATE TABLE IF NOT EXISTS users (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_id INTEGER UNIQUE NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
)
"""

CREATE_TOPICS = """
CREATE TABLE IF NOT EXISTS topics (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       INTEGER NOT NULL REFERENCES users(id),
    topic_text    TEXT NOT NULL,
    keywords_json TEXT NOT NULL DEFAULT '[]',  -- no longer used
    active        INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
)
"""

CREATE_ARTICLES = """
CREATE TABLE IF NOT EXISTS articles (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    url_hash     TEXT UNIQUE NOT NULL,
    source       TEXT NOT NULL,
    title        TEXT NOT NULL,
    url          TEXT NOT NULL,
    summary      TEXT NOT NULL DEFAULT '',
    published_at TEXT,
    created_at   TEXT NOT NULL DEFAULT (datetime('now'))
)
"""

CREATE_SENT_ARTICLES = """
CREATE TABLE IF NOT EXISTS sent_articles (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    article_id INTEGER NOT NULL REFERENCES articles(id),
    topic_id   INTEGER NOT NULL REFERENCES topics(id),
    sent_at    TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (article_id, topic_id)
)
"""

CREATE_SCRAPE_LOG = """
CREATE TABLE IF NOT EXISTS scrape_log (
    source         TEXT PRIMARY KEY,
    last_scraped_at TEXT NOT NULL
)
"""


async def init_db(conn: aiosqlite.Connection) -> None:
    await conn.execute("PRAGMA journal_mode=WAL")
    await conn.execute("PRAGMA foreign_keys=ON")
    await conn.execute(CREATE_USERS)
    await conn.execute(CREATE_TOPICS)
    await conn.execute(CREATE_ARTICLES)
    await conn.execute(CREATE_SENT_ARTICLES)
    await conn.execute(CREATE_SCRAPE_LOG)
    # Migrations for existing databases
    try:
        await conn.execute("ALTER TABLE articles ADD COLUMN content TEXT NOT NULL DEFAULT ''")
    except Exception:
        pass  # Column already exists
    try:
        default = '["en","hy"]'
        await conn.execute(
            f"ALTER TABLE users ADD COLUMN languages_json TEXT NOT NULL DEFAULT '{default}'"
        )
    except Exception:
        pass  # Column already exists
    try:
        await conn.execute("ALTER TABLE users ADD COLUMN sources_json TEXT DEFAULT NULL")
    except Exception:
        pass  # Column already exists
    try:
        await conn.execute(
            "ALTER TABLE topics ADD COLUMN paused INTEGER NOT NULL DEFAULT 0"
        )
    except Exception:
        pass  # Column already exists
    # Performance indexes
    for idx_sql in [
        "CREATE INDEX IF NOT EXISTS idx_topics_user_active "
        "ON topics(user_id, active)",
        "CREATE INDEX IF NOT EXISTS idx_articles_source "
        "ON articles(source)",
        "CREATE INDEX IF NOT EXISTS idx_articles_created "
        "ON articles(created_at)",
        "CREATE INDEX IF NOT EXISTS idx_sent_articles_article "
        "ON sent_articles(article_id)",
        "CREATE INDEX IF NOT EXISTS idx_sent_articles_topic "
        "ON sent_articles(topic_id)",
    ]:
        await conn.execute(idx_sql)
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS article_feedback ("
        "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "  user_id INTEGER NOT NULL REFERENCES users(id),"
        "  article_id INTEGER NOT NULL REFERENCES articles(id),"
        "  relevant INTEGER NOT NULL,"
        "  created_at TEXT NOT NULL DEFAULT (datetime('now')),"
        "  UNIQUE(user_id, article_id)"
        ")"
    )
    try:
        await conn.execute(
            "ALTER TABLE users ADD COLUMN digest_mode INTEGER NOT NULL DEFAULT 0"
        )
    except Exception:
        pass  # Column already exists
    try:
        await conn.execute(
            "ALTER TABLE users ADD COLUMN digest_hour INTEGER NOT NULL DEFAULT 9"
        )
    except Exception:
        pass  # Column already exists
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS digest_queue ("
        "  id         INTEGER PRIMARY KEY AUTOINCREMENT,"
        "  user_id    INTEGER NOT NULL REFERENCES users(id),"
        "  article_id INTEGER NOT NULL REFERENCES articles(id),"
        "  topic_id   INTEGER NOT NULL REFERENCES topics(id),"
        "  queued_at  TEXT NOT NULL DEFAULT (datetime('now')),"
        "  UNIQUE(user_id, article_id, topic_id)"
        ")"
    )
    # Telegram channel monitoring
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS telegram_channels ("
        "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "  username TEXT UNIQUE NOT NULL,"
        "  title TEXT NOT NULL,"
        "  added_by_user_id INTEGER NOT NULL REFERENCES users(id),"
        "  active INTEGER NOT NULL DEFAULT 1,"
        "  created_at TEXT NOT NULL DEFAULT (datetime('now'))"
        ")"
    )
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS user_channel_modes ("
        "  user_id INTEGER NOT NULL REFERENCES users(id),"
        "  channel_id INTEGER NOT NULL REFERENCES telegram_channels(id),"
        "  mode TEXT NOT NULL DEFAULT 'filter',"
        "  PRIMARY KEY (user_id, channel_id)"
        ")"
    )
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS forward_sent ("
        "  user_id INTEGER NOT NULL REFERENCES users(id),"
        "  article_id INTEGER NOT NULL REFERENCES articles(id),"
        "  sent_at TEXT NOT NULL DEFAULT (datetime('now')),"
        "  PRIMARY KEY (user_id, article_id)"
        ")"
    )
    # Threads: ongoing events that stories belong to
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS threads ("
        "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "  title TEXT NOT NULL,"
        "  created_at TEXT NOT NULL DEFAULT (datetime('now'))"
        ")"
    )
    # Stories waiting for the next update of a busy thread
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS thread_queue ("
        "  user_id INTEGER NOT NULL REFERENCES users(id),"
        "  article_id INTEGER NOT NULL REFERENCES articles(id),"
        "  queued_at TEXT NOT NULL DEFAULT (datetime('now')),"
        "  PRIMARY KEY (user_id, article_id)"
        ")"
    )
    # Last Telegram message of each thread per user; the next one replies to it
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS thread_messages ("
        "  user_id INTEGER NOT NULL REFERENCES users(id),"
        "  thread_id INTEGER NOT NULL REFERENCES threads(id),"
        "  message_id INTEGER NOT NULL,"
        "  PRIMARY KEY (user_id, thread_id)"
        ")"
    )
    # Messages users got, so that later articles can reply to them and lists can be opened
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS sent_messages ("
        "  user_id INTEGER NOT NULL REFERENCES users(id),"
        "  message_id INTEGER NOT NULL,"
        "  sent_at TEXT NOT NULL DEFAULT (datetime('now')),"
        "  PRIMARY KEY (user_id, message_id)"
        ")"
    )
    # All stories a message stands for, also those it only counts ("and 9 more").
    # thread_id is set if the message shows the story as part of a thread.
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS message_stories ("
        "  user_id INTEGER NOT NULL,"
        "  message_id INTEGER NOT NULL,"
        "  position INTEGER NOT NULL,"
        "  story_id INTEGER NOT NULL,"
        "  thread_id INTEGER,"
        "  PRIMARY KEY (user_id, message_id, position),"
        "  FOREIGN KEY (user_id, message_id) REFERENCES sent_messages(user_id, message_id)"
        ")"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_message_stories_story "
        "ON message_stories(user_id, story_id)"
    )
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS translations ("
        "  text TEXT NOT NULL,"
        "  language TEXT NOT NULL,"
        "  translation TEXT NOT NULL,"
        "  created_at TEXT NOT NULL DEFAULT (datetime('now')),"
        "  PRIMARY KEY (text, language)"
        ")"
    )
    # What LLM calls cost (dollars), per UTC day and step of the pipeline
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS llm_usage ("
        "  day TEXT NOT NULL DEFAULT (date('now')),"
        "  purpose TEXT NOT NULL,"
        "  model TEXT NOT NULL,"
        "  calls INTEGER NOT NULL,"
        "  prompt_tokens INTEGER NOT NULL,"
        "  completion_tokens INTEGER NOT NULL,"
        "  cost REAL NOT NULL,"
        "  PRIMARY KEY (day, purpose, model)"
        ")"
    )
    for col_sql in [
        "ALTER TABLE articles ADD COLUMN forwarded_from TEXT",
        "ALTER TABLE articles ADD COLUMN media_url TEXT",
        "ALTER TABLE articles ADD COLUMN content_hash TEXT",
        # 1 = still has to be matched/delivered; retried every cycle until done
        "ALTER TABLE articles ADD COLUMN needs_match INTEGER NOT NULL DEFAULT 0",
        # Articles reporting the same event share the id of the first one
        "ALTER TABLE articles ADD COLUMN story_id INTEGER",
        "ALTER TABLE articles ADD COLUMN event TEXT",
        # The ongoing event the story belongs to, and whether it changed its course
        "ALTER TABLE articles ADD COLUMN thread_id INTEGER",
        "ALTER TABLE articles ADD COLUMN major INTEGER NOT NULL DEFAULT 0",
        # 1 = deactivated because the user blocked the bot (not removed by the user)
        "ALTER TABLE topics ADD COLUMN auto_deactivated INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE topics ADD COLUMN scope TEXT NOT NULL DEFAULT ''",
        # Languages the user speaks; NULL until they choose
        "ALTER TABLE users ADD COLUMN spoken_json TEXT",
        "ALTER TABLE users ADD COLUMN languages_asked INTEGER NOT NULL DEFAULT 0",
        # Were needed while later sources were added to messages by editing them
        "ALTER TABLE sent_messages DROP COLUMN text",
        "ALTER TABLE sent_messages DROP COLUMN markup_json",
    ]:
        try:
            await conn.execute(col_sql)
        except Exception:
            pass
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_articles_content_hash "
        "ON articles(content_hash, created_at)"
    )
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_articles_story ON articles(story_id)")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_articles_thread ON articles(thread_id)")
    await conn.commit()
