"""App settings loaded from env vars and `.env`.

Split into two classes so commands that don't touch Telegram (``sources sync``, alembic)
only need ``DATABASE_URL``: `Settings` holds the DB URL and listener knobs (all with
defaults), while `TelegramSettings` (``TG_`` prefix) is only loaded by ``login``, ``check``,
and ``run``.
"""

from enum import StrEnum
from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

_ENV = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")


class SessionRole(StrEnum):
    """Pick which Telegram session file a command uses.

    Each role maps to its own logged-in device on the account so ``check`` can inspect
    channel history while the listener is running. Sharing one session file between two
    processes triggers ``AUTH_KEY_DUPLICATED``, so we take an advisory lock per role.
    """

    LISTENER = "listener"
    CHECK = "check"


class Settings(BaseSettings):
    model_config = _ENV

    database_url: str

    # On first start (null cursor), only look back this many hours.
    backfill_initial_hours: float = Field(default=2, gt=0)
    # If a cursor hasn't been verified in this long (e.g., a source re-enabled after months),
    # fall back to the initial window instead of pulling the entire gap.
    backfill_max_gap_hours: float = Field(default=48, gt=0)
    # If Telegram hits us with a FloodWait longer than this, bail on backfilling that source until
    # it clears.
    flood_wait_max_seconds: float = Field(default=900, gt=0)
    # Per-statement cap so a hung DB actually registers as an outage.
    db_command_timeout_seconds: float = Field(default=10, gt=0)
    # How often we run periodic reconciliation.
    reconcile_minutes: float = Field(default=10, gt=0)
    # In-memory buffer cap during a DB outage, plus how long we'll wait it out before giving up.
    buffer_max: int = Field(default=10_000, gt=0)
    db_outage_max_seconds: float = Field(default=30, gt=0)
    # Flush write batches every batch_flush_ms or once we hit batch_max messages.
    batch_flush_ms: int = Field(default=200, gt=0)
    batch_max: int = Field(default=50, gt=0)
    # Let Telethon automatically sleep through FloodWait errors up to this many seconds.
    flood_sleep_threshold: int = Field(default=60, gt=0)
    # How often we ping the advisory lock connection.
    lock_heartbeat_seconds: float = Field(default=5, gt=0)
    # Fallback interval for reloading sources if we miss a sources_changed notification.
    sources_reload_seconds: float = Field(default=60, gt=0)
    # How long to keep draining queued writes during shutdown.
    shutdown_flush_seconds: float = Field(default=10, gt=0)


class TelegramSettings(BaseSettings):
    model_config = SettingsConfigDict(**_ENV, env_prefix="TG_")

    api_id: int = Field(gt=0)
    api_hash: SecretStr = Field(min_length=1)
    # Only used by `login`; if unset, `login` prompts for it.
    phone: str | None = None
    # Session files are stored here as <role>.session (ignored by git and docker via data/).
    session_dir: Path = Path("data/session")

    # Reconnect policy. Telethon nests its retry loops, so a retry count doesn't cleanly bound
    # total time. Instead we retry forever (-1) at roughly one attempt every <= timeout +
    # retry_delay
    # seconds, and let the listener bail after disconnected_max_seconds of being offline.
    connection_retries: int = Field(default=-1, ge=-1)
    retry_delay: float = Field(default=2, ge=0)
    timeout: float = Field(default=4, gt=0)
    disconnected_max_seconds: float = Field(default=900, gt=0)

    def session_path(self, role: SessionRole) -> Path:
        return self.session_dir / f"{role.value}.session"


@lru_cache
def get_settings() -> Settings:
    return Settings()  # reads database_url from env or .env


@lru_cache
def get_telegram_settings() -> TelegramSettings:
    return TelegramSettings()  # reads TG_* vars from env or .env
