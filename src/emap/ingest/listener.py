"""Core runner for ``emap run`` and ``replay``: wires source -> writer -> repo, plus registry and
backfiller.

Shutdown always runs in the same order: disconnect the source first (stops incoming updates and
frees the session), stop the backfiller, drain the writer for up to ``shutdown_flush_s``, then
close the registry's LISTEN connection. After that, the caller (`run_locked`) drops the session
lock.
"""

import asyncio
import contextlib
import logging
from enum import StrEnum
from typing import Protocol

from emap.ingest.backfill import Backfiller
from emap.ingest.sources.base import MessageSource, NoEvents, SourceEvents, SourceRef
from emap.ingest.writer import Writer

log = logging.getLogger(__name__)


class StopReason(StrEnum):
    STOPPED = "stop requested"
    DISCONNECTED = "source disconnected"
    WRITE_FAILED = "database write failed"
    FINISHED = "source finished"  # finite source (like file replay) reached the end


class Registry(Protocol):
    """Backed by `SourceRegistry` during `run`, or a static stub during replay."""

    def lookup(self, peer_id: int) -> SourceRef | None: ...

    async def start(self) -> None: ...

    async def aclose(self) -> None: ...


class StaticSources:
    """No-op registry for replay, which resolves sources directly from the file header."""

    def lookup(self, peer_id: int) -> SourceRef | None:
        return None

    async def start(self) -> None:
        pass

    async def aclose(self) -> None:
        pass


class Listener:
    def __init__(
        self,
        source: MessageSource,
        writer: Writer,
        registry: Registry,
        *,
        shutdown_flush_s: float,
        backfiller: Backfiller | None = None,
    ) -> None:
        self._source = source
        self._writer = writer
        self._registry = registry
        self._backfiller = backfiller
        self._shutdown_flush_s = shutdown_flush_s
        self._stop = asyncio.Event()
        self.unwritten = 0  # ops still in memory at shutdown (next backfill will pick them up)

    def request_stop(self) -> None:
        """Safe to call from a signal handler; just sets an asyncio event."""
        self._stop.set()

    async def run(self) -> StopReason:
        await self._registry.start()
        try:
            self._writer.start()
            hooks: SourceEvents = NoEvents()
            if self._backfiller is not None:
                self._backfiller.start()
                hooks = self._backfiller
            source_task = asyncio.create_task(
                self._source.run(self._writer, self._registry, hooks), name="source"
            )
            waiters = {
                source_task,
                asyncio.create_task(self._stop.wait(), name="stop"),
                asyncio.create_task(self._writer.failed.wait(), name="writer-failed"),
            }
            try:
                await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            finally:
                await self._shutdown(source_task)
                for task in waiters - {source_task}:
                    task.cancel()
        finally:
            await self._registry.aclose()

        ended = source_task.done() and not source_task.cancelled()
        if (
            ended
            and source_task.exception() is not None
            and (self._writer.failed.is_set() or self._stop.is_set())
        ):
            log.warning("source ended with %r during shutdown", source_task.exception())
        if self._writer.failed.is_set():
            return StopReason.WRITE_FAILED
        if self._stop.is_set():
            return StopReason.STOPPED
        # re-raise whatever killed the source (not logged in, rate limit, etc.)
        source_task.result()
        if getattr(self._source, "finite", False):
            return StopReason.FINISHED
        return StopReason.DISCONNECTED

    async def _shutdown(self, source_task: asyncio.Task[None]) -> None:
        await self._source.aclose()
        if not source_task.done():
            # aclose() should make run() exit, so don't let a stuck source hang shutdown forever
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(5):
                    await asyncio.wait({source_task})
            if not source_task.done():
                source_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await source_task
        if self._backfiller is not None:
            # Backfill depends on the source connection; any interrupted page gets re-read next run.
            await self._backfiller.aclose()
        self.unwritten = await self._writer.drain(self._shutdown_flush_s)
        stats = self._writer.stats
        log.info(
            "listener stopped: %d batch(es), %d new row(s), %d duplicate(s), %d unwritten",
            stats.batches,
            stats.inserted,
            stats.duplicates,
            self.unwritten,
        )
        if self.unwritten:
            log.warning(
                "%d op(s) were not written; the next backfill recovers them", self.unwritten
            )
