"""Background loop that marks events as expired once they pass their TTL.

We intentionally leave ``events.trust`` untouched so historical views still show their original
scores.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime

from emap.core.aio import wait_event
from emap.worker.repository import WorkerRepository

log = logging.getLogger(__name__)


class EventExpirer:
    def __init__(
        self,
        repo: WorkerRepository,
        *,
        interval_seconds: float = 30.0,
        on_expired: Callable[[int], None] | None = None,
    ) -> None:
        self._repo = repo
        self._interval = interval_seconds
        self._on_expired = on_expired

    async def expire_once(self, now: datetime | None = None) -> int:
        count = await self._repo.expire_events(now=now)
        if count > 0:
            log.info("expired %d event(s)", count)
            if self._on_expired is not None:
                self._on_expired(count)
        return count

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.expire_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("event expirer pass failed: %s", type(exc).__name__)
            await wait_event(stop, self._interval)
