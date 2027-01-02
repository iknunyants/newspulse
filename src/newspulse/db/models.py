import json
from dataclasses import dataclass, field


@dataclass
class User:
    id: int
    telegram_id: int
    created_at: str
    languages_json: str = '["en","hy"]'  # languages of the sources the user follows
    sources_json: str | None = None
    digest_mode: bool = False
    digest_hour: int = 9  # UTC hour (0-23) for digest delivery
    spoken_json: str | None = None  # None = not chosen yet, so nothing is translated

    @property
    def spoken(self) -> list[str]:
        """Languages the user speaks; other news is translated into the first one."""
        return json.loads(self.spoken_json) if self.spoken_json else []


@dataclass
class Topic:
    id: int
    user_id: int
    topic_text: str
    active: bool
    created_at: str
    paused: bool = False
    scope: str = ""  # what news belongs to the topic; empty for topics added as typed


@dataclass
class Article:
    id: int
    url_hash: str
    source: str
    title: str
    url: str
    summary: str
    published_at: str | None
    created_at: str
    content: str = ""
    forwarded_from: str | None = None
    media_url: str | None = None
    content_hash: str | None = None
    # Articles reporting the same event share a story_id: the id of the first one
    story_id: int | None = None
    event: str | None = None  # what happened, as one English sentence
    thread_id: int | None = None  # the ongoing event the story belongs to
    major: bool = False  # the story changed the course of its thread
    translated_from: str | None = None  # set on translated copies, never stored


@dataclass
class Thread:
    """An ongoing event, such as a war or an election, with all stories about it."""

    id: int
    title: str
    major_events: list[str] = field(default_factory=list)  # latest ones, oldest first


@dataclass
class SentMessage:
    message_id: int
    text: str
    markup_json: str | None  # the inline keyboard, which an edit has to send again


@dataclass
class TelegramChannel:
    id: int
    username: str
    title: str
    added_by_user_id: int
    active: bool
    created_at: str


@dataclass
class UserChannelMode:
    user_id: int
    channel_id: int
    mode: str  # 'filter' | 'forward_all'
