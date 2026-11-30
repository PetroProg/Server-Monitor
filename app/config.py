"""Application configuration loaded from environment variables (.env)."""

from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Typed settings for the Server-Monitor service."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    APP_ENV: str = "production"
    LOG_LEVEL: str = "INFO"
    APP_PORT: int = 8085

    # Beszel Hub connection (read-only API)
    BESZEL_URL: str = "http://beszel:8090"
    BESZEL_EMAIL: str = ""
    BESZEL_PASSWORD: str = ""
    BESZEL_TIMEOUT_SECONDS: float = 3.0

    # News-AI companion API for Nokia 6.1 battery history
    NEWS_AI_API_URL: str = "http://news_ai_app:8000"
    NEWS_AI_TIMEOUT_SECONDS: float = 4.0

    # Project health-check catalog (strict anti-SSRF allowlist + short timeouts + TTL cache)
    HEALTHCHECK_TIMEOUT_SECONDS: float = 2.5
    HEALTHCHECK_CACHE_TTL_SECONDS: float = 12.0
    HEALTHCHECK_ALLOWED_HOSTS: str = (
        "127.0.0.1,localhost,petroprog,flex5,desktop-na86l48,"
        "100.107.4.120,100.100.220.48,100.114.251.81,"
        "192.168.178.65,192.168.178.55,"
        "petroprog.tail703e6c.ts.net,flex5.tail703e6c.ts.net,desktop-na86l48.tail703e6c.ts.net,"
        "beszel,server-monitor,news_ai_app,vpn-controler"
    )
    PROJECTS_CATALOG_JSON: str = ""
    DESKTOP_OLLAMA_URL: str = "http://100.114.251.81:11434/api/version"

    # Public ports for external quick links on Agents page
    BESZEL_PUBLIC_PORT: int = 8090
    ADGUARD_PUBLIC_PORT: int = 3053


@lru_cache
def get_settings() -> Settings:
    """Return cached Settings singleton."""
    return Settings()


settings = get_settings()
