"""OpenTelemetry metrics for the worker, plus an in-process LLM usage and cost tracker.

Prometheus naming follows the same conventions as the listener (see `emap.observability.metrics`).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from opentelemetry import metrics

from emap.db.models import ModelCallStage, ModelCallStatus
from emap.observability.metrics import observations
from emap.worker.protocols import ModelCallRecord

log = logging.getLogger(__name__)

STAGE_BUCKETS = (0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 3.0, 5.0, 10.0, 30.0)
LAG_BUCKETS = (0.5, 1.0, 2.0, 3.0, 5.0, 10.0, 30.0, 60.0, 300.0)

_meter = metrics.get_meter("emap.worker")

MESSAGES_PROCESSED = _meter.create_counter(
    "worker.messages.processed",
    unit="{message}",
    description="Raw messages processed by outcome",
)
STAGE_DURATION = _meter.create_histogram(
    "worker.stage.duration",
    unit="s",
    description="Wall-clock duration of individual worker pipeline stages",
    explicit_bucket_boundaries_advisory=STAGE_BUCKETS,
)
E2E_LAG = _meter.create_histogram(
    "worker.e2e.lag",
    unit="s",
    description="Processing completion time minus published_at for live posts (target <= 5 s)",
    explicit_bucket_boundaries_advisory=LAG_BUCKETS,
)
LLM_CALLS = _meter.create_counter(
    "worker.llm.calls",
    unit="{call}",
    description="ModelGateway requests by stage, model_id, and status",
)
LLM_LATENCY = _meter.create_histogram(
    "worker.llm.latency",
    unit="s",
    description="ModelGateway request latency per call",
    explicit_bucket_boundaries_advisory=STAGE_BUCKETS,
)
LLM_COST_USD = _meter.create_counter(
    "worker.llm.cost.usd",
    unit="{USD}",
    description="Accumulated OpenRouter cost in USD by stage (Decision vs Geo) and model",
)
LLM_TOKENS = _meter.create_counter(
    "worker.llm.tokens",
    unit="{token}",
    description="Tokens consumed by OpenRouter calls (direction=prompt|completion)",
)
LLM_FALLBACKS = _meter.create_counter(
    "worker.llm.fallbacks",
    unit="{fallback}",
    description="OpenRouter requests that fell back to a secondary model",
)
EVENTS_EXPIRED = _meter.create_counter(
    "worker.events.expired",
    unit="{event}",
    description="Events marked is_expired=true by EventExpirer",
)
EVENTS_MERGED = _meter.create_counter(
    "worker.events.merged",
    unit="{event}",
    description="Duplicate events merged into canonical events by EventMerger",
)
LEASES_RECLAIMED = _meter.create_counter(
    "worker.leases.reclaimed",
    unit="{message}",
    description="Stuck processing rows recovered by lease reaper",
)

_bound = False


@dataclass
class StageLLMStats:
    """Running counters and USD spend for a single OpenRouter stage (Decision or Geo)."""

    calls: int = 0
    ok: int = 0
    errors: int = 0
    timeouts: int = 0
    fallbacks: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_latency_ms: int = 0
    cost_usd: Decimal = Decimal("0")

    @property
    def avg_latency_ms(self) -> float:
        return round(self.total_latency_ms / self.calls, 1) if self.calls else 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "ok": self.ok,
            "errors": self.errors,
            "timeouts": self.timeouts,
            "fallbacks": self.fallbacks,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "avg_latency_ms": self.avg_latency_ms,
            "cost_usd": float(self.cost_usd),
        }


class LLMStatsTracker:
    """Collects Decision (``relevance``) and Geo (``extraction``) LLM usage and spend for periodic
    log summaries.
    """

    def __init__(self) -> None:
        self.decision = StageLLMStats()
        self.geo = StageLLMStats()

    def _bucket(self, stage: ModelCallStage) -> StageLLMStats:
        return self.decision if stage == ModelCallStage.RELEVANCE else self.geo

    def record(self, calls: list[ModelCallRecord]) -> None:
        if not calls:
            return
        primary_model = calls[0].model_id
        fallback_seen = False
        for call in calls:
            bucket = self._bucket(call.stage)
            bucket.calls += 1
            bucket.total_latency_ms += call.latency_ms
            if call.status == ModelCallStatus.OK:
                bucket.ok += 1
            elif call.status == ModelCallStatus.TIMEOUT:
                bucket.timeouts += 1
            else:
                bucket.errors += 1
            if call.prompt_tokens is not None:
                bucket.prompt_tokens += call.prompt_tokens
            if call.completion_tokens is not None:
                bucket.completion_tokens += call.completion_tokens
            if call.cost_usd is not None:
                bucket.cost_usd += call.cost_usd
            if not fallback_seen and call.model_id != primary_model:
                bucket.fallbacks += 1
                fallback_seen = True

    @property
    def total_cost_usd(self) -> Decimal:
        return self.decision.cost_usd + self.geo.cost_usd

    def summary_line(self) -> str:
        d, g = self.decision, self.geo
        return (
            f"LLM stats | "
            f"decision: calls={d.calls} (ok={d.ok} err={d.errors} timeout={d.timeouts} "
            f"fb={d.fallbacks}) tokens={d.prompt_tokens}/{d.completion_tokens} "
            f"avg_ms={d.avg_latency_ms:.0f} cost=${d.cost_usd:.6f} | "
            f"geo: calls={g.calls} (ok={g.ok} err={g.errors} timeout={g.timeouts} "
            f"fb={g.fallbacks}) tokens={g.prompt_tokens}/{g.completion_tokens} "
            f"avg_ms={g.avg_latency_ms:.0f} cost=${g.cost_usd:.6f} | "
            f"total_cost=${self.total_cost_usd:.6f}"
        )

    def log_summary(self, *, reason: str = "periodic") -> None:
        log.info(
            "%s",
            self.summary_line(),
            extra={
                "event": "llm_stats_summary",
                "reason": reason,
                "decision": self.decision.to_dict(),
                "geo": self.geo.to_dict(),
                "total_cost_usd": float(self.total_cost_usd),
            },
        )


def record_stage(stage: str, seconds: float) -> None:
    STAGE_DURATION.record(max(seconds, 0.0), {"stage": stage})


def record_processed(result: str, e2e_lag_s: float | None) -> None:
    MESSAGES_PROCESSED.add(1, {"result": result})
    if e2e_lag_s is not None:
        E2E_LAG.record(max(e2e_lag_s, 0.0), {"result": result})


def record_model_calls(calls: list[ModelCallRecord]) -> None:
    if not calls:
        return
    primary_model = calls[0].model_id
    fallback_recorded = False
    for call in calls:
        attrs = {
            "stage": call.stage.value,
            "model": call.model_id,
            "status": call.status.value,
        }
        LLM_CALLS.add(1, attrs)
        LLM_LATENCY.record(max(call.latency_ms / 1000.0, 0.0), attrs)
        if call.cost_usd is not None and call.cost_usd > 0:
            LLM_COST_USD.add(
                float(call.cost_usd), {"stage": call.stage.value, "model": call.model_id}
            )
        if call.prompt_tokens is not None and call.prompt_tokens > 0:
            LLM_TOKENS.add(
                call.prompt_tokens,
                {"stage": call.stage.value, "model": call.model_id, "direction": "prompt"},
            )
        if call.completion_tokens is not None and call.completion_tokens > 0:
            LLM_TOKENS.add(
                call.completion_tokens,
                {"stage": call.stage.value, "model": call.model_id, "direction": "completion"},
            )
        if not fallback_recorded and call.model_id != primary_model:
            LLM_FALLBACKS.add(
                1,
                {
                    "stage": call.stage.value,
                    "from_model": primary_model,
                    "to_model": call.model_id,
                },
            )
            fallback_recorded = True


def record_expired(count: int) -> None:
    if count > 0:
        EVENTS_EXPIRED.add(count)


def record_merged(count: int) -> None:
    if count > 0:
        EVENTS_MERGED.add(count)


def record_reclaimed(requeued: int, failed: int) -> None:
    if requeued > 0:
        LEASES_RECLAIMED.add(requeued, {"outcome": "requeued"})
    if failed > 0:
        LEASES_RECLAIMED.add(failed, {"outcome": "failed"})


def bind_worker_gauges(
    *,
    inflight: Callable[[], int],
    queue_depth: Callable[[], int | None],
    notifier_connected: Callable[[], bool],
) -> None:
    """Register the worker's observable gauges (safe to call more than once; only binds once)."""
    global _bound
    if _bound:
        return
    _bound = True

    _meter.create_observable_gauge("worker.up", [lambda _: observations(1)], unit="{process}")
    _meter.create_observable_gauge(
        "worker.inflight", [lambda _: observations(inflight())], unit="{message}"
    )
    _meter.create_observable_gauge(
        "worker.notifier.connected",
        [lambda _: observations(int(notifier_connected()))],
        unit="{state}",
    )
    _meter.create_observable_gauge(
        "raw_messages.queue.depth", [lambda _: observations(queue_depth())], unit="{message}"
    )
