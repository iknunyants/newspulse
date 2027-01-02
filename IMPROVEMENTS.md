# NewsPulse Improvements Checklist

## Status Overview

### A. User Interaction

| # | Feature | Status |
|---|---------|--------|
| A1 | Topic Pause/Resume | ✅ Done |
| A2 | Digest Mode | ✅ Done |
| A3 | Article Feedback Buttons | ✅ Done |
| A4 | Topic Suggestions | ☐ Pending |
| A5 | Search Past Articles | ☐ Pending |
| A6 | Statistics Command | ✅ Done |
| A7 | Quiet Hours | ☐ Pending |
| A8 | Reactivate Topics on Return | ✅ Done |
| A9 | Event Threads | ✅ Done |
| A10 | Guided Topic Creation | ✅ Done |
| A11 | No Lost Sources | ✅ Done |
| A12 | Translation | ✅ Done |

### B. Backend / Pipeline

| # | Feature | Status |
|---|---------|--------|
| B1 | Concurrent RSS Fetching | ✅ Done |
| B2 | Article Expiry | ✅ Done |
| B3 | Cross-Topic LLM Batching | ✅ Done |
| B4 | Fix Repository Abstraction Leaks | ✅ Done |
| B5 | Remove Phantom Russian Language | ✅ Done |
| B6 | Add Database Indexes | ✅ Done |
| B7 | Batch DB Commits | ✅ Done |
| B8 | Keyword Refresh | ✗ Dropped |
| B9 | Parallel Article Analysis | ✅ Done |
| B10 | Summaries in the Reader's Language | ✅ Done |
| B11 | Full Text for BBC and Al Jazeera | ✅ Done |

### C. Observability & Reliability

| # | Feature | Status |
|---|---------|--------|
| C1 | Structured Logging with Metrics | ☐ Pending |
| C2 | Admin Health Command | ☐ Pending |
| C3 | Source Failure Alerting | ✅ Done |
| C4 | LLM Cost Tracking | ✅ Done |

### D. Testing

| # | Feature | Status |
|---|---------|--------|
| D1 | Unit Tests for Core Logic | ✅ Done |
| D2 | Scheduler Pipeline Test | ✅ Done |

**23 done, 5 pending, 1 dropped.**

---

## A. User Interaction

- [x] **A1. Topic Pause/Resume** — `/pause_topic` and `/resume_topic` commands let users temporarily mute a topic without deleting it. Paused topics are excluded from the matching pipeline and shown with a ⏸ indicator in topic lists.

- [x] **A2. Digest Mode** — Instead of real-time per-article notifications, users can opt into a daily digest delivered at a chosen hour. Articles are still matched every cycle but queued and sent as one bundled message, reducing notification noise. Stories are grouped across sources and ranked by importance.

- [x] **A3. Article Feedback Buttons** — Each notification includes 👍/👎 inline buttons. Feedback is stored in an `article_feedback` table and can later be used to tune keyword lists or LLM prompts per user.

- [ ] **A4. Topic Suggestions** — After `/start`, suggest popular or trending topics based on what other users track or what's frequent in recent articles. Helps new users get started quickly.

- [ ] **A5. Search Past Articles** — A `/search <query>` command that searches already-scraped articles using SQLite FTS5 full-text search. Returns top 5 matches with links.

- [x] **A6. Statistics Command** — `/stats` shows per-topic article match counts for the last 7 days plus total articles scraped. Gives users confidence the bot is working and helps them tune topics.

- [ ] **A7. Quiet Hours** — Users set a "do not disturb" window (e.g., 11pm–8am). Notifications during that window are queued and delivered when it opens.

- [x] **A8. Reactivate Topics on Return** — When a user who previously blocked the bot returns via `/start`, all their deactivated topics are automatically reactivated with a welcome-back message.

- [x] **A9. Event Threads** — Stories about one ongoing event form a thread. When it gets busy, its stories arrive as one hourly update (overview and main headlines) instead of one message each; turning points are still sent at once. Digests show a thread as a single entry.

- [x] **A10. Guided Topic Creation** — The bot turns the user's words into a name and description, warns about overlapping topics and previews matching news of the last 2 days. Users can add it, ask for changes or keep their own words.

