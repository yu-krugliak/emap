"""Main worker loop: claims batches, runs them concurrently, reaps stuck leases, and expires old
events.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from emap.core.aio import wait_event
from emap.observability import worker_metrics
from emap.observability.health import DB_STALE_S
from emap.worker.config import WorkerConfig
from emap.worker.expirer import EventExpirer
from emap.worker.merger import EventMerger
from emap.worker.notify import QueueNotifier
from emap.worker.pipeline import WorkerPipeline
from emap.worker.protocols import ClaimedMessage, ProcessOutcome
from emap.worker.repository import WorkerRepository

log = logging.getLogger(__name__)


@dataclass
class WorkerHealth:
    """Health state exposed by the worker's ``GET /health`` endpoint."""

    db_last_ok: Callable[[], float | None]
    inflight: Callable[[], int]
    notifier_connected: Callable[[], bool]
    queue_depth: Callable[[], int | None]
    merge_notifier_connected: Callable[[], bool] | None = None
    started: float = field(default_factory=time.monotonic)

    def check(self) -> tuple[bool, dict[str, Any]]:
        now = time.monotonic()
        last_ok = self.db_last_ok()
        db_age = (now - last_ok) if last_ok is not None else (now - self.started)
        body: dict[str, Any] = {
            "notifier_connected": self.notifier_connected(),
            "inflight": self.inflight(),
            "queue_depth": self.queue_depth(),
            "last_db_ok_age_s": round(db_age, 1),
        }
        if self.merge_notifier_connected is not None:
            body["merge_notifier_connected"] = self.merge_notifier_connected()
        problems: list[str] = []
        if db_age > DB_STALE_S:
            problems.append("database not answering")
        body["status"] = "ok" if not problems else "unhealthy: " + ", ".join(problems)
        return not problems, body


