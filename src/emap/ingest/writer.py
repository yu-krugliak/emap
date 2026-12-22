"""Batched, in-order writer for ``raw_messages`` (no Telethon imports here).

A single consumer task processes ops in arrival order. Inserts get batched into one transaction
(and one NOTIFY per batch). An edit, delete, or backfill page flushes any pending inserts first,
and backfill pages advance the source cursor in the same transaction as their rows. Transient DB
failures retry for up to ``outage_max_s`` while ops buffer in memory; rows that keep failing
non-transiently get quarantined (logged by ID only, never raw text).
"""

import asyncio
import contextlib
import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from typing import Protocol

from emap.db.errors import describe, is_transient
from emap.db.models import Origin
from emap.ingest.repository import DeleteResult, EditResult
from emap.ingest.schema import RawMessageIn
from emap.ingest.sources.base import Delete, Edit, Insert, Op
from emap.observability import metrics

log = logging.getLogger(__name__)

type Key = tuple[int, int]  # (source_id, external_id)


class Repository(Protocol):
    async def insert_new(
        self, msgs: Sequence[RawMessageIn], *, advance_cursors: Mapping[int, int] | None = None
    ) -> list[Key]: ...

    async def apply_edit(
        self, source_id: int, external_id: int, text: str, edited_at: datetime
    ) -> EditResult: ...

    async def delete_messages(
        self, source_id: int, external_ids: Sequence[int]
    ) -> DeleteResult: ...

    async def advance_cursor(self, source_id: int, to: int) -> None: ...

    async def backfilled(self, keys: Sequence[Key]) -> set[Key]: ...


@dataclass(frozen=True, slots=True)
class BackfillPage:
    """A page of historical posts plus the cursor position it proves we've covered."""

    source_id: int
    msgs: tuple[RawMessageIn, ...]
    cursor_to: int


class BufferFullError(RuntimeError):
    def __init__(self, size: int) -> None:
        super().__init__(f"write queue is full ({size} ops): the database is not keeping up")


class DatabaseOutageError(RuntimeError):
    def __init__(self, seconds: float) -> None:
        super().__init__(f"database writes kept failing for {seconds:.0f} s")


class WriterClosedError(RuntimeError):
    """Raised if the writer stops (due to failure or shutdown) before a page finishes writing."""


@dataclass
class WriterStats:
    batches: int = 0
    inserted: int = 0  # newly inserted rows across both live and backfill
    duplicates: int = 0  # live rows ignored by the unique constraint
    edits: dict[EditResult, int] = field(default_factory=lambda: dict.fromkeys(EditResult, 0))
    deleted_messages: int = 0
    deleted_events: int = 0
    pages: int = 0
    backfilled: int = 0  # new rows specifically from backfill pages
    quarantined: int = 0
    outages: int = 0


@dataclass(slots=True)
class _PageOp:
    page: BackfillPage
    done: asyncio.Future[int]


class _Close:
    """Sentinel placed on the queue so everything ahead of it flushes before the consumer exits."""


_CLOSE = _Close()


