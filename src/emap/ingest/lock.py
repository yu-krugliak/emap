"""Per-role Postgres advisory lock grabbed before we ever touch Telegram.

Running two clients on the same session file gets Telegram to revoke it (``AUTH_KEY_DUPLICATED``).
The lock sits on its own dedicated asyncpg connection, so if that connection drops, the lock is
gone too. Both asyncpg's termination listener and a periodic ``SELECT 1`` heartbeat watch for this
and flip `SingletonLock.lost` so the command knows to bail out.
"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from types import TracebackType
from typing import Self

import asyncpg

from emap.core.settings import SessionRole

log = logging.getLogger(__name__)

# Two-int advisory lock key: (APP_LOCK_CLASS, role id). Using our own class namespace keeps
# emap's locks from colliding with anything else in the DB. 0x656D6170 is "emap" in ASCII.
APP_LOCK_CLASS = 0x656D6170
_ROLE_IDS = {SessionRole.LISTENER: 1, SessionRole.CHECK: 2}

EXIT_LOCK_HELD = 3
EXIT_LOCK_LOST = 4


class LockHeldError(RuntimeError):
    def __init__(self, role: SessionRole) -> None:
        super().__init__(
            f"another emap process holds the {role.value!r} Telegram session "
            "(advisory lock is taken); refusing to start"
        )
        self.role = role


class LockLostError(RuntimeError):
    def __init__(self, role: SessionRole) -> None:
        super().__init__(f"lost the {role.value!r} session lock (DB connection dropped); stopping")
        self.role = role


def lock_key(role: SessionRole) -> tuple[int, int]:
    return APP_LOCK_CLASS, _ROLE_IDS[role]


class SingletonLock:
    def __init__(self, dsn: str, role: SessionRole, *, heartbeat_s: float = 5.0) -> None:
        self._dsn = dsn
        self.role = role
        self._heartbeat_s = heartbeat_s
        self._conn: asyncpg.Connection | None = None
        self._heartbeat: asyncio.Task[None] | None = None
        self.lost = asyncio.Event()

    @property
    def backend_pid(self) -> int:
        """Postgres backend PID holding the lock (handy for killing it in tests)."""
        if self._conn is None:
            raise RuntimeError("lock not acquired")
        return self._conn.get_server_pid()

    async def acquire(self) -> None:
        conn = await asyncpg.connect(self._dsn, timeout=10)
        try:
            got = await conn.fetchval("SELECT pg_try_advisory_lock($1, $2)", *lock_key(self.role))
        except BaseException:
            await conn.close()
            raise
        if not got:
            await conn.close()
            raise LockHeldError(self.role)
        self._conn = conn
        conn.add_termination_listener(self._on_terminated)
        self._heartbeat = asyncio.create_task(self._beat(conn), name=f"lock-heartbeat-{self.role}")
        log.info("session lock acquired", extra={"role": self.role.value})

    async def release(self) -> None:
        if self._heartbeat is not None:
            self._heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._heartbeat
            self._heartbeat = None
        conn, self._conn = self._conn, None
        if conn is None:
            return
        conn.remove_termination_listener(self._on_terminated)
        if conn.is_closed():
            return
        if self.lost.is_set():
            # Server's already unreachable, so a polite unlock/close would just hang and block
            # restart. Kill the socket immediately.
            conn.terminate()
            return
        # Closing the connection drops the lock automatically, but unlock explicitly for cleaner
        # logs.
        timeout = self._heartbeat_s
        try:
            await conn.execute(
                "SELECT pg_advisory_unlock($1, $2)", *lock_key(self.role), timeout=timeout
            )
            await conn.close(timeout=timeout)
        except asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError:
            conn.terminate()

    def _on_terminated(self, _conn: object) -> None:
        self._mark_lost("lock connection terminated")

    def _mark_lost(self, why: str) -> None:
        if not self.lost.is_set():
            log.error("session lock lost: %s", why, extra={"role": self.role.value})
            self.lost.set()

    async def _beat(self, conn: asyncpg.Connection) -> None:
        while not self.lost.is_set():
            await asyncio.sleep(self._heartbeat_s)
            try:
                await conn.fetchval("SELECT 1", timeout=self._heartbeat_s)
            except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError) as exc:
                self._mark_lost(f"heartbeat failed: {exc!r}")

    async def __aenter__(self) -> Self:
        await self.acquire()
        return self

    async def __aexit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        await self.release()


async def run_locked[T](lock: SingletonLock, work: Callable[[], Awaitable[T]]) -> T:
    """Run ``work`` while holding ``lock``, cancelling it and raising `LockLostError` if we lose it.

    ``work`` is a factory rather than an already-created coroutine so nothing (especially Telegram)
    starts before we actually hold the lock. `LockHeldError` bubbles straight out of acquire.
    """
    async with lock:
        task = asyncio.ensure_future(work())
        lost = asyncio.create_task(lock.lost.wait())
        try:
            done, _ = await asyncio.wait({task, lost}, return_when=asyncio.FIRST_COMPLETED)
        except BaseException:  # e.g. Ctrl+C: cancel the work before releasing the lock
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
            raise
        finally:
            lost.cancel()
        if task in done:
            return task.result()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        raise LockLostError(lock.role)
