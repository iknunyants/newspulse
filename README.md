# NewsPulse

A Telegram bot that monitors news sources and sends you articles matching your topics of interest.

<img src="docs/logo.jpg" alt="NewsPulse logo" width="200">

## Features

- **Topic-based monitoring** — describe what you're interested in (e.g., "AI developments in Armenia") and get relevant articles delivered to your Telegram
- **Smart matching** — an LLM checks every article against your topics, whatever its language
- **One notification per story** — further sources of the same news arrive without a sound, as replies to the first message
- **Daily digest** — optional: one ranked summary a day instead of single messages
- **Multiple sources** — RSS feeds, web scraping and public Telegram channels
- **Multi-user** — anyone can use the bot with their own set of topics

## Bot commands

| Command | Description |
|---------|-------------|
| `/start` | Start the bot |
| `/add_topic <description>` | Add a topic to monitor |
| `/list_topics` | Show your active topics |
| `/remove_topic` | Remove a topic |
| `/help` | Show help |

## Setup

### Prerequisites

- Python 3.12+
- [uv](https://docs.astral.sh/uv/) package manager
- A Telegram bot token (from [@BotFather](https://t.me/BotFather))
- An OpenRouter API key (from [openrouter.ai/keys](https://openrouter.ai/keys))

### Configuration

```bash
cp .env.example .env
```

Edit `.env` and fill in your tokens:

```
TELEGRAM_BOT_TOKEN=your_token_here
OPENROUTER_API_KEY=your_key_here
```

Optionally set `ADMIN_TELEGRAM_ID` to your numeric Telegram ID. The bot then messages you when a news source, the LLM or a digest keeps failing, and again when it recovers.

### Run locally

```bash
uv sync
uv run python -m newspulse
```

### Run with Docker

```bash
sudo docker compose up --build -d
```

View logs:

```bash
sudo docker compose logs -f
```

## How it works

1. Users add topics via `/add_topic`. The bot suggests a clear name and description, points out overlaps with their other topics and shows what the topic would have brought in the last 2 days
2. Every 5 minutes, the bot scrapes all configured news sources
3. The LLM checks each new article against the topics of all users in one call
4. Relevant articles are summarised and compared with the stories of the last 36 hours, so that another source of the same news is recognised: it arrives as a silent reply to the first message
5. Each new story is placed in a thread: one per ongoing event, such as a war or an election
6. Articles are sent to the user's Telegram chat as replies within their thread. Once a thread gets busy (3 stories in 3 hours), further stories and sources are collected into one update an hour, with an overview and the main headlines; a button lists all stories and sources. Turning points are still sent at once
7. In digest mode, articles are collected for a daily digest instead. It shows each busy thread as one entry, the 10 most important entries with a summary and the rest as headlines

Users choose the languages they speak and the languages of their sources with `/languages`. News in any other language arrives with a translated headline and summary and a link to the original.

## News sources

### RSS feeds
- BBC World News
- Al Jazeera
- CivilNet, NEWS.am, Azatutyun, Hetq, Mediamax (Armenia)
- APA (Azerbaijan)

### Web scraping
- Arka.am, 1Lurer (Armenia)
- Public Telegram channels added by users
