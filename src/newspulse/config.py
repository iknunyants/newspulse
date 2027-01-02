from pathlib import Path

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    telegram_bot_token: str
    openrouter_api_key: str
    database_path: Path = Path("data/newspulse.db")
    scrape_interval_minutes: int = 5
    thread_update_minutes: int = 60  # how long a busy thread collects stories
    log_level: str = "INFO"
    max_topics_per_user: int = 20
    llm_model: str = "mistralai/mistral-5-flash"
    llm_model_stories: str = "mistralai/mistral-5-flash"
    # For long lists, and when one of the others fails
    llm_model_fallback: str = "google/gemini-3-flash-preview"
    max_channels_per_user: int = 10
    telegram_dedup_window_minutes: int = 360
    admin_telegram_id: int | None = None  # receives failure alerts

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8", "extra": "ignore"}


settings = Settings()