- [x] **A11. No Lost Sources** — Each later source of a story is a separate post: a silent reply to the first message, or part of the next update if the event is busy. A button under thread updates and digests lists all stories with all sources.

- [x] **A12. Translation** — Users choose the languages they speak and, separately, the languages of their sources. Headlines and summaries in other languages are translated, with a link to the original.

## B. Backend / Pipeline

- [x] **B1. Concurrent RSS Fetching** — RSS feeds are now fetched in parallel via `asyncio.gather` instead of sequentially, significantly reducing scrape cycle time.

- [x] **B2. Article Expiry** — Articles older than 30 days are automatically deleted (along with their `sent_articles` records) at the end of each scrape cycle, preventing unbounded database growth.

- [x] **B3. Cross-Topic LLM Batching** — Group relevance checks by article instead of by topic. If one article matches keywords for 5 topics, ask the LLM once "is this relevant to topics A, B, C, D, E?" instead of 5 separate calls. Cuts LLM costs proportionally to topic overlap. Since Dec 2026 one call covers all users, and the keyword filter is gone.

- [x] **B4. Fix Repository Abstraction Leaks** — Moved raw SQL from `scheduler.py` into proper repository methods (`get_telegram_id`, `deactivate_all_topics`). All DB access now goes through the repository.

- [x] **B5. Remove Phantom Russian Language** — Removed "ru" from default user languages since no Russian sources exist and it's not in `SUPPORTED_LANGUAGES`.

- [x] **B6. Add Database Indexes** — Added indexes on `topics(user_id, active)`, `articles(source)`, `articles(created_at)`, and `sent_articles(article_id/topic_id)` for query performance at scale.

- [x] **B7. Batch DB Commits** — Wrap the article-storage and notification-send phases in explicit transactions instead of committing after each individual insert. Reduces I/O overhead during scrape cycles.

- [~] **B8. Keyword Refresh** — ~~Dropped.~~ Regenerating keywords with the same model and same topic text produces essentially identical output (model has a fixed training cutoff, no access to recent events). This would waste LLM API calls with no benefit.

- [x] **B9. Parallel Article Analysis** — The LLM checks and summarises 5 articles at a time; only comparing them with each other stays in order. A batch of 10 takes about 21 instead of 45 seconds, and a backlog after an outage clears about twice as fast.

- [x] **B10. Summaries in the Reader's Language** — Headline and summary are written in the languages of an article's readers in one call, instead of summarising in Armenian and translating that.

- [x] **B11. Full Text for BBC and Al Jazeera** — Their feeds have one sentence per article. The bot now reads the article page, so relevance checks and summaries have the facts.

- [x] **B12. Better LLM Model** — Mistral 5 Flash instead of Gemini Flash: in a test on real articles it made no factual errors and grouped stories and threads better, at about the same cost. Gemini still handles long lists and steps in when Mistral fails.

## C. Observability & Reliability

- [ ] **C1. Structured Logging with Metrics** — Add counters for articles scraped per source, keyword matches, LLM calls, notifications sent, and errors. Log as structured JSON for easy aggregation.

- [ ] **C2. Admin Health Command** — An admin-only `/health` command showing last scrape time per source, articles scraped in last cycle, and any recent errors. Useful for the bot operator.

- [x] **C3. Source Failure Alerting** — The admin (`ADMIN_TELEGRAM_ID`) gets a Telegram message when a source returns nothing for 3 hours, the LLM keeps failing, a digest can't be delivered, or a scrape cycle crashes, and another when it recovers.

- [x] **C4. LLM Cost Tracking** — Costs per day and pipeline step are stored in the `llm_usage` table and logged every cycle. The admin is warned about 5 days before the OpenRouter credit runs out.

## D. Testing

- [x] **D1. Unit Tests for Core Logic** — Added unit tests for repository CRUD, keyword matching, pause/resume, feedback, stats, and article expiry (36 tests total).

- [x] **D2. Scheduler Pipeline Test** — End-to-end test of `scrape_and_notify` with mocked scrapers and mocked Telegram API, verifying the full scrape → store → match → notify flow.
