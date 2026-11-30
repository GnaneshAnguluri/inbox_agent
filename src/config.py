from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


GOOGLE_SCOPES: list[str] = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/calendar.events",
]


class Settings(BaseSettings):
    """Application configuration loaded from environment variables."""

    app_name: str = "Inbox Agent"
    env: str = "development"
    agent_mode: str = "sandbox"
    owner_name: str = "Gnanesh"
    log_level: str = "INFO"
    dry_run: bool = True
    database_path: str = "agentware.db"
    timezone: str = "Asia/Kolkata"
    google_credentials_path: str = "credentials/credentials.json"
    google_token_path: str = "credentials/token.json"
    gmail_credentials_path: str = "credentials/credentials.json"
    calendar_credentials_path: str = "credentials/calendar_credentials.json"

    llm_provider: str = "gemini"
    llm_model: str = "gemini-3.5-flash-lite"
    gemini_api_key: str = ""
    auto_execute_max_risk: str = "medium"
    work_start_hour: int = 9
    work_end_hour: int = 18
    sandbox_mode: bool = True

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")


@lru_cache
def get_settings() -> Settings:
    return Settings()
