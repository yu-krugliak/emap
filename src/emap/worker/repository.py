"""Database queries for the worker (SQLAlchemy Core + PostGIS).

Both completion and failure re-check ``text_version`` under a row lock so that if the listener
saved an edit while we were processing the old text, the row gets requeued instead of finalized.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import Table, delete, func, insert, literal, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from emap.db.models import (
    Event,
    EventCategory,
    EventMessage,
    EventMessageRole,
    EventSeverity,
    Gazetteer,
    MessageAnalysis,
    ModelCall,
    RawMessage,
    Source,
    Status,
)
from emap.worker.merger import compute_merged_state
from emap.worker.protocols import (
    ClaimedMessage,
    LinkedMessageInfo,
    MergePassResult,
    ModelCallRecord,
    RecentContextItem,
    ReplyContextItem,
    SourceInfo,
)
from emap.worker.stages.credibility import (
    escalate_trust,
    exponential_saturation,
    independent_source_count,
)

_RAW = cast(Table, RawMessage.__table__)
_SRC = cast(Table, Source.__table__)
_GAZ = cast(Table, Gazetteer.__table__)
_EVT = cast(Table, Event.__table__)
_EMSG = cast(Table, EventMessage.__table__)
_ANA = cast(Table, MessageAnalysis.__table__)
_MC = cast(Table, ModelCall.__table__)

_MAX_ERROR_LEN = 2000

# Reset columns to requeue a message cleanly after an edit.
_REQUEUE: dict[str, Any] = {
    "status": Status.NEW.value,
    "attempts": 0,
    "locked_at": None,
    "last_error": None,
}


def _opt_int(v: Any) -> int | None:
    return int(v) if v is not None else None


def _context_fields(
    row: Any,
) -> tuple[EventCategory | None, tuple[str, ...], tuple[tuple[float, float], ...]]:
    """Pull category, oblast codes, and resolved points out of a message analysis row."""
    cat_raw = row["primary_category"]
    pts_raw = row["resolved_points"] or []
    pts = tuple(
        (float(p[0]), float(p[1])) for p in pts_raw if isinstance(p, (list, tuple)) and len(p) == 2
    )
    oblasts = tuple(str(c) for c in (row["resolved_oblast_codes"] or []))
    return (EventCategory(cat_raw) if cat_raw else None), oblasts, pts


async def _set_row(conn: AsyncConnection, raw_message_id: int, **values: Any) -> None:
    await conn.execute(update(_RAW).where(_RAW.c.id == raw_message_id).values(**values))


class WorkerRepository:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    @property
    def engine(self) -> AsyncEngine:
        return self._engine

    # ---------------------------------------------------------------- queue ops

    async def claim_batch(self, batch_size: int) -> list[ClaimedMessage]:
        stmt = text(
            """
            WITH picked AS (
                SELECT id
                FROM raw_messages
                WHERE status = 'new'
                ORDER BY id
                FOR UPDATE SKIP LOCKED
                LIMIT :batch_size
            )
            UPDATE raw_messages r
            SET status = 'processing',
                locked_at = now(),
                attempts = r.attempts + 1
            FROM picked
            WHERE r.id = picked.id
            RETURNING
                r.id,
                r.source_id,
                r.external_id,
                r.text,
                r.text_version,
                r.published_at,
                r.edited_at,
                r.received_at,
                r.reply_to_external_id,
                r.fwd_from_peer_id,
                r.fwd_from_msg_id,
                r.grouped_id,
                r.origin,
                r.attempts
            """
        )
        async with self._engine.begin() as conn:
            rows = (await conn.execute(stmt, {"batch_size": batch_size})).mappings().all()
        return [
            ClaimedMessage(
                id=int(r["id"]),
                source_id=int(r["source_id"]),
                external_id=int(r["external_id"]),
                text=str(r["text"]),
                text_version=int(r["text_version"]),
                published_at=r["published_at"],
                edited_at=r["edited_at"],
                received_at=r["received_at"],
                reply_to_external_id=_opt_int(r["reply_to_external_id"]),
                fwd_from_peer_id=_opt_int(r["fwd_from_peer_id"]),
                fwd_from_msg_id=_opt_int(r["fwd_from_msg_id"]),
                grouped_id=_opt_int(r["grouped_id"]),
                origin=str(r["origin"]),
                attempts=int(r["attempts"]),
            )
            for r in rows
        ]

    async def complete_message(
        self,
        raw_message_id: int,
        claimed_text_version: int,
        final_status: Status,
    ) -> bool:
        """Mark a claimed row as ``done`` or ``skipped``.

        If ``text_version`` changed while we were working on it, requeue the row and return
        ``False``.
        """
        if final_status not in (Status.DONE, Status.SKIPPED):
            raise ValueError(f"final_status must be DONE or SKIPPED, got {final_status}")
        async with self._engine.begin() as conn:
            row = (
                await conn.execute(
                    select(_RAW.c.id, _RAW.c.text_version)
                    .where(_RAW.c.id == raw_message_id)
                    .with_for_update()
                )
            ).one_or_none()
            if row is None:
                return False
            if int(row.text_version) != claimed_text_version:
                await _set_row(conn, raw_message_id, **_REQUEUE)
                return False
            await _set_row(
                conn, raw_message_id, status=final_status.value, locked_at=None, last_error=None
            )
        return True

    async def fail_message(
        self,
        raw_message_id: int,
        claimed_text_version: int,
        error: str,
        *,
        max_attempts: int,
        retryable: bool = True,
    ) -> str:
        """Handle a processing failure: requeue if edited, retry if attempts remain, or mark failed.

        Returns one of ``"missing"``, ``"requeued"``, ``"retried"``, or ``"failed"``.
        """
        trimmed = error[:_MAX_ERROR_LEN]
        async with self._engine.begin() as conn:
            row = (
                await conn.execute(
                    select(_RAW.c.id, _RAW.c.text_version, _RAW.c.attempts)
                    .where(_RAW.c.id == raw_message_id)
                    .with_for_update()
                )
            ).one_or_none()
            if row is None:
                return "missing"
            if int(row.text_version) != claimed_text_version:
                await _set_row(conn, raw_message_id, **_REQUEUE)
                return "requeued"
            if retryable and int(row.attempts) < max_attempts:
                await _set_row(
                    conn,
                    raw_message_id,
                    status=Status.NEW.value,
                    locked_at=None,
                    last_error=trimmed,
                )
                return "retried"
            await _set_row(
                conn, raw_message_id, status=Status.FAILED.value, locked_at=None, last_error=trimmed
            )
            return "failed"

    async def reclaim_stale_locks(
        self, lease_timeout_seconds: float, *, max_attempts: int
    ) -> tuple[int, int]:
        """
        Requeue or fail rows whose ``processing`` lease timed out; returns ``(requeued, failed)``.
        """
        cutoff = datetime.now(UTC) - timedelta(seconds=lease_timeout_seconds)
        async with self._engine.begin() as conn:
            requeued = (
                await conn.execute(
                    update(_RAW)
                    .where(
                        (_RAW.c.status == Status.PROCESSING.value)
                        & (_RAW.c.locked_at < cutoff)
                        & (_RAW.c.attempts < max_attempts)
                    )
                    .values(
                        status=Status.NEW.value,
                        locked_at=None,
                        last_error="lease expired; requeued",
                    )
                    .returning(_RAW.c.id)
                )
            ).all()
            failed = (
                await conn.execute(
                    update(_RAW)
                    .where(
                        (_RAW.c.status == Status.PROCESSING.value)
                        & (_RAW.c.locked_at < cutoff)
                        & (_RAW.c.attempts >= max_attempts)
                    )
                    .values(
                        status=Status.FAILED.value,
                        locked_at=None,
                        last_error="lease expired after max attempts",
                    )
                    .returning(_RAW.c.id)
                )
            ).all()
        return len(requeued), len(failed)

    async def queue_depth(self) -> int:
        async with self._engine.connect() as conn:
            value = await conn.scalar(
                select(func.count()).select_from(_RAW).where(_RAW.c.status == Status.NEW.value)
            )
        return int(value or 0)

    # ---------------------------------------------------------------- context & audit

    async def load_source_info(self, source_id: int) -> SourceInfo | None:
        stmt = (
            select(
                _SRC.c.id,
                _SRC.c.name,
                _SRC.c.tg_username,
                _SRC.c.is_official,
                _SRC.c.trust,
                _SRC.c.default_region_code,
                _SRC.c.description,
                _GAZ.c.name.label("default_city_name"),
            )
            .outerjoin(_GAZ, _GAZ.c.katottg_code == _SRC.c.default_region_code)
            .where(_SRC.c.id == source_id)
        )
        async with self._engine.connect() as conn:
            row = (await conn.execute(stmt)).mappings().one_or_none()
        if row is None:
            return None
        return SourceInfo(
            id=int(row["id"]),
            name=str(row["name"]),
            tg_username=row["tg_username"],
            is_official=bool(row["is_official"]),
            trust=Decimal(row["trust"]),
            default_region_code=row["default_region_code"],
            default_city_name=row["default_city_name"],
            description=row["description"],
        )

    async def load_reply_chain(
        self,
        source_id: int,
        reply_to_external_id: int | None,
        *,
        max_depth: int,
    ) -> list[ReplyContextItem]:
        """Walk the same-source reply chain up to ``max_depth`` hops."""
        if reply_to_external_id is None or max_depth <= 0:
            return []

        items: list[ReplyContextItem] = []
        seen_ext: set[int] = set()
        current_ext: int | None = reply_to_external_id

        stmt = text(
            """
            SELECT
                r.id AS raw_message_id,
                r.external_id,
                r.text,
                r.published_at,
                r.reply_to_external_id,
                a.primary_category,
                a.primary_threat,
                a.resolved_oblast_codes,
                a.resolved_points
            FROM raw_messages r
            LEFT JOIN LATERAL (
                SELECT primary_category, primary_threat, resolved_oblast_codes, resolved_points
                FROM message_analyses ma
                WHERE ma.raw_message_id = r.id
                ORDER BY ma.text_version DESC
                LIMIT 1
            ) a ON TRUE
            WHERE r.source_id = :source_id AND r.external_id = :external_id
            LIMIT 1
            """
        )

        async with self._engine.connect() as conn:
            for _ in range(max_depth):
                if current_ext is None or current_ext in seen_ext:
                    break
                seen_ext.add(current_ext)
                row = (
                    (await conn.execute(stmt, {"source_id": source_id, "external_id": current_ext}))
                    .mappings()
                    .one_or_none()
                )
                if row is None:
                    break
                category, oblasts, pts = _context_fields(row)
                items.append(
                    ReplyContextItem(
                        raw_message_id=int(row["raw_message_id"]),
                        external_id=int(row["external_id"]),
                        text=str(row["text"]),
                        published_at=row["published_at"],
                        primary_category=category,
                        primary_threat=row["primary_threat"],
                        oblast_codes=oblasts,
                        points=pts,
                    )
                )
                nxt = row["reply_to_external_id"]
                current_ext = int(nxt) if nxt is not None else None
        return items

    async def load_recent_analyses(
        self,
        source_id: int,
        exclude_raw_message_id: int,
        before: datetime,
        *,
        window_minutes: int,
        limit: int,
    ) -> list[RecentContextItem]:
        """Fetch recent relevant analyses from the same channel within ``window_minutes``."""
        since = before - timedelta(minutes=window_minutes)
        wrapped = text(
            """
            SELECT * FROM (
                SELECT DISTINCT ON (r.id)
                    r.id AS raw_message_id,
                    r.published_at,
                    a.primary_category,
                    a.primary_threat,
                    a.resolved_oblast_codes,
                    a.resolved_points
                FROM raw_messages r
                JOIN message_analyses a ON a.raw_message_id = r.id
                WHERE r.source_id = :source_id
                  AND r.id <> :exclude_id
                  AND r.published_at >= :since
                  AND r.published_at <= :before
                  AND a.is_relevant = TRUE
                ORDER BY r.id, a.text_version DESC
            ) sub
            ORDER BY published_at DESC
            LIMIT :limit
            """
        )
        async with self._engine.connect() as conn:
            rows = (
                (
                    await conn.execute(
                        wrapped,
                        {
                            "source_id": source_id,
                            "exclude_id": exclude_raw_message_id,
                            "since": since,
                            "before": before,
                            "limit": limit,
                        },
                    )
                )
                .mappings()
                .all()
            )
        out: list[RecentContextItem] = []
        for r in rows:
            category, oblasts, pts = _context_fields(r)
            out.append(
                RecentContextItem(
                    raw_message_id=int(r["raw_message_id"]),
                    published_at=r["published_at"],
                    primary_category=category,
                    primary_threat=r["primary_threat"],
                    oblast_codes=oblasts,
                    points=pts,
                )
            )
        return out

    async def record_model_calls(
        self,
        raw_message_id: int,
        text_version: int,
        calls: Sequence[ModelCallRecord],
    ) -> None:
        if not calls:
            return
        rows = [
            {
                "raw_message_id": raw_message_id,
                "text_version": text_version,
                "stage": c.stage.value,
                "model_id": c.model_id,
                "prompt_hash": c.prompt_hash,
                "latency_ms": c.latency_ms,
                "prompt_tokens": c.prompt_tokens,
                "completion_tokens": c.completion_tokens,
                "cost_usd": c.cost_usd,
                "probabilities": c.probabilities,
                "status": c.status.value,
                "error": c.error[:_MAX_ERROR_LEN] if c.error else None,
            }
            for c in calls
        ]
        async with self._engine.begin() as conn:
            await conn.execute(insert(_MC), rows)

    async def save_message_analysis(
        self,
        *,
        raw_message_id: int,
        text_version: int,
        is_relevant: bool,
        relevance_score: float,
        extracted_json: dict[str, Any] | None = None,
        resolved_oblast_codes: Sequence[str] = (),
        resolved_points: Sequence[tuple[float, float]] = (),
        primary_category: EventCategory | None = None,
        primary_threat: str | None = None,
        uncertainty_detected: bool = False,
    ) -> None:
        score_dec = Decimal(f"{min(max(relevance_score, 0.0), 1.0):.4f}")
        values = {
            "raw_message_id": raw_message_id,
            "text_version": text_version,
            "is_relevant": is_relevant,
            "relevance_score": score_dec,
            "extracted_json": extracted_json,
            "resolved_oblast_codes": list(resolved_oblast_codes),
            "resolved_points": [[float(lon), float(lat)] for lon, lat in resolved_points],
            "primary_category": primary_category.value if primary_category else None,
            "primary_threat": primary_threat,
            "uncertainty_detected": uncertainty_detected,
        }
        update_cols = {
            k: v for k, v in values.items() if k not in ("raw_message_id", "text_version")
        }
        stmt = (
            pg_insert(_ANA)
            .values(values)
            .on_conflict_do_update(
                index_elements=[_ANA.c.raw_message_id, _ANA.c.text_version],
                set_=update_cols,
            )
        )
        async with self._engine.begin() as conn:
            await conn.execute(stmt)

    # ---------------------------------------------------------------- events

    async def find_existing_event_for_message(
        self, conn: AsyncConnection, *, raw_message_id: int, feature_index: int
    ) -> dict[str, Any] | None:
        """Look up (and lock) the event already linked to this message feature, if it was edited."""
        stmt = text(
            """
            SELECT e.*
            FROM event_messages em
            JOIN events e ON e.id = em.event_id
            WHERE em.raw_message_id = :raw_message_id
              AND em.feature_index = :feature_index
            LIMIT 1
            FOR UPDATE OF e
            """
        )
        row = (
            (
                await conn.execute(
                    stmt,
                    {"raw_message_id": raw_message_id, "feature_index": feature_index},
                )
            )
            .mappings()
            .one_or_none()
        )
        return dict(row) if row is not None else None

    async def insert_event(
        self,
        conn: AsyncConnection,
        *,
        category: EventCategory,
        threat_subtype: str,
        severity: EventSeverity,
        trust: Decimal,
        is_expired: bool,
        impact: bool,
        region_katottg_code: str | None,
        oblast_code: str | None,
        geometry_kind: str,
        vector_mode: str | None,
        geometry_wkt: str | None,
        centroid_wkt: str | None,
        details: dict[str, Any],
        started_at: datetime,
        last_seen_at: datetime,
        expires_at: datetime,
        ended_at: datetime | None,
    ) -> int:
        geom_expr = func.ST_GeomFromText(geometry_wkt, 4326) if geometry_wkt is not None else None
        centroid_expr = (
            func.ST_GeomFromText(centroid_wkt, 4326) if centroid_wkt is not None else None
        )
        stmt = (
            insert(_EVT)
            .values(
                category=category.value,
                threat_subtype=threat_subtype,
                severity=severity.value,
                trust=trust,
                is_expired=is_expired,
                impact=impact,
                region_katottg_code=region_katottg_code,
                oblast_code=oblast_code,
                geometry_kind=geometry_kind,
                vector_mode=vector_mode,
                geometry=geom_expr,
                centroid=centroid_expr,
                details=details,
                started_at=started_at,
                last_seen_at=last_seen_at,
                expires_at=expires_at,
                ended_at=ended_at,
            )
            .returning(_EVT.c.id)
        )
        event_id = await conn.scalar(stmt)
        if event_id is None:
            raise RuntimeError("INSERT INTO events returned no id")
        return int(event_id)

    async def update_event(
        self,
        conn: AsyncConnection,
        event_id: int,
        *,
        category: EventCategory | None = None,
        threat_subtype: str | None = None,
        severity: EventSeverity | None = None,
        trust: Decimal,
        is_expired: bool,
        impact: bool,
        region_katottg_code: str | None = None,
        oblast_code: str | None = None,
        geometry_kind: str | None = None,
        vector_mode: str | None = None,
        geometry_wkt: str | None = None,
        centroid_wkt: str | None = None,
        update_geometry: bool = False,
        details: dict[str, Any] | None = None,
        started_at: datetime,
        last_seen_at: datetime,
        expires_at: datetime,
        ended_at: datetime | None,
    ) -> None:
        values: dict[str, Any] = {
            "trust": trust,
            "is_expired": is_expired,
            "impact": impact,
            "started_at": started_at,
            "last_seen_at": last_seen_at,
            "expires_at": expires_at,
            "ended_at": ended_at,
            "updated_at": func.now(),
        }
        if category is not None:
            values["category"] = category.value
        if threat_subtype is not None:
            values["threat_subtype"] = threat_subtype
        if severity is not None:
            values["severity"] = severity.value
        if details is not None:
            values["details"] = details
        if update_geometry:
            if region_katottg_code is not None:
                values["region_katottg_code"] = region_katottg_code
            if oblast_code is not None:
                values["oblast_code"] = oblast_code
            if geometry_kind is not None:
                values["geometry_kind"] = geometry_kind
            values["vector_mode"] = vector_mode
            if geometry_wkt is not None:
                values["geometry"] = func.ST_GeomFromText(geometry_wkt, 4326)
            if centroid_wkt is not None:
                values["centroid"] = func.ST_GeomFromText(centroid_wkt, 4326)

        await conn.execute(update(_EVT).where(_EVT.c.id == event_id).values(**values))

    async def link_event_message(
        self,
        conn: AsyncConnection,
        *,
        event_id: int,
        raw_message_id: int,
        feature_index: int,
        text_version: int,
        role: EventMessageRole,
    ) -> None:
        stmt = (
            pg_insert(_EMSG)
            .values(
                event_id=event_id,
                raw_message_id=raw_message_id,
                feature_index=feature_index,
                text_version=text_version,
                role=role.value,
            )
            .on_conflict_do_update(
                index_elements=[
                    _EMSG.c.event_id,
                    _EMSG.c.raw_message_id,
                    _EMSG.c.feature_index,
                ],
                set_={"text_version": text_version, "role": role.value},
            )
        )
        await conn.execute(stmt)

    async def delete_stale_events_for_message(
        self,
        raw_message_id: int,
        *,
        keep_feature_indices: Sequence[int] = (),
    ) -> int:
        """Drop links for features this message no longer produces, deleting any orphaned events.

        Returns how many events were deleted.
        """
        async with self._engine.begin() as conn:
            del_links = delete(_EMSG).where(_EMSG.c.raw_message_id == raw_message_id)
            if keep_feature_indices:
                del_links = del_links.where(
                    _EMSG.c.feature_index.notin_(list(keep_feature_indices))
                )
            affected_ids = list(
                dict.fromkeys(
                    (await conn.execute(del_links.returning(_EMSG.c.event_id))).scalars().all()
                )
            )
            if not affected_ids:
                return 0
            has_other_links = select(literal(1)).where(_EMSG.c.event_id == _EVT.c.id).exists()
            removed = (
                await conn.execute(
                    delete(_EVT)
                    .where(_EVT.c.id.in_(affected_ids) & ~has_other_links)
                    .returning(_EVT.c.id)
                )
            ).all()
            return len(removed)

    async def expire_events(self, now: datetime | None = None) -> int:
        """Flag events past ``expires_at`` as expired without touching their ``trust``."""
        ts = now or datetime.now(UTC)
        stmt = (
            update(_EVT)
            .where(_EVT.c.is_expired.is_(False) & (_EVT.c.expires_at <= ts))
            .values(
                is_expired=True,
                ended_at=func.coalesce(_EVT.c.ended_at, _EVT.c.expires_at),
                updated_at=func.now(),
            )
            .returning(_EVT.c.id)
        )
        async with self._engine.begin() as conn:
            expired = (await conn.execute(stmt)).all()
        return len(expired)

    # ---------------------------------------------------------------- event merging

    async def list_pending_merge_keys(self, limit: int) -> list[str]:
        """Return distinct ``merge_key`` values that still have unchecked events, oldest first."""
        stmt = text(
            """
            SELECT merge_key
            FROM events
            WHERE merge_checked_at IS NULL
            GROUP BY merge_key
            ORDER BY min(id)
            LIMIT :limit
            """
        )
        async with self._engine.connect() as conn:
            rows = (await conn.execute(stmt, {"limit": limit})).scalars().all()
        return [str(k) for k in rows]

    async def _load_linked_messages(
        self, conn: AsyncConnection, event_id: int
    ) -> list[LinkedMessageInfo]:
        stmt = text(
            """
            SELECT
                em.raw_message_id,
                rm.source_id,
                s.is_official,
                s.trust AS source_trust,
                rm.published_at,
                rm.fwd_from_peer_id,
                rm.fwd_from_msg_id
            FROM event_messages em
            JOIN raw_messages rm ON rm.id = em.raw_message_id
            JOIN sources s ON s.id = rm.source_id
            WHERE em.event_id = :event_id
            ORDER BY rm.published_at ASC, em.raw_message_id ASC
            """
        )
        rows = (await conn.execute(stmt, {"event_id": event_id})).mappings().all()
        return [
            LinkedMessageInfo(
                raw_message_id=int(r["raw_message_id"]),
                source_id=int(r["source_id"]),
                is_official=bool(r["is_official"]),
                source_trust=Decimal(r["source_trust"]),
                published_at=r["published_at"],
                fwd_from_peer_id=_opt_int(r["fwd_from_peer_id"]),
                fwd_from_msg_id=_opt_int(r["fwd_from_msg_id"]),
            )
            for r in rows
        ]

    @staticmethod
    def _bearing_from_details(details: Any) -> float | None:
        if isinstance(details, dict):
            val = details.get("bearing_deg")
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return float(val)
        return None

    async def merge_pending_for_key(
        self,
        merge_key: str,
        *,
        window_minutes: int,
        decay_lambda: float,
    ) -> MergePassResult:
        """Merge all pending events for ``merge_key`` while holding a per-key transaction advisory
        lock.

        Taking ``pg_advisory_xact_lock`` first ensures concurrent workers don't race on the same
        ``merge_key`` or deadlock over row lock order.
        """
        window = timedelta(minutes=window_minutes)
        pending_stmt = text(
            """
            SELECT
                id,
                category,
                threat_subtype,
                severity,
                trust,
                is_expired,
                impact,
                region_katottg_code,
                oblast_code,
                geometry_kind,
                vector_mode,
                ST_AsEWKB(geometry, 'ndr') AS geometry_ewkb,
                ST_AsEWKB(centroid, 'ndr') AS centroid_ewkb,
                details,
                started_at,
                last_seen_at,
                expires_at,
                ended_at
            FROM events
            WHERE merge_key = :merge_key
              AND merge_checked_at IS NULL
            ORDER BY id ASC
            FOR UPDATE
            """
        )
        canonical_stmt = text(
            """
            SELECT
                id,
                category,
                threat_subtype,
                severity,
                trust,
                is_expired,
                impact,
                region_katottg_code,
                oblast_code,
                geometry_kind,
                vector_mode,
                details,
                started_at,
                last_seen_at,
                expires_at,
                ended_at
            FROM events
            WHERE merge_key = :merge_key
              AND merge_checked_at IS NOT NULL
              AND id <> :pending_id
              AND category = :category
              AND threat_subtype = :threat_subtype
              AND impact = :impact
              AND geometry_kind = :geometry_kind
              AND region_katottg_code IS NOT DISTINCT FROM CAST(:region_katottg_code AS text)
              AND oblast_code IS NOT DISTINCT FROM CAST(:oblast_code AS text)
              AND vector_mode IS NOT DISTINCT FROM CAST(:vector_mode AS text)
              AND (
                  CASE
                      WHEN details IS NOT NULL
                           AND jsonb_typeof(details -> 'bearing_deg') = 'number'
                      THEN (details ->> 'bearing_deg')::double precision
                      ELSE NULL
                  END
              ) IS NOT DISTINCT FROM CAST(:bearing_deg AS double precision)
              AND ST_AsEWKB(geometry, 'ndr') IS NOT DISTINCT FROM CAST(:geometry_ewkb AS bytea)
              AND ST_AsEWKB(centroid, 'ndr') IS NOT DISTINCT FROM CAST(:centroid_ewkb AS bytea)
              AND last_seen_at >= :window_start
              AND started_at <= :window_end
            ORDER BY started_at ASC, id ASC
            LIMIT 1
            FOR UPDATE
            """
        )
        relink_stmt = text(
            """
            INSERT INTO event_messages (event_id, raw_message_id, feature_index, text_version, role)
            SELECT
                :target_id,
                em.raw_message_id,
                em.feature_index,
                em.text_version,
                CASE
                    WHEN s.is_official THEN 'official_confirmation'
                    ELSE 'corroboration'
                END
            FROM event_messages em
            JOIN raw_messages rm ON rm.id = em.raw_message_id
            JOIN sources s ON s.id = rm.source_id
            WHERE em.event_id = :pending_id
            ON CONFLICT (event_id, raw_message_id, feature_index)
            DO UPDATE SET text_version = GREATEST(
                event_messages.text_version, EXCLUDED.text_version
            )
            """
        )
        checked = 0
        merged = 0
        async with self._engine.begin() as conn:
            await conn.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:merge_key, 0))"),
                {"merge_key": merge_key},
            )
            pending_rows = (
                (await conn.execute(pending_stmt, {"merge_key": merge_key})).mappings().all()
            )
            for pending in pending_rows:
                pending_id = int(pending["id"])
                geom_ewkb = (
                    bytes(pending["geometry_ewkb"])
                    if pending["geometry_ewkb"] is not None
                    else None
                )
                centroid_ewkb = (
                    bytes(pending["centroid_ewkb"])
                    if pending["centroid_ewkb"] is not None
                    else None
                )
                target = (
                    (
                        await conn.execute(
                            canonical_stmt,
                            {
                                "merge_key": merge_key,
                                "pending_id": pending_id,
                                "category": pending["category"],
                                "threat_subtype": pending["threat_subtype"],
                                "impact": bool(pending["impact"]),
                                "geometry_kind": pending["geometry_kind"],
                                "region_katottg_code": pending["region_katottg_code"],
                                "oblast_code": pending["oblast_code"],
                                "vector_mode": pending["vector_mode"],
                                "bearing_deg": self._bearing_from_details(pending["details"]),
                                "geometry_ewkb": geom_ewkb,
                                "centroid_ewkb": centroid_ewkb,
                                "window_start": pending["started_at"] - window,
                                "window_end": pending["last_seen_at"] + window,
                            },
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if target is None:
                    await conn.execute(
                        update(_EVT)
                        .where(_EVT.c.id == pending_id)
                        .values(merge_checked_at=func.now())
                    )
                    checked += 1
                    continue

                target_id = int(target["id"])
                target_links = int(
                    await conn.scalar(
                        select(func.count()).select_from(_EMSG).where(_EMSG.c.event_id == target_id)
                    )
                    or 0
                )
                pending_links = int(
                    await conn.scalar(
                        select(func.count())
                        .select_from(_EMSG)
                        .where(_EMSG.c.event_id == pending_id)
                    )
                    or 0
                )

                await conn.execute(relink_stmt, {"target_id": target_id, "pending_id": pending_id})
                await conn.execute(
                    text("UPDATE feedback SET event_id = :target_id WHERE event_id = :pending_id"),
                    {"target_id": target_id, "pending_id": pending_id},
                )

                linked = await self._load_linked_messages(conn, target_id)
                updated = compute_merged_state(
                    dict(target),
                    dict(pending),
                    linked_messages=linked,
                    canonical_had_links=target_links > 0,
                    incoming_had_links=pending_links > 0,
                    decay_lambda=decay_lambda,
                )

                await conn.execute(
                    update(_EVT)
                    .where(_EVT.c.id == target_id)
                    .values(
                        trust=updated.trust,
                        started_at=updated.started_at,
                        last_seen_at=updated.last_seen_at,
                        expires_at=updated.expires_at,
                        is_expired=updated.is_expired,
                        ended_at=updated.ended_at,
                        details=updated.details,
                        updated_at=func.now(),
                    )
                )
                await conn.execute(delete(_EVT).where(_EVT.c.id == pending_id))
                checked += 1
                merged += 1

        return MergePassResult(checked=checked, merged=merged)

    async def count_other_event_messages(
        self,
        conn: AsyncConnection,
        *,
        event_id: int,
        exclude_raw_message_id: int,
        exclude_feature_index: int,
    ) -> int:
        """
        Count how many other ``event_messages`` links exist on ``event_id`` besides this feature.
        """
        stmt = (
            select(func.count())
            .select_from(_EMSG)
            .where(
                (_EMSG.c.event_id == event_id)
                & ~(
                    (_EMSG.c.raw_message_id == exclude_raw_message_id)
                    & (_EMSG.c.feature_index == exclude_feature_index)
                )
            )
        )
        return int(await conn.scalar(stmt) or 0)

    async def compute_feature_merge_key(
        self,
        conn: AsyncConnection,
        *,
        category: EventCategory,
        threat_subtype: str,
        impact: bool,
        geometry_kind: str,
        region_katottg_code: str | None,
        oblast_code: str | None,
        vector_mode: str | None,
        geometry_wkt: str | None,
        centroid_wkt: str | None,
        details: dict[str, Any],
    ) -> str:
        """Ask Postgres's ``events_compute_merge_key`` for the canonical ``merge_key``."""
        stmt = text(
            """
            SELECT events_compute_merge_key(
                CAST(:category AS text),
                CAST(:threat_subtype AS text),
                CAST(:impact AS boolean),
                CAST(:geometry_kind AS text),
                CAST(:region_katottg_code AS text),
                CAST(:oblast_code AS text),
                CAST(:vector_mode AS text),
                ST_GeomFromText(CAST(:geometry_wkt AS text), 4326),
                ST_GeomFromText(CAST(:centroid_wkt AS text), 4326),
                CAST(:details AS jsonb)
            )
            """
        )
        key = await conn.scalar(
            stmt,
            {
                "category": category.value,
                "threat_subtype": threat_subtype,
                "impact": impact,
                "geometry_kind": geometry_kind,
                "region_katottg_code": region_katottg_code,
                "oblast_code": oblast_code,
                "vector_mode": vector_mode,
                "geometry_wkt": geometry_wkt,
                "centroid_wkt": centroid_wkt,
                "details": json.dumps(details),
            },
        )
        return str(key or "")

    async def unlink_message_and_recompute_event(
        self,
        conn: AsyncConnection,
        *,
        event_row: dict[str, Any],
        raw_message_id: int,
        feature_index: int,
        decay_lambda: float,
        source_trust_weight: float,
    ) -> None:
        """Remove an edited feature from a merged event and recalculate trust from whatever links
        remain.
        """
        event_id = int(event_row["id"])
        await conn.execute(
            delete(_EMSG).where(
                (_EMSG.c.event_id == event_id)
                & (_EMSG.c.raw_message_id == raw_message_id)
                & (_EMSG.c.feature_index == feature_index)
            )
        )
        linked = await self._load_linked_messages(conn, event_id)
        raw_details = event_row.get("details")
        details = dict(raw_details) if isinstance(raw_details, dict) else {}
        raw_merge = details.get("merge")
        merge_meta = dict(raw_merge) if isinstance(raw_merge, dict) else {}
        unlinked = int(merge_meta.get("unlinked_events", 0))
        any_official = any(m.is_official for m in linked)
        independent_count = max(1, independent_source_count(linked) + unlinked)

        if any_official:
            base_trust = 1.0
        elif linked:
            base_trust = min(
                0.999,
                max(float(m.source_trust) * source_trust_weight for m in linked),
            )
        else:
            raw_base = merge_meta.get("base_trust", event_row["trust"])
            base_trust = min(0.999, float(raw_base))

        new_trust = escalate_trust(
            Decimal(str(base_trust)),
            independent_count,
            decay_lambda,
            is_official=any_official,
        )
        if any_official:
            details["credibility_factors"] = {"official_override": 1.0}
        else:
            max_src = max((float(m.source_trust) for m in linked), default=base_trust)
            details["credibility_factors"] = {
                "source_trust": round(max_src, 4),
                "independent_sources": round(
                    exponential_saturation(independent_count, decay_lambda), 4
                ),
                "detail_consistency": 1.0 if independent_count >= 2 else 0.0,
            }
        prev_merged = int(merge_meta.get("merged_events", len(linked) + unlinked + 1))
        details["merge"] = {
            "base_trust": round(base_trust, 4),
            "merged_events": max(1, prev_merged - 1),
            "independent_count": independent_count,
            "unlinked_events": unlinked,
            "decay_lambda": decay_lambda,
        }
        await conn.execute(
            update(_EVT)
            .where(_EVT.c.id == event_id)
            .values(trust=new_trust, details=details, updated_at=func.now())
        )
