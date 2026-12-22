"""Single place that writes to ``raw_messages``.

We use SQLAlchemy Core here instead of ORM sessions since the listener inserts in batches
and has no use for identity-mapped objects.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from itertools import batched
from typing import Any, cast

from sqlalchemy import Table, delete, exists, func, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from emap.db.models import Event, EventMessage, RawMessage, Source, Status
from emap.ingest.schema import RawMessageIn

_RAW = cast(Table, RawMessage.__table__)
_SRC = cast(Table, Source.__table__)
_EVT = cast(Table, Event.__table__)
_EM = cast(Table, EventMessage.__table__)

# Each row binds 12 params, and asyncpg caps a single statement at 32,767 params.
INSERT_CHUNK = 1000

# If the worker already finished a row and its text gets edited, send it back to the queue.
_REQUEUE_FROM = frozenset({Status.DONE, Status.SKIPPED, Status.FAILED})


@dataclass(frozen=True, slots=True)
class CursorState:
    cursor: int | None
    verified_at: datetime | None


class EditResult(StrEnum):
    NOT_FOUND = "not_found"
    UNCHANGED = "unchanged"
    UPDATED = "updated"
    REQUEUED = "requeued"


@dataclass(frozen=True, slots=True)
class DeleteResult:
    raw_messages: int
    events: int


def _row(msg: RawMessageIn) -> dict[str, Any]:
    row = msg.model_dump()
    row["origin"] = msg.origin.value
    return row


class RawMessageRepository:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def insert_many(
        self,
        msgs: Sequence[RawMessageIn],
        *,
        advance_cursors: Mapping[int, int] | None = None,
    ) -> int:
        """Insert a batch while skipping duplicates, returning how many rows were actually new."""
        return len(await self.insert_new(msgs, advance_cursors=advance_cursors))

    async def insert_new(
        self,
        msgs: Sequence[RawMessageIn],
        *,
        advance_cursors: Mapping[int, int] | None = None,
    ) -> list[tuple[int, int]]:
        """Insert a batch while ignoring duplicates, returning ``(source_id, external_id)`` for
        newly inserted rows.

        The writer uses the returned keys to tell new posts apart from duplicates for metrics.
        ``advance_cursors`` (source_id -> message ID) runs in the same transaction so a crash can't
        bump a cursor past rows that didn't commit.
        """
        new: list[tuple[int, int]] = []
        async with self._engine.begin() as conn:
            for chunk in batched(msgs, INSERT_CHUNK, strict=False):
                stmt = (
                    pg_insert(_RAW)
                    .values([_row(m) for m in chunk])
                    .on_conflict_do_nothing(index_elements=[_RAW.c.source_id, _RAW.c.external_id])
                    .returning(_RAW.c.source_id, _RAW.c.external_id)
                )
                result = await conn.execute(stmt)
                new.extend((int(r.source_id), int(r.external_id)) for r in result)
            for source_id, to in (advance_cursors or {}).items():
                await self._advance_cursor(conn, source_id, to)
        return new

    async def backfilled(self, keys: Sequence[tuple[int, int]]) -> set[tuple[int, int]]:
        """
        Return the subset of keys that were saved by backfill (meaning the live push arrived late).
        """
        if not keys:
            return set()
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                select(_RAW.c.source_id, _RAW.c.external_id).where(
                    tuple_(_RAW.c.source_id, _RAW.c.external_id).in_(list(keys))
                    & (_RAW.c.origin == "backfill")
                )
            )
            return {(int(r.source_id), int(r.external_id)) for r in rows}

    async def latest_published(self) -> dict[int, datetime]:
        """
        Get the newest stored post timestamp per source (used to seed the lag metric on startup).
        """
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                select(_RAW.c.source_id, func.max(_RAW.c.published_at)).group_by(_RAW.c.source_id)
            )
            return {int(sid): at for sid, at in rows}

    async def get_cursor(self, source_id: int) -> int | None:
        return (await self.get_cursor_state(source_id)).cursor

    async def get_cursor_state(self, source_id: int) -> CursorState:
        async with self._engine.connect() as conn:
            row = (
                await conn.execute(
                    select(_SRC.c.backfill_cursor, _SRC.c.backfill_verified_at).where(
                        _SRC.c.id == source_id
                    )
                )
            ).one_or_none()
        if row is None or row.backfill_cursor is None:
            return CursorState(None, None if row is None else row.backfill_verified_at)
        return CursorState(int(row.backfill_cursor), row.backfill_verified_at)

    async def advance_cursor(self, source_id: int, to: int) -> None:
        async with self._engine.begin() as conn:
            await self._advance_cursor(conn, source_id, to)

    @staticmethod
    async def _advance_cursor(conn: AsyncConnection, source_id: int, to: int) -> None:
        # Keep this monotonic so out-of-order or concurrent calls can't move the cursor backwards.
        # Pin updated_at so it still means "source config changed", while always bumping verified_at
        # even when the cursor didn't advance (proving backfill just checked it).
        await conn.execute(
            update(_SRC)
            .where(_SRC.c.id == source_id)
            .values(
                backfill_cursor=func.greatest(func.coalesce(_SRC.c.backfill_cursor, 0), to),
                backfill_verified_at=func.now(),
                updated_at=_SRC.c.updated_at,
            )
        )

    async def apply_edit(
        self, source_id: int, external_id: int, text: str, edited_at: datetime
    ) -> EditResult:
        """Apply an edit from a channel to an existing row.

        We lock the row first so the worker can't claim or finish it mid-edit. If it's currently
        ``processing``, we leave the status alone and let the worker notice the bumped
        ``text_version`` and re-queue it when it finishes.
        """
        key = (_RAW.c.source_id == source_id) & (_RAW.c.external_id == external_id)
        async with self._engine.begin() as conn:
            current = (
                await conn.execute(
                    select(_RAW.c.id, _RAW.c.status, _RAW.c.text).where(key).with_for_update()
                )
            ).one_or_none()
            if current is None:
                return EditResult.NOT_FOUND
            if current.text == text:
                return EditResult.UNCHANGED

            values: dict[str, Any] = {
                "text": text,
                "edited_at": edited_at,
                "text_version": _RAW.c.text_version + 1,
            }
            requeue = current.status in _REQUEUE_FROM
            if requeue:
                values |= {
                    "status": Status.NEW.value,
                    "attempts": 0,
                    "last_error": None,
                    "locked_at": None,
                }
            await conn.execute(update(_RAW).where(_RAW.c.id == current.id).values(**values))
        return EditResult.REQUEUED if requeue else EditResult.UPDATED

    async def delete_messages(self, source_id: int, external_ids: Sequence[int]) -> DeleteResult:
        """Remove stored raw_messages along with any events that end up with no messages left.

        ``ON DELETE CASCADE`` cleans up related ``event_messages``, ``message_analyses``, and
        ``model_calls`` rows. Any linked event left with zero ``event_messages`` gets deleted too,
        which fires ``NOTIFY events_changed`` with ``op = 'DELETE'``.
        """
        ids = list(dict.fromkeys(int(mid) for mid in external_ids))
        if not ids:
            return DeleteResult(0, 0)
        async with self._engine.begin() as conn:
            raw_ids = list(
                (
                    await conn.execute(
                        select(_RAW.c.id)
                        .where((_RAW.c.source_id == source_id) & _RAW.c.external_id.in_(ids))
                        .with_for_update()
                    )
                ).scalars()
            )
            if not raw_ids:
                return DeleteResult(0, 0)
            event_ids = list(
                (
                    await conn.execute(
                        select(_EM.c.event_id).where(_EM.c.raw_message_id.in_(raw_ids)).distinct()
                    )
                ).scalars()
            )
            await conn.execute(delete(_RAW).where(_RAW.c.id.in_(raw_ids)))
            deleted_events = 0
            if event_ids:
                orphan = ~exists(select(1).where(_EM.c.event_id == _EVT.c.id))
                res = await conn.execute(
                    delete(_EVT).where(_EVT.c.id.in_(event_ids) & orphan).returning(_EVT.c.id)
                )
                deleted_events = len(res.all())
        return DeleteResult(raw_messages=len(raw_ids), events=deleted_events)
