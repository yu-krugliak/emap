"""
Worker settings: pipeline behavior comes from `config/worker.yaml`, secrets and ports from `.env`.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from emap.db.models import EventCategory, EventSeverity

DEFAULT_WORKER_CONFIG_FILE = Path("config/worker.yaml")


class ModelsConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    openrouter_base_url: str = "https://openrouter.ai/api"
    decision_model: str = Field(min_length=1)
    decision_fallback_model: str | None = None
    decision_military_threshold: float = Field(default=0.90, ge=0.0, le=1.0)
    decision_civilian_threshold: float = Field(default=0.55, ge=0.0, le=1.0)
    decision_timeout_seconds: float = Field(default=15.0, gt=0)
    extraction_model: str = Field(min_length=1)
    extraction_fallback_model: str | None = None
    extraction_timeout_seconds: float = Field(default=30.0, gt=0)
    max_retries: int = Field(default=4, ge=0, le=10)
    retry_base_seconds: float = Field(default=2.0, gt=0)
    retry_max_seconds: float = Field(default=30.0, gt=0)
    max_concurrent_requests: int = Field(default=4, ge=1)
    min_request_interval_seconds: float = Field(default=0.35, ge=0.0)


class QueueConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    batch_size: int = Field(default=4, ge=1, le=200)
    concurrency: int = Field(default=4, ge=1, le=128)
    max_attempts: int = Field(default=5, ge=1, le=50)
    lease_timeout_seconds: float = Field(default=120.0, gt=0)
    poll_interval_seconds: float = Field(default=5.0, gt=0)
    reaper_interval_seconds: float = Field(default=30.0, gt=0)
    expire_interval_seconds: float = Field(default=30.0, gt=0)


class ContextConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    reply_max_depth: int = Field(default=3, ge=1, le=10)
    recent_window_minutes: int = Field(default=15, ge=1, le=240)
    recent_limit: int = Field(default=5, ge=1, le=50)


class CredibilityConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    w_source_trust: float = Field(default=0.35, ge=0.0, le=1.0)
    w_independent_sources: float = Field(default=0.30, ge=0.0, le=1.0)
    w_detail_consistency: float = Field(default=0.15, ge=0.0, le=1.0)
    w_temporal_proximity: float = Field(default=0.10, ge=0.0, le=1.0)
    w_uncertainty_penalty: float = Field(default=-0.10, ge=-1.0, le=0.0)
    sources_decay_alpha: float = Field(default=1.2, gt=0.0)
    temporal_tau_seconds: float = Field(default=600.0, gt=0.0)
    display_threshold: float = Field(default=0.75, ge=0.0, le=1.0)


class MergeConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    window_minutes: int = Field(default=10, ge=1, le=1440)
    trust_decay_lambda: float = Field(default=1.0, gt=0.0, le=20.0)
    poll_interval_seconds: float = Field(default=5.0, gt=0.0)
    batch_size: int = Field(default=32, ge=1, le=500)


class CategoryConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    label_uk: str = Field(min_length=1)
    color: str = Field(pattern=r"^#[0-9A-Fa-f]{6}$")
    ttl_minutes: int = Field(gt=0)


class SubtypeTtlConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    local_minutes: int = Field(gt=0)
    regional_minutes: int = Field(gt=0)


class WorkerConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    models: ModelsConfig
    queue: QueueConfig = Field(default_factory=QueueConfig)
    context: ContextConfig = Field(default_factory=ContextConfig)
    credibility: CredibilityConfig = Field(default_factory=CredibilityConfig)
    merge: MergeConfig = Field(default_factory=MergeConfig)
    subtype_ttls: dict[str, SubtypeTtlConfig] = Field(default_factory=dict)
    categories: dict[EventCategory, CategoryConfig]

    @model_validator(mode="after")
    def _all_categories_present(self) -> WorkerConfig:
        missing = set(EventCategory) - set(self.categories)
        if missing:
            names = ", ".join(sorted(c.value for c in missing))
            raise ValueError(f"worker config is missing categories: {names}")
        return self

    def category(self, cat: EventCategory | str) -> CategoryConfig:
        key = cat if isinstance(cat, EventCategory) else EventCategory(cat)
        return self.categories[key]

    def ttl_minutes_for(
        self,
        cat: EventCategory | str,
        threat_subtype: str | None = None,
        severity: EventSeverity | str = EventSeverity.LOCAL,
    ) -> int:
        if threat_subtype and threat_subtype in self.subtype_ttls:
            rule = self.subtype_ttls[threat_subtype]
            sev = severity if isinstance(severity, EventSeverity) else EventSeverity(severity)
            if sev in (EventSeverity.REGIONAL, EventSeverity.STATE):
                return rule.regional_minutes
            return rule.local_minutes
        return self.category(cat).ttl_minutes


class WorkerEnvSettings(BaseSettings):
    """Secrets and deployment settings loaded from env vars / `.env`."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    openrouter_api_key: SecretStr = Field(min_length=1)
    worker_config_file: Path = DEFAULT_WORKER_CONFIG_FILE
    worker_health_port: int = Field(default=8082, ge=0, le=65535)


def load_worker_config(path: Path = DEFAULT_WORKER_CONFIG_FILE) -> WorkerConfig:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return WorkerConfig.model_validate(raw)
