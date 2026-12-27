from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables and .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_host: str = "0.0.0.0"
    app_port: int = 8000
    public_base_url: str = "http://localhost:8000"

    database_url: str = "sqlite+aiosqlite:///./maimai_queue.db"
    redis_url: str = "redis://localhost:6379/0"

    onebot_token: str = "change-me-onebot-token"
    admin_password: str = "change-me-admin-password"
    cookie_secure: bool = False

    default_arcade_name: str = "舞萌DX #1"
    default_arcade_short_name: str = ""
    default_arcade_qq_group_id: int = 0
    default_arcade_bot_self_id: int = 0
    default_device_token: str = ""

    scheduler_interval_sec: float = 5.0
    offline_timeout_sec: int = 120
    max_players_per_round: int = 2
    join_window_sec: int = 60
    bind_code_ttl_sec: int = 300
    qr_token_ttl_sec: int = 60
    qr_rate_limit_sec: int = 30
    bot_query_cd_sec: int = 10
    bot_broadcast_cd_sec: int = 180
    bot_send_interval_sec: float = 1.8
    bot_circuit_breaker_sec: int = 60
    bot_rpc_timeout_sec: float = 5.0


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
