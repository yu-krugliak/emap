"""Runs a single claimed message through every worker pipeline stage."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal

from opentelemetry import trace
from opentelemetry.trace import Span, SpanKind, StatusCode

from emap.db.models import Status
from emap.gazetteer.schemas import ResolvedPost
from emap.worker.config import WorkerConfig
from emap.worker.gateway import ModelGatewayError
from emap.worker.protocols import (
    AggregationOutcome,
    ClaimedMessage,
    ModelCallRecord,
    PlaceResolver,
    PreparedFeature,
    ProcessOutcome,
    RelevanceClassifier,
    StructuredExtractor,
)
from emap.worker.repository import WorkerRepository
from emap.worker.stages.aggregator import EventAggregator
from emap.worker.stages.context import ContextLoader
from emap.worker.stages.inheritance import prepare_features

log = logging.getLogger(__name__)

StageMetric = Callable[[str, float], None]
ModelCallsMetric = Callable[[list[ModelCallRecord]], None]
ProcessedMetric = Callable[[str, float | None], None]


def _analysis_locations(
    resolved: ResolvedPost, prepared: list[PreparedFeature]
) -> tuple[list[str], list[tuple[float, float]]]:
    """
    Collect deduplicated oblast codes and coordinates from resolved places and prepared features.
    """
    oblast_codes: list[str] = []
    points: list[tuple[float, float]] = []
    for place in resolved.places.values():
        if place.oblast_code and place.oblast_code not in oblast_codes:
            oblast_codes.append(place.oblast_code)
        if place.lon is not None and place.lat is not None:
            points.append((place.lon, place.lat))
    for feat in prepared:
        if feat.oblast_code and feat.oblast_code not in oblast_codes:
            oblast_codes.append(feat.oblast_code)
        if feat.primary_lon is not None and feat.primary_lat is not None:
            pt = (feat.primary_lon, feat.primary_lat)
            if pt not in points:
                points.append(pt)
    return oblast_codes, points


class WorkerPipeline:
    def __init__(
        self,
        *,
        repo: WorkerRepository,
        config: WorkerConfig,
        context_loader: ContextLoader,
        relevance: RelevanceClassifier,
        extractor: StructuredExtractor,
        resolver: PlaceResolver,
        aggregator: EventAggregator,
        on_stage_duration: StageMetric | None = None,
        on_model_calls: ModelCallsMetric | None = None,
        on_processed: ProcessedMetric | None = None,
        tracer: trace.Tracer | None = None,
    ) -> None:
        self._repo = repo
        self._cfg = config
        self._context = context_loader
        self._relevance = relevance
        self._extractor = extractor
        self._resolver = resolver
        self._aggregator = aggregator
        self._on_stage_duration = on_stage_duration
        self._on_model_calls = on_model_calls
        self._on_processed = on_processed
        self._tracer_override = tracer

    def _tracer(self) -> trace.Tracer:
        return self._tracer_override or trace.get_tracer("emap.worker.pipeline")

    @contextmanager
    def _stage(self, name: str, *, timed: bool = True) -> Iterator[None]:
        """Wrap a stage in a ``worker.stage.<name>`` span and record its duration if it succeeds."""
        started = time.perf_counter()
        with self._tracer().start_as_current_span(f"worker.stage.{name}"):
            yield
        if timed:
            self._emit_stage(name, time.perf_counter() - started)

    async def process(self, msg: ClaimedMessage, *, now: datetime | None = None) -> ProcessOutcome:
        with self._tracer().start_as_current_span(
            "worker.process_message",
            kind=SpanKind.CONSUMER,
            attributes={
                "emap.raw_message.id": msg.id,
                "emap.raw_message.source_id": msg.source_id,
                "emap.raw_message.text_version": msg.text_version,
                "emap.raw_message.origin": msg.origin,
                "emap.raw_message.attempt": msg.attempts,
            },
        ) as span:
            try:
                res = await self._process_inner(msg, now=now)
                span.set_attribute("emap.result", res.result)
                span.set_attribute("emap.relevance_score", res.relevance_score)
                span.set_attribute("emap.events_count", len(res.events))
                return res
            except ModelGatewayError as exc:
                if exc.calls:
                    await self._repo.record_model_calls(msg.id, msg.text_version, exc.calls)
                    self._emit_calls(exc.calls)
                outcome = await self._handle_failure(msg, span, exc, str(exc), exc.retryable)
                log.warning(
                    "model gateway error on raw_message=%d (attempt=%d, outcome=%s): %s",
                    msg.id,
                    msg.attempts,
                    outcome,
                    exc,
                )
                return self._failed(msg, outcome, now)
            except Exception as exc:
                outcome = await self._handle_failure(
                    msg, span, exc, f"{type(exc).__name__}: {exc}", True
                )
                log.exception(
                    "unexpected error processing raw_message=%d (attempt=%d, outcome=%s)",
                    msg.id,
                    msg.attempts,
                    outcome,
                )
                return self._failed(msg, outcome, now)

    async def _handle_failure(
        self,
        msg: ClaimedMessage,
        span: Span,
        exc: Exception,
        error_text: str,
        retryable: bool,
    ) -> str:
        outcome = await self._repo.fail_message(
            msg.id,
            msg.text_version,
            error_text,
            max_attempts=self._cfg.queue.max_attempts,
            retryable=retryable,
        )
        span.set_attribute("emap.result", outcome)
        span.set_status(StatusCode.ERROR, error_text)
        span.record_exception(exc)
        return outcome

    def _failed(self, msg: ClaimedMessage, outcome: str, now: datetime | None) -> ProcessOutcome:
        self._emit_processed("failed" if outcome == "failed" else "retried", msg, now)
        return ProcessOutcome(raw_message_id=msg.id, result=outcome)

    async def _finish_skipped(
        self, msg: ClaimedMessage, score: float, now: datetime | None
    ) -> ProcessOutcome:
        completed = await self._repo.complete_message(msg.id, msg.text_version, Status.SKIPPED)
        if completed:
            removed = await self._repo.delete_stale_events_for_message(msg.id)
            if removed:
                log.info(
                    "removed %d stale event(s) for skipped raw_message=%d (v%d)",
                    removed,
                    msg.id,
                    msg.text_version,
                )
        result = "skipped" if completed else "requeued"
        self._emit_processed(result, msg, now)
        return ProcessOutcome(raw_message_id=msg.id, result=result, relevance_score=score)

    async def _process_inner(
        self, msg: ClaimedMessage, *, now: datetime | None = None
    ) -> ProcessOutcome:
        with self._stage("context", timed=False):
            ctx = await self._context.load(msg)

        with self._stage("relevance"):
            rel, rel_calls = await self._relevance.classify(msg, ctx)
        await self._repo.record_model_calls(msg.id, msg.text_version, rel_calls)
        self._emit_calls(rel_calls)

        if not rel.is_relevant:
            await self._repo.save_message_analysis(
                raw_message_id=msg.id,
                text_version=msg.text_version,
                is_relevant=False,
                relevance_score=rel.score,
            )
            return await self._finish_skipped(msg, rel.score, now)

        with self._stage("extraction"):
            ext, ext_calls = await self._extractor.extract(msg, ctx)
        await self._repo.record_model_calls(msg.id, msg.text_version, ext_calls)
        self._emit_calls(ext_calls)

        with self._stage("gazetteer"):
            resolved = await self._resolver.resolve_post(
                ext.extraction, ctx.to_resolution_context()
            )
            prepared = prepare_features(resolved, ctx)

        oblast_codes, points = _analysis_locations(resolved, prepared)
        primary_cat = prepared[0].category if prepared else None
        primary_threat = prepared[0].threat_subtype if prepared else None

        await self._repo.save_message_analysis(
            raw_message_id=msg.id,
            text_version=msg.text_version,
            is_relevant=bool(prepared),
            relevance_score=rel.score,
            extracted_json=ext.extraction.model_dump(by_alias=True),
            resolved_oblast_codes=oblast_codes,
            resolved_points=points,
            primary_category=primary_cat,
            primary_threat=primary_threat,
            uncertainty_detected=ext.uncertainty_detected,
        )

        if not prepared:
            return await self._finish_skipped(msg, rel.score, now)

        outcomes: list[AggregationOutcome] = []
        with self._stage("aggregate"):
            for feat in prepared:
                agg = await self._aggregator.aggregate_feature(
                    msg,
                    ctx,
                    feat,
                    uncertainty_detected=ext.uncertainty_detected,
                    now=now,
                )
                outcomes.append(agg)

        completed = await self._repo.complete_message(msg.id, msg.text_version, Status.DONE)
        if completed:
            removed = await self._repo.delete_stale_events_for_message(
                msg.id,
                keep_feature_indices=[feat.feature_index for feat in prepared],
            )
            if removed:
                log.info(
                    "removed %d stale event(s) for edited raw_message=%d (v%d)",
                    removed,
                    msg.id,
                    msg.text_version,
                )
        if not completed:
            result = "requeued"
        elif any(o.created for o in outcomes):
            result = "event_created"
        else:
            result = "event_updated"

        dec_cost = sum((c.cost_usd for c in rel_calls if c.cost_usd is not None), Decimal(0))
        geo_cost = sum((c.cost_usd for c in ext_calls if c.cost_usd is not None), Decimal(0))
        log.info(
            "processed raw_message=%d result=%s events=%d rel=%.2f "
            "decision_cost=$%.6f geo_cost=$%.6f",
            msg.id,
            result,
            len(outcomes),
            rel.score,
            float(dec_cost),
            float(geo_cost),
            extra={
                "event": "message_processed",
                "raw_message_id": msg.id,
                "source_id": msg.source_id,
                "result": result,
                "events_count": len(outcomes),
                "relevance_score": round(rel.score, 4),
                "decision_cost_usd": float(dec_cost),
                "geo_cost_usd": float(geo_cost),
                "total_cost_usd": float(dec_cost + geo_cost),
            },
        )
        self._emit_processed(result, msg, now)
        return ProcessOutcome(
            raw_message_id=msg.id,
            result=result,
            events=tuple(outcomes),
            relevance_score=rel.score,
        )

    def _emit_stage(self, stage: str, seconds: float) -> None:
        if self._on_stage_duration is not None:
            self._on_stage_duration(stage, seconds)

    def _emit_calls(self, calls: list[ModelCallRecord]) -> None:
        if self._on_model_calls is not None:
            self._on_model_calls(calls)

    def _emit_processed(self, result: str, msg: ClaimedMessage, now: datetime | None) -> None:
        if self._on_processed is not None:
            ts = now or datetime.now(UTC)
            lag = (
                max((ts - msg.published_at).total_seconds(), 0.0) if msg.origin == "live" else None
            )
            self._on_processed(result, lag)
