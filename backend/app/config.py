from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://codeguard:codeguard@127.0.0.1:5433/codeguard"
    snapshot_dir: str = "snapshots"
    admin_password_hash: str = ""
    github_token: str | None = None
    jwt_secret: str = "dev-insecure-change-me"
    max_zip_bytes: int = 200 * 1024 * 1024
    max_zip_entries: int = 50_000


@lru_cache
def get_settings() -> Settings:
    return Settings()
