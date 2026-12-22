from functools import lru_cache
from typing import Literal

from pydantic import Field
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
    # Deterministic analysis tools in Docker (Plan 2C).
    docker_bin: str = "docker"
    # Env TOOLS_ENABLED is a JSON list.
    tools_enabled: list[str] = ["semgrep", "gitleaks", "ruff"]
    semgrep_image: str = "semgrep/semgrep:1.99.0"
    gitleaks_image: str = "zricethezav/gitleaks:v8.21.2"
    ruff_image: str = "ghcr.io/astral-sh/ruff:0.8.4"
    tool_timeout_seconds: int = 180
    tools_total_budget_seconds: int = 600
    tool_memory: str = "1g"
    tool_cpus: str = "1.0"
    tool_pids_limit: int = 256
    tool_max_output_bytes: int = 20 * 1024 * 1024
    max_findings_per_tool: int = 500
    ruff_select: str = "E9,F63,F7,F82"
    extra_semgrep_rules_dir: str | None = None
    # Relative to backend/.
    rules_dir: str = "rules"
    # Owner coding standards (Plan 3B): executable rules run in the Semgrep sandbox. The
    # per-run rule files are written under standards_tmp_dir (relative to backend/; never
    # inside the snapshot store) and removed after the run.
    standards_enabled: bool = True
    standards_tmp_dir: str = "standards-tmp"
    # AI review (Plan 2D). Env ANTHROPIC_API_KEY.
    ai_provider: str = "anthropic"
    ai_model: str = "claude-opus-5-5"
    ai_effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    anthropic_api_key: str | None = None
    # Shared by adaptive thinking (always on for claude-opus-5-5) and the reply text.
    ai_max_output_tokens: int = 16000
    ai_timeout_seconds: int = 300
    ai_max_retries: int = 1
    ai_max_input_chars: int = 120_000
    ai_max_ai_findings: int = 15
    ai_monthly_token_cap: int = 5_000_000
    review_wait_seconds: int = 900
    # Posting approved reviews to GitHub (Plan 3A). Off until the owner turns it on.
    github_write_enabled: bool = False
    # A review holds at most 50 inline comments; GitHub caps a comment body at 65,536.
    post_max_inline: int = Field(20, ge=1, le=50)
    summary_max_chars: int = Field(60000, ge=1000, le=65000)
    # Whole-codebase scan (Plan 4).
    scan_max_findings_per_tool: int = 2000
    scan_top_findings: int = 20
    scan_ai_max_files: int = 15
    scan_ai_max_file_chars: int = 12_000
    # Accepted Host header values (DNS-rebinding defense). Env ALLOWED_HOSTS is a JSON list.
    allowed_hosts: list[str] = ["127.0.0.1", "localhost"]
    # Serve /docs, /redoc and /openapi.json only when true.
    enable_docs: bool = False


@lru_cache
def get_settings() -> Settings:
    return Settings()
