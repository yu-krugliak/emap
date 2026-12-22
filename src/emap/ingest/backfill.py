"""Fills in missed messages using ``sources.backfill_cursor`` (no Telethon imports here).

The cursor tracks the highest message ID where we know there are no gaps below it. Only this
module advances it, inside the same DB transaction as the page it just wrote, so any post
Telegram didn't push live stays above the cursor until a backfill pass catches it. If there's
no cursor yet, or it hasn't been verified within ``max_gap_s``, we just fetch the last
``initial_s`` seconds. Only one pass runs at a time.
"""

import asyncio
import contextlib
import logging
import random
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Protocol

from emap.ingest.repository import CursorState
from emap.ingest.sources.base import (
    HistoryPage,
    HistoryReader,
    RateLimitedError,
    SourceRef,
    SourceUnavailableError,
)
from emap.ingest.writer import BackfillPage, WriterClosedError
from emap.observability import metrics

log = logging.getLogger(__name__)

_FLOOD_RETRIES = 3
_CRASH_BACKOFF_MAX_S = 60.0


class Trigger(StrEnum):
    STARTUP = "startup"
    RECONNECT = "reconnect"
    RECONCILE = "reconcile"
    ADDED = "added"


class PageWriter(Protocol):
    async def write_page(self, page: BackfillPage) -> int: ...


class CursorStore(Protocol):
    async def get_cursor_state(self, source_id: int) -> CursorState: ...


class Peers(Protocol):
    @property
    def peers(self) -> Mapping[int, SourceRef]: ...


@dataclass
class BackfillStats:
    runs: dict[Trigger, int] = field(default_factory=lambda: dict.fromkeys(Trigger, 0))
    recovered: int = 0  # rows saved by backfill that we missed live or while down
    errors: int = 0
    flood_wait_s: float = 0.0
    last_pass_at: datetime | None = None


def _now() -> datetime:
    return datetime.now(UTC)


