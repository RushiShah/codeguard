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
    # PR intake (Plan 2).
    poll_interval_seconds: int = 120
    max_pr_files: int = 500
    max_patch_bytes: int = 200_000
    # Code index and blast radius (Plan 2B).
    max_index_files: int = 20_000
    max_index_file_bytes: int = 1_000_000
    max_base_files: int = 100
    risk_high_callers: int = 10
    risk_medium_callers: int = 3
    # Accepted Host header values (DNS-rebinding defense). Env ALLOWED_HOSTS is a JSON list.
    allowed_hosts: list[str] = ["127.0.0.1", "localhost"]
    # Serve /docs, /redoc and /openapi.json only when true.
    enable_docs: bool = False


@lru_cache
def get_settings() -> Settings:
    return Settings()
