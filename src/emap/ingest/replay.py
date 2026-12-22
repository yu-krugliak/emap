"""``emap replay``: feed a JSONL export into a *separate* database.

We guard against mixing live and replay data in both directions: replay won't touch a DB with
live rows, and ``run`` won't touch a DB with replayed rows. Otherwise the unique constraint
would quietly swallow colliding posts.
"""

import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from sqlalchemy import Table, exists, insert, select
from sqlalchemy.ext.asyncio import AsyncEngine

from emap.db.models import Origin, RawMessage, Source
from emap.ingest.jsonl import SourceRecord, read_file
from emap.ingest.listener import Listener, StaticSources, StopReason
from emap.ingest.repository import RawMessageRepository
from emap.ingest.sources.file import FileSource
from emap.ingest.writer import Writer

log = logging.getLogger(__name__)

_RAW = cast(Table, RawMessage.__table__)
_SRC = cast(Table, Source.__table__)


class WrongDatabaseError(RuntimeError):
    pass


async def has_origin(engine: AsyncEngine, origin: Origin) -> bool:
    async with engine.connect() as conn:
        return bool(await conn.scalar(select(exists().where(_RAW.c.origin == origin.value))))


async def refuse_mixed(engine: AsyncEngine, *, writing: Origin) -> None:
    """Make sure live and replayed rows never end up in the same database."""
    other = Origin.LIVE if writing is Origin.REPLAY else Origin.REPLAY
    if await has_origin(engine, other):
        if writing is Origin.REPLAY:
            raise WrongDatabaseError(
                "the target database has live rows; replay only into a separate database"
            )
        raise WrongDatabaseError(
            "this database has replayed rows (a replay database?); refusing to listen into it"
        )


async def ensure_sources(engine: AsyncEngine, sources: Sequence[SourceRecord]) -> dict[str, int]:
    """Resolve header source keys to DB IDs, creating any missing sources by name."""
    ids: dict[str, int] = {}
    async with engine.begin() as conn:
        existing = {r.name: int(r.id) for r in await conn.execute(select(_SRC.c.id, _SRC.c.name))}
        for src in sources:
            if src.name in existing:
                ids[src.key] = existing[src.name]
                continue
            new_id = await conn.scalar(
                insert(_SRC)
                .values(
                    name=src.name,
                    tg_username=src.tg_username,
                    is_official=src.is_official,
                    trust=src.trust,
                    default_region_code=src.default_region_code,
                )
                .returning(_SRC.c.id)
            )
            ids[src.key] = int(cast(int, new_id))
            log.info("replay: created source %s", src.name)
    return ids


@dataclass(frozen=True)
class ReplayResult:
    reason: StopReason
    read: int
    inserted: int
    duplicates: int
    unwritten: int
    seconds: float

    @property
    def rate(self) -> float:
        return self.read / self.seconds if self.seconds > 0 else 0.0


@dataclass(frozen=True)
class ReplayJob:
    listener: Listener
    source: FileSource
    writer: Writer

    async def run(self, run_listener: Callable[[Listener], Awaitable[StopReason]]) -> ReplayResult:
        """Execute via ``run_listener`` (the CLI wraps it with stop-signal handling)."""
        started = time.monotonic()
        reason = await run_listener(self.listener)
        return ReplayResult(
            reason=reason,
            read=self.source.emitted,
            inserted=self.writer.stats.inserted,
            duplicates=self.writer.stats.duplicates,
            unwritten=self.listener.unwritten,
            seconds=time.monotonic() - started,
        )


async def prepare(
    engine: AsyncEngine,
    path: Path,
    *,
    speed: float | None,
    keep_time: bool,
    batch_flush_ms: int,
    batch_max: int,
    buffer_max: int,
    shutdown_flush_s: float = 300,
) -> ReplayJob:
    """
    Validate the file and target DB, create any missing sources, and wire up the replay listener.
    """
    header, records = read_file(path)
    await refuse_mixed(engine, writing=Origin.REPLAY)
    ids = await ensure_sources(engine, header.sources)
    writer = Writer(
        RawMessageRepository(engine),
        flush_ms=batch_flush_ms,
        batch_max=batch_max,
        queue_max=buffer_max,
    )
    source = FileSource(
        records, ids, speed=speed, keep_time=keep_time, backlog=lambda: writer.backlog
    )
    listener = Listener(source, writer, StaticSources(), shutdown_flush_s=shutdown_flush_s)
    return ReplayJob(listener, source, writer)
