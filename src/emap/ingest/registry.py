"""In-memory map of active sources by peer ID, live-reloaded without restarting.

We swap the whole immutable mapping on every reload so reads don't need locking. Reloads get
triggered by ``NOTIFY sources_changed`` (debounced since CLI commands fire bursts) plus a slow
fallback timer in case the LISTEN connection silently dies.
"""

import asyncio
import contextlib
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import cast

import asyncpg
from sqlalchemy import Table, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine

from emap.db.models import Source
from emap.ingest.sources.base import SourceRef
from emap.ingest.sources_sync import KIND_TELEGRAM
from emap.observability import metrics

log = logging.getLogger(__name__)

_SRC = cast(Table, Source.__table__)
CHANNEL = "sources_changed"
_MAX_BACKOFF_S = 30.0

type PeerMap = Mapping[int, SourceRef]
type AddedHook = Callable[[Sequence[tuple[int, SourceRef]]], None]


@dataclass(frozen=True)
class RegistryDiff:
    added: list[tuple[int, SourceRef]]
    removed: list[tuple[int, SourceRef]]
    changed: list[tuple[int, SourceRef]]  # same peer ID, but updated row/metadata

    @property
    def is_empty(self) -> bool:
        return not (self.added or self.removed or self.changed)

    def describe(self) -> str:
        parts = []
        for label, items in (
            ("added", self.added),
            ("removed", self.removed),
            ("changed", self.changed),
        ):
            if items:
                parts.append(
                    f"{label}: " + ", ".join(f"{ref.name} ({peer})" for peer, ref in items)
                )
        return "; ".join(parts) or "no change"


def diff(old: PeerMap, new: PeerMap) -> RegistryDiff:
    return RegistryDiff(
        added=[(p, r) for p, r in new.items() if p not in old],
        removed=[(p, r) for p, r in old.items() if p not in new],
        changed=[(p, r) for p, r in new.items() if p in old and old[p] != r],
    )


async def load_active(engine: AsyncEngine) -> tuple[dict[int, SourceRef], list[str]]:
    """Fetch active Telegram sources that have a peer ID, plus names of any still missing one."""
    async with engine.connect() as conn:
        rows = await conn.execute(
            select(
                _SRC.c.id,
                _SRC.c.name,
                _SRC.c.tg_username,
                _SRC.c.tg_peer_id,
                _SRC.c.allow_deletion,
            )
            .where((_SRC.c.kind == KIND_TELEGRAM) & _SRC.c.is_active)
            .order_by(_SRC.c.id)
        )
        peers: dict[int, SourceRef] = {}
        unresolved: list[str] = []
        for row in rows:
            if row.tg_peer_id is None:
                unresolved.append(row.name)
            else:
                peers[int(row.tg_peer_id)] = SourceRef(
                    id=int(row.id),
                    name=row.name,
                    username=row.tg_username,
                    allow_deletion=bool(row.allow_deletion),
                )
    return peers, unresolved


class SourceRegistry:
    def __init__(
        self,
        engine: AsyncEngine,
        dsn: str,
        *,
        reload_s: float,
        debounce_s: float = 1.0,
        on_added: AddedHook | None = None,
    ) -> None:
        self._engine = engine
        self._dsn = dsn
        self._reload_s = reload_s
        self._debounce_s = debounce_s
        self._on_added = on_added
        self._peers: PeerMap = MappingProxyType({})
        self._unresolved: list[str] = []
        self._loaded = False
        self._dirty = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []

    # ------------------------------------------------------------ read path (handlers)

    def lookup(self, peer_id: int) -> SourceRef | None:
        return self._peers.get(peer_id)

    @property
    def peers(self) -> PeerMap:
        return self._peers

    # ------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        """
        Do the initial load (let failures bubble up so we don't run blind), then watch for updates.
        """
        await self.reload()
        self._tasks = [
            asyncio.create_task(self._listen_loop(), name="registry-listen"),
            asyncio.create_task(self._reload_loop(), name="registry-reload"),
        ]

    async def aclose(self) -> None:
        tasks, self._tasks = self._tasks, []
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def reload(self) -> RegistryDiff:
        peers, unresolved = await load_active(self._engine)
        change = diff(self._peers, peers)
        first = not self._loaded
        self._peers = MappingProxyType(peers)
        self._loaded = True
        metrics.set_source_names({r.id: r.username or r.name for r in peers.values()})
        if first:
            log.info(
                "listening to %d source(s): %s",
                len(peers),
                ", ".join(r.name for r in peers.values()) or "none",
            )
        elif not change.is_empty:
            log.info("sources reloaded: %s", change.describe())
        if unresolved and unresolved != self._unresolved:
            log.warning(
                "active source(s) without a peer id are ignored, run `emap check`: %s",
                ", ".join(unresolved),
            )
        self._unresolved = unresolved
        if change.added and not first and self._on_added is not None:
            self._on_added(change.added)
        return change

    # ------------------------------------------------------------ background

    def _on_notify(self, _conn: object, _pid: object, _channel: object, _payload: object) -> None:
        self._dirty.set()

    async def _listen_loop(self) -> None:
        backoff = 1.0
        while True:
            try:
                conn = await asyncpg.connect(self._dsn, timeout=10)
            except (OSError, asyncpg.PostgresError, TimeoutError) as exc:
                log.warning("cannot LISTEN %s (%r); retry in %.0f s", CHANNEL, exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, _MAX_BACKOFF_S)
                continue
            backoff = 1.0
            closed = asyncio.Event()
            conn.add_termination_listener(lambda _c, ev=closed: ev.set())
            try:
                await conn.add_listener(CHANNEL, self._on_notify)
                self._dirty.set()  # we might've missed NOTIFYs while disconnected
                await closed.wait()
                log.warning("LISTEN %s connection lost; reconnecting", CHANNEL)
            except (OSError, asyncpg.PostgresError) as exc:
                log.warning("LISTEN %s failed: %r", CHANNEL, exc)
            finally:
                if not conn.is_closed():
                    with contextlib.suppress(OSError, asyncpg.PostgresError):
                        await conn.close()

    async def _reload_loop(self) -> None:
        while True:
            try:
                async with asyncio.timeout(self._reload_s):
                    await self._dirty.wait()
                # wait briefly for any burst of updates to settle
                await asyncio.sleep(self._debounce_s)
            except TimeoutError:
                pass  # fallback periodic poll
            self._dirty.clear()
            try:
                await self.reload()
            except (OSError, SQLAlchemyError) as exc:
                log.warning("sources reload failed, keeping the current list: %r", exc)
