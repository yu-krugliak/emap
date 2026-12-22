"""Tracks Telegram connection health for logging, healthchecks, and bailout (no Telethon imports).

Telethon 1.x keeps ``is_connected()`` returning True while reconnecting, so we poll a transport
``probe`` every second instead. Since Telethon retries forever, we give up after ``give_up_s``
of continuous downtime so the supervisor can restart with a fresh client.
"""

import asyncio
import logging
import time
from collections.abc import Callable

log = logging.getLogger(__name__)


class TelegramDisconnectedError(ConnectionError):
    def __init__(self, seconds: float) -> None:
        super().__init__(f"Telegram unreachable for {seconds:.0f} s; giving up")
        self.seconds = seconds


class ConnectionMonitor:
    def __init__(
        self,
        probe: Callable[[], bool],
        *,
        give_up_s: float,
        interval_s: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._probe = probe
        self._give_up_s = give_up_s
        self._interval_s = interval_s
        self._clock = clock
        self.connected = True
        self.disconnected_since: float | None = None  # monotonic timestamp from clock()
        self.disconnects = 0

    @property
    def disconnected_for(self) -> float:
        if self.disconnected_since is None:
            return 0.0
        return self._clock() - self.disconnected_since

    def check(self) -> None:
        """Run one probe tick; raises `TelegramDisconnectedError` if we've been down too long."""
        now = self._clock()
        up = self._probe()
        if up and not self.connected:
            log.warning("telegram reconnected after %.1f s", self.disconnected_for)
            self.connected, self.disconnected_since = True, None
        elif not up and self.connected:
            log.warning("telegram disconnected; Telethon is reconnecting")
            self.connected, self.disconnected_since = False, now
            self.disconnects += 1
        if not self.connected and self.disconnected_for > self._give_up_s:
            raise TelegramDisconnectedError(self.disconnected_for)

    async def run(self) -> None:
        while True:
            await asyncio.sleep(self._interval_s)
            self.check()
