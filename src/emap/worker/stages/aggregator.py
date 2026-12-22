"""Saves each resolved feature as an event; ``EventMerger`` deduplicates matching ones afterward.

When a message gets edited: if its event is still unmerged, we update it in place; if it's merged
with other messages and still matches the same key, we keep the merged peers; otherwise we detach
it from the old event and insert a fresh one. ``expires_at = published_at + TTL``, so old backfilled
posts land already expired.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from emap.db.models import EventMessageRole, EventSeverity
from emap.worker.config import WorkerConfig
from emap.worker.protocols import (
    AggregationOutcome,
    ClaimedMessage,
    EvidenceItem,
    MessageContext,
    PreparedFeature,
)
from emap.worker.repository import WorkerRepository
from emap.worker.stages.credibility import CredibilityScorer


def infer_severity(feature: PreparedFeature) -> EventSeverity:
    if feature.geometry_kind == "country":
        return EventSeverity.STATE
    if (
        feature.region_katottg_code is not None
        and feature.oblast_code is not None
        and feature.region_katottg_code == feature.oblast_code
    ):
        return EventSeverity.REGIONAL
    if (
        feature.region_katottg_code is None
        and feature.oblast_code is not None
        and feature.geometry_wkt is None
    ):
        return EventSeverity.REGIONAL
    return EventSeverity.LOCAL


class EventAggregator:
    def __init__(
        self,
        repo: WorkerRepository,
        config: WorkerConfig,
        scorer: CredibilityScorer,
    ) -> None:
        self._repo = repo
        self._cfg = config
        self._scorer = scorer

    async def aggregate_feature(
        self,
        msg: ClaimedMessage,
        ctx: MessageContext,
        feature: PreparedFeature,
        *,
        uncertainty_detected: bool,
        now: datetime | None = None,
    ) -> AggregationOutcome:
        ts_now = now or datetime.now(UTC)
        severity = infer_severity(feature)
        ttl_minutes = self._cfg.ttl_minutes_for(
            feature.category,
            feature.threat_subtype,
            severity,
        )
        ttl = timedelta(minutes=ttl_minutes)
        expires_at = msg.published_at + ttl
        is_expired = expires_at <= ts_now
        ended_at = expires_at if is_expired else None

        ev = EvidenceItem(
            raw_message_id=msg.id,
            source_id=msg.source_id,
            is_official=ctx.source.is_official,
            source_trust=ctx.source.trust,
            published_at=msg.published_at,
            fwd_from_peer_id=msg.fwd_from_peer_id,
            fwd_from_msg_id=msg.fwd_from_msg_id,
            threat_subtype=feature.threat_subtype,
            oblast_code=feature.oblast_code,
            uncertainty_detected=uncertainty_detected,
        )
        cred = self._scorer.score([ev])
        details = self._build_details(feature=feature, factors=cred.factors)

        async with self._repo.engine.begin() as conn:
            existing = await self._repo.find_existing_event_for_message(
                conn,
                raw_message_id=msg.id,
                feature_index=feature.feature_index,
            )

            if existing is None:
                event_id = await self._repo.insert_event(
                    conn,
                    category=feature.category,
                    threat_subtype=feature.threat_subtype,
                    severity=severity,
                    trust=cred.trust,
                    is_expired=is_expired,
                    impact=feature.impact,
                    region_katottg_code=feature.region_katottg_code,
                    oblast_code=feature.oblast_code,
                    geometry_kind=feature.geometry_kind,
                    vector_mode=feature.vector_mode,
                    geometry_wkt=feature.geometry_wkt,
                    centroid_wkt=feature.centroid_wkt,
                    details=details,
                    started_at=msg.published_at,
                    last_seen_at=msg.published_at,
                    expires_at=expires_at,
                    ended_at=ended_at,
                )
                await self._repo.link_event_message(
                    conn,
                    event_id=event_id,
                    raw_message_id=msg.id,
                    feature_index=feature.feature_index,
                    text_version=msg.text_version,
                    role=EventMessageRole.PRIMARY,
                )
                return AggregationOutcome(
                    event_id=event_id,
                    created=True,
                    trust=cred.trust,
                    is_expired=is_expired,
                )

            event_id = int(existing["id"])
            other_links = await self._repo.count_other_event_messages(
                conn,
                event_id=event_id,
                exclude_raw_message_id=msg.id,
                exclude_feature_index=feature.feature_index,
            )
            if other_links > 0:
                new_key = await self._repo.compute_feature_merge_key(
                    conn,
                    category=feature.category,
                    threat_subtype=feature.threat_subtype,
                    impact=feature.impact,
                    geometry_kind=feature.geometry_kind,
                    region_katottg_code=feature.region_katottg_code,
                    oblast_code=feature.oblast_code,
                    vector_mode=feature.vector_mode,
                    geometry_wkt=feature.geometry_wkt,
                    centroid_wkt=feature.centroid_wkt,
                    details=details,
                )
                if new_key == str(existing.get("merge_key") or ""):
                    await self._repo.link_event_message(
                        conn,
                        event_id=event_id,
                        raw_message_id=msg.id,
                        feature_index=feature.feature_index,
                        text_version=msg.text_version,
                        role=EventMessageRole.EDIT_UPDATE,
                    )
                    merged_expires = max(existing["expires_at"], expires_at)
                    merged_expired = bool(existing["is_expired"]) and is_expired
                    merged_ended = (
                        max(existing["ended_at"] or existing["expires_at"], ended_at or expires_at)
                        if merged_expired
                        else None
                    )
                    existing_trust = Decimal(str(existing["trust"]))
                    await self._repo.update_event(
                        conn,
                        event_id,
                        trust=existing_trust,
                        is_expired=merged_expired,
                        impact=bool(existing["impact"]),
                        started_at=min(existing["started_at"], msg.published_at),
                        last_seen_at=max(existing["last_seen_at"], msg.published_at),
                        expires_at=merged_expires,
                        ended_at=merged_ended,
                    )
                    return AggregationOutcome(
                        event_id=event_id,
                        created=False,
                        trust=existing_trust,
                        is_expired=merged_expired,
                    )

                await self._repo.unlink_message_and_recompute_event(
                    conn,
                    event_row=existing,
                    raw_message_id=msg.id,
                    feature_index=feature.feature_index,
                    decay_lambda=self._cfg.merge.trust_decay_lambda,
                    source_trust_weight=self._cfg.credibility.w_source_trust,
                )
                new_event_id = await self._repo.insert_event(
                    conn,
                    category=feature.category,
                    threat_subtype=feature.threat_subtype,
                    severity=severity,
                    trust=cred.trust,
                    is_expired=is_expired,
                    impact=feature.impact,
                    region_katottg_code=feature.region_katottg_code,
                    oblast_code=feature.oblast_code,
                    geometry_kind=feature.geometry_kind,
                    vector_mode=feature.vector_mode,
                    geometry_wkt=feature.geometry_wkt,
                    centroid_wkt=feature.centroid_wkt,
                    details=details,
                    started_at=msg.published_at,
                    last_seen_at=msg.published_at,
                    expires_at=expires_at,
                    ended_at=ended_at,
                )
                await self._repo.link_event_message(
                    conn,
                    event_id=new_event_id,
                    raw_message_id=msg.id,
                    feature_index=feature.feature_index,
                    text_version=msg.text_version,
                    role=EventMessageRole.PRIMARY,
                )
                return AggregationOutcome(
                    event_id=new_event_id,
                    created=True,
                    trust=cred.trust,
                    is_expired=is_expired,
                )

            await self._repo.link_event_message(
                conn,
                event_id=event_id,
                raw_message_id=msg.id,
                feature_index=feature.feature_index,
                text_version=msg.text_version,
                role=EventMessageRole.EDIT_UPDATE,
            )
            await self._repo.update_event(
                conn,
                event_id,
                category=feature.category,
                threat_subtype=feature.threat_subtype,
                severity=severity,
                trust=cred.trust,
                is_expired=is_expired,
                impact=feature.impact,
                region_katottg_code=feature.region_katottg_code,
                oblast_code=feature.oblast_code,
                geometry_kind=feature.geometry_kind,
                vector_mode=feature.vector_mode,
                geometry_wkt=feature.geometry_wkt,
                centroid_wkt=feature.centroid_wkt,
                update_geometry=True,
                details=details,
                started_at=msg.published_at,
                last_seen_at=msg.published_at,
                expires_at=expires_at,
                ended_at=ended_at,
            )
            return AggregationOutcome(
                event_id=event_id,
                created=False,
                trust=cred.trust,
                is_expired=is_expired,
            )

    @staticmethod
    def _build_details(
        *,
        feature: PreparedFeature,
        factors: dict[str, float],
    ) -> dict[str, Any]:
        details: dict[str, Any] = {
            "place_names": list(feature.place_names),
            "credibility_factors": factors,
        }
        if feature.bearing_deg is not None:
            details["bearing_deg"] = feature.bearing_deg
        if feature.inherited_category:
            details["inherited_category"] = True
        if feature.inherited_region:
            details["inherited_region"] = True
        return details