class WorkerRunner:
    def __init__(
        self,
        *,
        repo: WorkerRepository,
        pipeline: WorkerPipeline,
        config: WorkerConfig,
        notifier: QueueNotifier | None = None,
        expirer: EventExpirer | None = None,
        merger: EventMerger | None = None,
        stats_tracker: worker_metrics.LLMStatsTracker | None = None,
        stats_log_interval_s: float = 60.0,
    ) -> None:
        self._repo = repo
        self._pipeline = pipeline
        self._cfg = config
        self._notifier = notifier
        self._expirer = expirer or EventExpirer(
            repo,
            interval_seconds=config.queue.expire_interval_seconds,
            on_expired=worker_metrics.record_expired,
        )
        self._merger = merger or EventMerger(
            repo,
            config.merge,
            on_merged=worker_metrics.record_merged,
        )
        self._stats = stats_tracker
        self._stats_interval = stats_log_interval_s
        self._stop = asyncio.Event()
        self._inflight: set[asyncio.Task[ProcessOutcome]] = set()
        self._slot_freed = asyncio.Event()

    @property
    def inflight_count(self) -> int:
        return len(self._inflight)

    def stop(self) -> None:
        self._stop.set()
        if self._notifier is not None:
            self._notifier.stop()
        self._slot_freed.set()

    async def run_once(self, *, limit: int | None = None) -> list[ProcessOutcome]:
        """Drain currently queued messages (up to ``limit``) and then run a final merge pass."""
        outcomes: list[ProcessOutcome] = []
        sem = asyncio.Semaphore(self._cfg.queue.concurrency)
        remaining = limit

        async def _run_one(msg: ClaimedMessage) -> ProcessOutcome:
            async with sem:
                return await self._pipeline.process(msg)

        while True:
            batch_size = self._cfg.queue.batch_size
            if remaining is not None:
                if remaining <= 0:
                    break
                batch_size = min(batch_size, remaining)
            batch = await self._repo.claim_batch(batch_size)
            if not batch:
                break
            if remaining is not None:
                remaining -= len(batch)
            results = await asyncio.gather(*(_run_one(m) for m in batch))
            outcomes.extend(results)
        await self._merger.merge_all()
        return outcomes

    async def run(self) -> None:
        """Keep running until ``stop()`` is called, then let in-flight messages wrap up."""
        bg_tasks: list[asyncio.Task[None]] = []
        if self._notifier is not None:
            bg_tasks.append(asyncio.create_task(self._notifier.run(), name="worker-notifier"))
        bg_tasks.append(asyncio.create_task(self._reaper_loop(), name="worker-reaper"))
        bg_tasks.append(asyncio.create_task(self._expirer.run(self._stop), name="worker-expirer"))
        bg_tasks.append(asyncio.create_task(self._merger.run(self._stop), name="worker-merger"))
        if self._stats is not None:
            bg_tasks.append(asyncio.create_task(self._stats_loop(), name="worker-stats"))

        log.info(
            "tg-worker started (concurrency=%d, batch_size=%d, decision=%s, extraction=%s)",
            self._cfg.queue.concurrency,
            self._cfg.queue.batch_size,
            self._cfg.models.decision_model,
            self._cfg.models.extraction_model,
        )
        try:
            await self._claim_loop()
        finally:
            self.stop()
            if self._inflight:
                log.info("waiting for %d in-flight message(s) to finish", len(self._inflight))
                await asyncio.gather(*self._inflight, return_exceptions=True)
            for task in bg_tasks:
                task.cancel()
            await asyncio.gather(*bg_tasks, return_exceptions=True)
            if self._stats is not None:
                self._stats.log_summary(reason="shutdown")
            log.info("tg-worker stopped cleanly")

    async def _claim_loop(self) -> None:
        max_conc = self._cfg.queue.concurrency
        batch_cap = self._cfg.queue.batch_size
        poll_s = self._cfg.queue.poll_interval_seconds

        while not self._stop.is_set():
            available = max_conc - len(self._inflight)
            if available <= 0:
                self._slot_freed.clear()
                await wait_event(self._slot_freed, 1.0)
                continue

            to_claim = min(batch_cap, available)
            try:
                batch = await self._repo.claim_batch(to_claim)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("claim_batch failed (%s); sleeping %.1fs", type(exc).__name__, poll_s)
                await wait_event(self._stop, poll_s)
                continue

            if batch:
                for msg in batch:
                    self._spawn(msg)
                continue

            await self._wait_for_work(poll_s)

    def _spawn(self, msg: ClaimedMessage) -> None:
        task = asyncio.create_task(self._pipeline.process(msg), name=f"worker-msg-{msg.id}")
        self._inflight.add(task)

        def _done(t: asyncio.Task[ProcessOutcome]) -> None:
            self._inflight.discard(t)
            self._slot_freed.set()
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    log.error("unhandled task exception for raw_message=%d: %r", msg.id, exc)

        task.add_done_callback(_done)

    async def _wait_for_work(self, timeout_s: float) -> None:
        if self._notifier is None:
            await wait_event(self._stop, timeout_s)
            return

        self._notifier.wakeup.clear()
        wake_task = asyncio.create_task(self._notifier.wakeup.wait())
        stop_task = asyncio.create_task(self._stop.wait())
        try:
            await asyncio.wait(
                {wake_task, stop_task},
                timeout=timeout_s,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for t in (wake_task, stop_task):
                t.cancel()
            await asyncio.gather(wake_task, stop_task, return_exceptions=True)

    async def _reaper_loop(self) -> None:
        interval = self._cfg.queue.reaper_interval_seconds
        lease = self._cfg.queue.lease_timeout_seconds
        max_attempts = self._cfg.queue.max_attempts
        while not self._stop.is_set():
            try:
                requeued, failed = await self._repo.reclaim_stale_locks(
                    lease, max_attempts=max_attempts
                )
                if requeued or failed:
                    log.warning("reclaimed stale locks: requeued=%d failed=%d", requeued, failed)
                    worker_metrics.record_reclaimed(requeued, failed)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("lease reaper failed: %s", type(exc).__name__)
            await wait_event(self._stop, interval)

    async def _stats_loop(self) -> None:
        if self._stats is None:
            return
        last_calls = 0
        while not self._stop.is_set():
            await wait_event(self._stop, self._stats_interval)
            if self._stop.is_set():
                break
            total_calls = self._stats.decision.calls + self._stats.geo.calls
            if total_calls > last_calls:
                self._stats.log_summary(reason="periodic")
                last_calls = total_calls
