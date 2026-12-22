"""Postgres LISTEN helper that wakes the worker when new rows arrive (e.g. ``raw_messages_new``)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

import asyncpg

from emap.core.aio import wait_event

log = logging.getLogger(__name__)

RAW_MESSAGES_CHANNEL = "raw_messages_new"
EVENTS_INSERTED_CHANNEL = "events_inserted"


class QueueNotifier:
    """Maintains a dedicated asyncpg LISTEN connection and sets ``wakeup`` on each notification.

    Also fires ``wakeup`` right after every (re)connect so we immediately catch rows inserted
    while we were offline instead of waiting for the fallback poll.
    """

    def __init__(
        self,
        dsn: str,
        *,
        channel: str = RAW_MESSAGES_CHANNEL,
        reconnect_delay_s: float = 2.0,
        max_reconnect_delay_s: float = 30.0,
    ) -> None:
        self._dsn = dsn
        self._channel = channel
        self._reconnect_delay_s = reconnect_delay_s
        self._max_reconnect_delay_s = max_reconnect_delay_s
        self.wakeup = asyncio.Event()
        self._stop = asyncio.Event()
        self._conn: asyncpg.Connection[Any] | None = None
        self._connected = False

    @property
    def connected(self) -> bool:
        return self._connected

    def stop(self) -> None:
        self._stop.set()
        self.wakeup.set()

    def _on_notify(
        self,
        _conn: Any,
        _pid: int,
        _channel: str,
        _payload: object,
    ) -> None:
        self.wakeup.set()

    async def run(self) -> None:
        delay = self._reconnect_delay_s
        while not self._stop.is_set():
            conn: asyncpg.Connection[Any] | None = None
            try:
                conn = await asyncpg.connect(self._dsn, timeout=10)
                self._conn = conn
                await conn.add_listener(self._channel, self._on_notify)
                self._connected = True
                delay = self._reconnect_delay_s
                self.wakeup.set()
                log.info("listening on PostgreSQL channel %s", self._channel)

                while not self._stop.is_set():
                    if conn.is_closed():
                        break
                    try:
                        await asyncio.wait_for(self._stop.wait(), timeout=15.0)
                    except TimeoutError:
                        # Ping the server to detect half-open / silently dropped TCP sockets.
                        await conn.execute("SELECT 1")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._connected = False
                if self._stop.is_set():
                    break
                log.warning(
                    "LISTEN %s connection error (%s); retrying in %.1fs",
                    self._channel,
                    type(exc).__name__,
                    delay,
                )
                await wait_event(self._stop, delay)
                delay = min(delay * 2, self._max_reconnect_delay_s)
            finally:
                self._connected = False
                self._conn = None
                if conn is not None and not conn.is_closed():
                    with contextlib.suppress(Exception):
                        await conn.remove_listener(self._channel, self._on_notify)
                    with contextlib.suppress(Exception):
                        await conn.close()
