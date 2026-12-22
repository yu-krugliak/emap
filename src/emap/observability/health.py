"""Tiny stdlib-only ``GET /health`` server and DB liveness probe (no web framework needed).

Returns 503 if the writer bailed out, Telegram has been disconnected longer than
``TELEGRAM_DOWN_S``, or the DB hasn't responded in ``DB_STALE_S``. Losing the advisory lock
cancels the whole run instead, which tears down the endpoint. `DbProbe` checks the queue
depth every 30 s and doubles as the DB heartbeat.
"""

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, cast

from sqlalchemy import Table, func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from emap.db.models import RawMessage, Status

log = logging.getLogger(__name__)

TELEGRAM_DOWN_S = 60.0
DB_STALE_S = 90.0
_RAW = cast(Table, RawMessage.__table__)


class DbProbe:
    def __init__(self, engine: AsyncEngine, *, interval_s: float = 30.0) -> None:
        self._engine = engine
        self._interval_s = interval_s
        self.depth: int | None = None
        self.last_ok: float | None = None  # time.monotonic()

    async def sample(self) -> None:
        async with self._engine.connect() as conn:
            value = await conn.scalar(
                select(func.count()).select_from(_RAW).where(_RAW.c.status == Status.NEW.value)
            )
        self.depth = int(value or 0)
        self.last_ok = time.monotonic()

    async def run(self) -> None:
        while True:
            try:
                await self.sample()
            except Exception as exc:  # keep probing; a failed check shouldn't crash the listener
                log.warning("database probe failed: %s", type(exc).__name__)
            await asyncio.sleep(self._interval_s)


@dataclass
class Health:
    writer_failed: Callable[[], bool]
    telegram_down_for: Callable[[], float | None]  # None before we have any connection state
    db_last_ok: Callable[[], float | None]  # monotonic timestamp of the last successful DB check
    buffer: Callable[[], int]
    started: float = field(default_factory=time.monotonic)

    def check(self) -> tuple[bool, dict[str, Any]]:
        now = time.monotonic()
        down = self.telegram_down_for()
        last_ok = self.db_last_ok()
        db_age = (now - last_ok) if last_ok is not None else (now - self.started)
        body: dict[str, Any] = {
            "telegram_connected": down is not None and down == 0,
            "disconnected_for_s": None if down is None else round(down, 1),
            "writer_failed": self.writer_failed(),
            "last_db_ok_age_s": round(db_age, 1),
            "buffer": self.buffer(),
        }
        problems = []
        if body["writer_failed"]:
            problems.append("writer failed")
        if down is not None and down > TELEGRAM_DOWN_S:
            problems.append("telegram unreachable")
        if db_age > DB_STALE_S:
            problems.append("database not answering")
        body["status"] = "ok" if not problems else "unhealthy: " + ", ".join(problems)
        return not problems, body


class HealthCheck(Protocol):
    def check(self) -> tuple[bool, dict[str, Any]]: ...


async def serve(health: HealthCheck, host: str, port: int) -> asyncio.Server:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            async with asyncio.timeout(5):
                request = await reader.readline()
                while await reader.readline() not in (b"\r\n", b"\n", b""):
                    pass  # drain and ignore request headers
            parts = request.decode("latin-1").split()
            if len(parts) >= 2 and parts[0] == "GET" and parts[1].split("?")[0] == "/health":
                ok, body = health.check()
                status = "200 OK" if ok else "503 Service Unavailable"
                payload = json.dumps(body).encode()
            else:
                status, payload = "404 Not Found", b'{"error":"not found"}'
            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode()
                + payload
            )
            await writer.drain()
        except TimeoutError, ConnectionError:
            pass
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()

    server = await asyncio.start_server(handle, host, port)
    log.info("health endpoint on http://%s:%d/health", host, port)
    return server
