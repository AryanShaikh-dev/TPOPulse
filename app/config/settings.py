"""Application configuration settings."""

from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Typed application settings loaded from environment variables or .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Target API
    tpo_base_url: str = "https://tpoapi.vierp.in"
    tpo_frontend_url: str = "https://tpo.vierp.in"
    tpo_companies_endpoint: str = "/TPOCompanyScheduling/newschedulesdcopanies"

    # Persistent Browser Profile (Rules 1-3: no HTTPX/storage_state replay)
    browser_profile_dir: Path = Path("./secrets/chrome_profile")
    browser_cdp_url: str | None = None

    # Polling & HTTP Client
    poll_interval_seconds: int = Field(default=900, ge=1)
    min_poll_interval_seconds: int = Field(default=300, ge=60)
    allow_fast_polling_override: bool = False
    poll_jitter_ratio: float = Field(default=0.10, ge=0.0, le=0.5)

    http_connect_timeout_seconds: float = Field(default=10.0, gt=0)
    http_read_timeout_seconds: float = Field(default=30.0, gt=0)
    http_total_timeout_seconds: float = Field(default=45.0, gt=0)
    http_max_retries: int = Field(default=3, ge=0, le=10)
    http_backoff_base_seconds: float = Field(default=2.0, gt=0)

    # Profile metadata check (no replay)
    session_state_path: Path = Path("./secrets/chrome_profile")
    secrets_dir: Path = Path("/run/secrets")

    # Database (Phase 3+)
    database_url: str = "postgresql+psycopg://tpo:tpo@localhost:5432/tpo_monitor"

    # Change detection (Phase 4+)
    enable_update_notifications: bool = True
    suspicious_shrink_ratio: float = Field(default=0.50, gt=0.0, le=1.0)

    # Telegram notifications (Phase 5+)
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    telegram_max_attempts: int = Field(default=5, ge=1, le=20)
    telegram_rate_limit_seconds: float = Field(default=1.0, ge=0.0)
    telegram_digest_threshold: int = Field(default=10, ge=1)
    alert_cooldown_seconds: int = Field(default=14400, ge=60)
    owner_telegram_id: int | None = None
    mfa_prompt_timeout_seconds: int = Field(default=120, ge=30, le=600)
    telegram_poll_timeout_seconds: int = Field(default=25, ge=5, le=50)

    # Scheduler, Health & Admin (Phase 6+)
    heartbeat_alert_hours: float = Field(default=6.0, gt=0)
    degraded_alert_threshold: int = Field(default=3, ge=1)
    admin_api_key: str | None = None

    # Quiet hours (Milestone 3)
    quiet_hours_enabled: bool = True
    quiet_hours_start: str = "23:00"
    quiet_hours_end: str = "07:00"
    quiet_hours_timezone: str = "Asia/Kolkata"

    # Cost Guard (Estimates)
    azure_vm_sku: str = "Standard_B2als_v2"
    azure_region: str = "indiasouthcentral"
    hourly_price_usd: float = Field(default=0.0156, gt=0.0)
    disk_ip_usd_per_month: float = Field(default=6.0, ge=0.0)
    credit_total_usd: float = Field(default=100.0, gt=0.0)
    credit_start_date: str | None = None
    cost_report_hour_ist: int = Field(default=8, ge=0, le=23)
    auto_deallocate_at_pct: float | None = Field(default=None, gt=0.0, le=100.0)
    nightly_shutdown_script: Path = Path("/opt/tpo-monitor/ops/nightly_shutdown.sh")

    # Logging
    log_level: str = "INFO"
    log_json: bool = True

    @model_validator(mode="after")
    def validate_poll_interval_floor(self) -> "Settings":
        """Enforce minimum polling interval unless explicitly overridden."""
        if (
            not self.allow_fast_polling_override
            and self.poll_interval_seconds < self.min_poll_interval_seconds
        ):
            raise ValueError(
                f"poll_interval_seconds ({self.poll_interval_seconds}) cannot be below "
                f"min_poll_interval_seconds ({self.min_poll_interval_seconds}) "
                "unless allow_fast_polling_override=true."
            )
        return self

    @model_validator(mode="after")
    def validate_cdp_localhost_only(self) -> "Settings":
        """Ensure CDP URL, if configured, binds only to localhost/127.0.0.1."""
        if self.browser_cdp_url:
            host = (urlparse(self.browser_cdp_url).hostname or "").lower()
            if host not in ("127.0.0.1", "localhost"):
                raise ValueError(
                    f"browser_cdp_url host '{host}' is not allowed; must be 127.0.0.1 or localhost."
                )
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached application settings instance."""
    return Settings()