class Writer:
    def __init__(
        self,
        repo: Repository,
        *,
        flush_ms: int,
        batch_max: int,
        queue_max: int,
        outage_max_s: float = 30.0,
        retry_initial_s: float = 0.25,
        retry_max_s: float = 5.0,
    ) -> None:
        self._repo = repo
        self._flush_s = flush_ms / 1000
        self._batch_max = batch_max
        self._queue_max = queue_max
        self._outage_max_s = outage_max_s
        self._retry_initial_s = retry_initial_s
        self._retry_max_s = retry_max_s
        # Left unbounded intentionally: we enforce the cap in `submit` so the close sentinel can
        # always fit at the back of the queue.
        self._queue: asyncio.Queue[Op | _PageOp | _Close] = asyncio.Queue()
        self._pending: list[RawMessageIn] = []
        self._waiting: set[asyncio.Future[int]] = set()
        self._task: asyncio.Task[None] | None = None
        self._closing = False
        self.failed = asyncio.Event()
        self.error: BaseException | None = None
        self.outage_since: float | None = None  # event-loop time when the current outage started
        self.last_ok: float | None = None  # monotonic timestamp of the last successful DB call
        self.stats = WriterStats()

    # ------------------------------------------------------------ producer side

    def submit(self, op: Op) -> None:
        if self._closing or self.failed.is_set():
            log.warning("writer is not accepting ops; dropped %s", type(op).__name__)
            return
        if self._queue.qsize() >= self._queue_max:
            self._fail(BufferFullError(self._queue_max))
            return
        self._queue.put_nowait(op)

    async def write_page(self, page: BackfillPage) -> int:
        """Enqueue a backfill page after all previously submitted ops and wait for it to commit.

        Returns the number of newly inserted posts, or raises `WriterClosedError` if the writer
        shuts down or fails first.
        """
        if self._closing or self.failed.is_set():
            raise WriterClosedError("writer is not accepting pages")
        done: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        self._waiting.add(done)
        self._queue.put_nowait(_PageOp(page, done))
        try:
            return await done
        finally:
            self._waiting.discard(done)

    @property
    def backlog(self) -> int:
        """Total ops queued or sitting in the current batch waiting to be written."""
        return self._queue.qsize() + len(self._pending)

    @property
    def capacity(self) -> int:
        return self._queue_max

    # ------------------------------------------------------------ lifecycle

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._consume(), name="writer")

    async def drain(self, limit_s: float) -> int:
        """Flush everything currently queued, then stop; returns how many ops didn't make it."""
        self._closing = True
        task = self._task
        if task is None or task.done():
            self._reject_waiting("writer stopped")
            return self.backlog
        self._queue.put_nowait(_CLOSE)
        try:
            async with asyncio.timeout(limit_s):
                await asyncio.shield(task)
        except TimeoutError:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._reject_waiting("writer stopped before the page was written")
        # don't count the close sentinel
        left = self.backlog - (1 if not self._queue.empty() else 0)
        return max(left, 0)

    # ------------------------------------------------------------ consumer side

    def _fail(self, exc: BaseException) -> None:
        if not self.failed.is_set():
            log.error("writer failed: %s", exc)
            self.error = exc
            self.failed.set()
        self._reject_waiting(f"writer failed: {exc}")

    def _reject_waiting(self, why: str) -> None:
        for fut in list(self._waiting):
            if not fut.done():
                fut.set_exception(WriterClosedError(why))

    async def _consume(self) -> None:
        loop = asyncio.get_running_loop()
        deadline = 0.0
        try:
            while True:
                if self._pending:
                    try:
                        async with asyncio.timeout(max(deadline - loop.time(), 0)):
                            op = await self._queue.get()
                    except TimeoutError:
                        await self._flush()
                        continue
                else:
                    op = await self._queue.get()

                if isinstance(op, _Close):
                    await self._flush()
                    return
                if isinstance(op, Insert):
                    if not self._pending:
                        deadline = loop.time() + self._flush_s
                    self._pending.append(op.msg)
                    if len(self._pending) >= self._batch_max:
                        await self._flush()
                elif isinstance(op, Edit):
                    await self._flush()
                    await self._edit(op.msg)
                elif isinstance(op, Delete):
                    await self._flush()
                    await self._delete(op)
                else:
                    await self._flush()
                    await self._page(op)
        except Exception as exc:  # outage timed out or unexpected bug, tear down the listener
            self._fail(exc)

    async def _flush(self) -> None:
        if not self._pending:
            return
        batch = self._pending
        new = await self._insert(batch)
        # only clear after write succeeds so `backlog` still reflects failed batches
        self._pending = []
        inserted = len(new)
        self.stats.batches += 1
        self.stats.inserted += inserted
        self.stats.duplicates += len(batch) - inserted
        log.info("stored %d new of %d", inserted, len(batch))
        await self._observe_live(batch, new)

    async def _observe_live(self, batch: Sequence[RawMessageIn], new: Sequence[Key]) -> None:
        """Record lag metrics for every live post (new or duplicate) and flag late live pushes."""
        fresh = set(new)
        now = datetime.now(UTC)
        dups: list[Key] = []
        for msg in batch:
            key = (msg.source_id, msg.external_id)
            is_new = key in fresh
            fresh.discard(key)  # if the same post appears twice in one batch, the second is a dup
            if msg.origin is Origin.LIVE:
                metrics.record_live(
                    msg.source_id, msg.published_at, msg.received_at, new=is_new, now=now
                )
            if not is_new:
                dups.append(key)
        if dups:
            metrics.SKIPPED.add(len(dups), {"reason": "duplicate"})
            try:
                won = await self._repo.backfilled(dups)
            except Exception as exc:  # don't fail a good write over a metrics lookup
                log.debug("backfill-won lookup failed: %s", describe(exc))
                return
            for source_id, n in Counter(sid for sid, _ in won).items():
                metrics.BACKFILL_WON.add(n, {"source": metrics.source_label(source_id)})

    async def _edit(self, msg: RawMessageIn) -> None:
        result = await self._apply_edit(msg)
        if result is None:
            return
        if result is EditResult.NOT_FOUND:
            # We didn't have this post yet (e.g. media that just got a caption, or pre-dating our
            # DB).
            self.stats.inserted += len(await self._insert([msg]))
        self._count_edit(result)
        log.info("edit %s/%s: %s", msg.source_id, msg.external_id, result.value)

    def _count_edit(self, result: EditResult) -> None:
        self.stats.edits[result] += 1
        metrics.EDITS.add(1, {"result": result.value})

    async def _delete(self, op: Delete) -> None:
        try:
            result = await self._retrying(
                lambda: self._repo.delete_messages(op.source_id, op.external_ids)
            )
        except DatabaseOutageError:
            raise
        except Exception as exc:
            self.stats.quarantined += len(op.external_ids)
            metrics.QUARANTINED.add(len(op.external_ids), {"what": "delete"})
            log.error(
                "quarantined delete of %s/%s: %s",
                op.source_id,
                op.external_ids,
                describe(exc),
            )
            return
        self.stats.deleted_messages += result.raw_messages
        self.stats.deleted_events += result.events
        if result.raw_messages or result.events:
            log.info(
                "deleted %d message(s) and %d event(s) for source %s (ids=%s)",
                result.raw_messages,
                result.events,
                op.source_id,
                op.external_ids,
            )

    async def _page(self, op: _PageOp) -> None:
        page = op.page
        # Apply edits before inserting: if we crash before the insert, the cursor hasn't moved,
        # so the page just gets replayed next time. NOT_FOUND is fine since the insert adds it.
        for msg in page.msgs:
            if msg.edited_at is not None:
                result = await self._apply_edit(msg)
                if result is not None and result is not EditResult.NOT_FOUND:
                    self._count_edit(result)
        new = await self._insert(list(page.msgs), cursor=(page.source_id, page.cursor_to))
        inserted = len(new)
        self.stats.pages += 1
        self.stats.inserted += inserted
        self.stats.backfilled += inserted
        if not op.done.done():
            op.done.set_result(inserted)

    # ------------------------------------------------------------ database calls

    async def _insert(
        self, msgs: Sequence[RawMessageIn], *, cursor: tuple[int, int] | None = None
    ) -> list[Key]:
        cursors = None if cursor is None else {cursor[0]: cursor[1]}
        try:
            new = await self._retrying(lambda: self._repo.insert_new(msgs, advance_cursors=cursors))
        except DatabaseOutageError:
            raise
        except Exception as exc:
            if len(msgs) > 1:
                log.warning(
                    "batch of %d failed with %s; retrying row by row", len(msgs), describe(exc)
                )
            new = []
            for msg in msgs:
                try:
                    new += await self._retrying(partial(self._repo.insert_new, [msg]))
                except DatabaseOutageError:
                    raise
                except Exception as row_exc:
                    self._quarantine(msg, row_exc, "insert")
            if cursor is not None:
                # Bad rows are already quarantined/logged, so advance the cursor past them.
                await self._retrying(lambda: self._repo.advance_cursor(*cursor))
        self._count_new(msgs, new)
        return new

    @staticmethod
    def _count_new(msgs: Sequence[RawMessageIn], new: Sequence[Key]) -> None:
        if not new:
            return
        fresh = set(new)
        per: Counter[tuple[int, str]] = Counter()
        for msg in msgs:
            key = (msg.source_id, msg.external_id)
            if key in fresh:
                # count each newly inserted post once even if duplicated in batch
                fresh.discard(key)
                per[(msg.source_id, msg.origin.value)] += 1
                metrics.note_published(msg.source_id, msg.published_at)
        for (source_id, origin), n in per.items():
            metrics.INGESTED.add(n, {"source": metrics.source_label(source_id), "origin": origin})

    async def _apply_edit(self, msg: RawMessageIn) -> EditResult | None:
        edited_at = msg.edited_at or msg.received_at
        try:
            return await self._retrying(
                lambda: self._repo.apply_edit(msg.source_id, msg.external_id, msg.text, edited_at)
            )
        except DatabaseOutageError:
            raise
        except Exception as exc:
            self._quarantine(msg, exc, "edit")
            return None

    def _quarantine(self, msg: RawMessageIn, exc: BaseException, what: str) -> None:
        self.stats.quarantined += 1
        metrics.QUARANTINED.add(1, {"what": what})
        log.error(
            "quarantined %s of %s/%s: %s (post text not logged)",
            what,
            msg.source_id,
            msg.external_id,
            describe(exc),
        )

    async def _retrying[T](self, call: Callable[[], Awaitable[T]]) -> T:
        loop = asyncio.get_running_loop()
        delay = self._retry_initial_s
        while True:
            try:
                result = await call()
            except Exception as exc:
                if not is_transient(exc):
                    raise
                now = loop.time()
                if self.outage_since is None:
                    self.outage_since = now
                    self.stats.outages += 1
                    log.warning(
                        "database write failed (%s); retrying for up to %.0f s",
                        describe(exc),
                        self._outage_max_s,
                    )
                elapsed = now - self.outage_since
                if elapsed >= self._outage_max_s:
                    raise DatabaseOutageError(elapsed) from exc
                await asyncio.sleep(min(delay, self._outage_max_s - elapsed))
                delay = min(delay * 2, self._retry_max_s)
                continue
            self.last_ok = time.monotonic()
            if self.outage_since is not None:
                log.warning(
                    "database writes recovered after %.1f s; %d op(s) waiting",
                    loop.time() - self.outage_since,
                    self.backlog,
                )
                self.outage_since = None
            return result