class Backfiller:
    def __init__(
        self,
        writer: PageWriter,
        cursors: CursorStore,
        registry: Peers,
        *,
        initial_s: float,
        max_gap_s: float,
        reconcile_s: float,
        flood_wait_max_s: float,
        clock: Callable[[], datetime] = _now,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._writer = writer
        self._cursors = cursors
        self._registry = registry
        self._initial = timedelta(seconds=initial_s)
        self._max_gap = timedelta(seconds=max_gap_s)
        self._reconcile_s = reconcile_s
        self._flood_wait_max_s = flood_wait_max_s
        self._clock = clock
        self._sleep = sleep  # only used for FLOOD_WAIT sleeps (swapped out in tests)
        self._history: HistoryReader | None = None
        self._requested: dict[int | None, Trigger] = {}  # None means all active sources
        self._wake = asyncio.Event()
        self._not_before: dict[int, datetime] = {}
        self._tasks: list[asyncio.Task[None]] = []
        self.idle = asyncio.Event()  # set when nothing is queued or running (handy for tests)
        self.idle.set()
        self.stats = BackfillStats()

    # ------------------------------------------------------------ SourceEvents

    def on_connected(self, history: HistoryReader) -> None:
        self._history = history
        self.request(None, Trigger.STARTUP)

    def on_reconnected(self) -> None:
        self.request(None, Trigger.RECONNECT)

    # ------------------------------------------------------------ requests

    def on_added(self, added: Sequence[tuple[int, SourceRef]]) -> None:
        """Hook called by `SourceRegistry` when a new source gets added at runtime."""
        for _peer, ref in added:
            self.request(ref.id, Trigger.ADDED)

    def request(self, source_id: int | None, trigger: Trigger) -> None:
        if source_id is None:
            self._requested = {None: trigger}  # full pass supersedes any single-source requests
        elif None not in self._requested:
            self._requested.setdefault(source_id, trigger)
        self.idle.clear()
        self._wake.set()

    # ------------------------------------------------------------ lifecycle

    def start(self) -> None:
        if not self._tasks:
            self._tasks = [
                asyncio.create_task(self._supervise(), name="backfill"),
                asyncio.create_task(self._reconcile_loop(), name="backfill-reconcile"),
            ]

    async def aclose(self) -> None:
        tasks, self._tasks = self._tasks, []
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _reconcile_loop(self) -> None:
        while True:
            await asyncio.sleep(self._reconcile_s)
            if self._history is not None:
                self.request(None, Trigger.RECONCILE)

    async def _supervise(self) -> None:
        """Keep the worker running so an unexpected error in one pass doesn't kill backfilling."""
        backoff = 1.0
        while True:
            try:
                await self._work()
                return  # writer's closed, so we can't persist anything else
            except Exception:
                log.exception("backfill worker crashed; restarting in %.0f s", backoff)
                self.stats.errors += 1
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, _CRASH_BACKOFF_MAX_S)
                self._wake.set()

    async def _work(self) -> None:
        while True:
            if not self._requested:
                self.idle.set()
            await self._wake.wait()
            self._wake.clear()
            if self._history is None or not self._requested:
                continue
            requested, self._requested = self._requested, {}
            try:
                await self._pass(self._history, requested)
            except WriterClosedError:
                log.info("backfill stopped: the writer is closed")
                self.idle.set()
                return
            self.stats.last_pass_at = self._clock()

    # ------------------------------------------------------------ one pass

    async def _pass(self, history: HistoryReader, requested: dict[int | None, Trigger]) -> None:
        peers = dict(self._registry.peers)
        if None in requested:
            trigger = requested[None]
            targets = [(peer, ref, trigger) for peer, ref in peers.items()]
        else:
            by_id = {ref.id: (peer, ref) for peer, ref in peers.items()}
            targets = [
                (*by_id[sid], trig)
                for sid, trig in requested.items()
                if sid is not None and sid in by_id  # skip if it got removed in the meantime
            ]
        for peer, ref, trigger in targets:
            if ref.id not in {r.id for r in self._registry.peers.values()}:
                continue  # got deactivated mid-pass
            not_before = self._not_before.get(ref.id)
            if not_before is not None and self._clock() < not_before:
                log.info("backfill %s skipped: rate limited until %s", ref.name, not_before)
                continue
            self.stats.runs[trigger] += 1
            metrics.BACKFILL_RUNS.add(1, {"trigger": trigger.value})
            await self._source(history, peer, ref, trigger)

    def _error(self, ref: SourceRef, reason: str) -> None:
        self.stats.errors += 1
        metrics.BACKFILL_ERRORS.add(1, {"source": metrics.source_label(ref.id), "reason": reason})

    async def _source(
        self, history: HistoryReader, peer: int, ref: SourceRef, trigger: Trigger
    ) -> None:
        for attempt in range(1, _FLOOD_RETRIES + 1):
            try:
                recovered = await self._read(history, peer, ref)
            except RateLimitedError as exc:
                if exc.seconds > self._flood_wait_max_s or attempt == _FLOOD_RETRIES:
                    self._not_before[ref.id] = self._clock() + timedelta(seconds=exc.seconds)
                    log.warning(
                        "backfill %s aborted: FLOOD_WAIT %d s; next try after it expires",
                        ref.name,
                        exc.seconds,
                    )
                    self._error(ref, "flood_wait")
                    return
                wait = exc.seconds * (1 + random.uniform(0, 0.1))  # noqa: S311 - jitter only
                log.warning("backfill %s: FLOOD_WAIT, sleeping %.0f s", ref.name, wait)
                self.stats.flood_wait_s += wait
                metrics.FLOOD_WAIT.add(wait)
                await self._sleep(wait)
                continue  # iterator is dead now, so restart from the last committed cursor
            except SourceUnavailableError as exc:
                log.warning("backfill %s skipped: %s", ref.name, exc.reason)
                self._error(ref, "unavailable")
                return
            except WriterClosedError:
                raise
            except Exception:
                log.exception("backfill %s failed", ref.name)
                self._error(ref, "error")
                return
            self._not_before.pop(ref.id, None)
            self.stats.recovered += recovered
            if recovered:
                metrics.BACKFILL_RECOVERED.add(
                    recovered, {"source": metrics.source_label(ref.id), "trigger": trigger.value}
                )
            if recovered and trigger in (Trigger.RECONNECT, Trigger.RECONCILE):
                # These should've come through the live feed.
                log.warning(
                    "backfill %s (%s): recovered %d post(s) the live feed did not deliver",
                    ref.name,
                    trigger.value,
                    recovered,
                )
            elif recovered:
                log.info(
                    "backfill %s (%s): stored %d post(s) from history",
                    ref.name,
                    trigger.value,
                    recovered,
                )
            else:
                log.info("backfill %s (%s): no gap", ref.name, trigger.value)
            return

    async def _read(self, history: HistoryReader, peer: int, ref: SourceRef) -> int:
        state = await self._cursors.get_cursor_state(ref.id)
        now = self._clock()
        stale = state.verified_at is None or now - state.verified_at > self._max_gap
        if state.cursor is None or stale:
            if state.cursor is not None:
                log.warning(
                    "backfill %s: cursor %d not verified since %s; reading only the last %s",
                    ref.name,
                    state.cursor,
                    state.verified_at,
                    self._initial,
                )
            recovered, last = await self._write_all(
                history.pages_since(ref, peer, now - self._initial), ref
            )
            if last is None:  # nothing in that window, so just anchor on the latest message
                top = await history.top_id(ref, peer)
                if top is not None:
                    await self._writer.write_page(BackfillPage(ref.id, (), top))
            return recovered

        recovered, last = await self._write_all(history.pages_after(ref, peer, state.cursor), ref)
        if last is None:
            # Nothing new came back, so bump verified_at to keep the cursor from going stale.
            await self._writer.write_page(BackfillPage(ref.id, (), state.cursor))
        return recovered

    async def _write_all(
        self, pages: AsyncIterator[HistoryPage], ref: SourceRef
    ) -> tuple[int, int | None]:
        recovered = 0
        last: int | None = None
        async for page in pages:
            recovered += await self._writer.write_page(BackfillPage(ref.id, page.msgs, page.max_id))
            last = page.max_id
        return recovered, last
