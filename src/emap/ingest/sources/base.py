"""Interfaces between message sources and the rest of the listener (no Telethon imports here).

A source (Telegram or a replay file) converts incoming posts into `Op`s and pushes them to an
`IngestSink` (the `Writer`). It checks `SourceLookup` (the `SourceRegistry`) to see which peers
we care about, and notifies `SourceEvents` (the `Backfiller`) on connect/reconnect so missed
posts can be pulled via `HistoryReader`.
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from emap.ingest.schema import RawMessageIn


@dataclass(frozen=True, slots=True)
class Insert:
    """Newly arrived post."""

    msg: RawMessageIn


@dataclass(frozen=True, slots=True)
class Edit:
    """Edited post. Includes the full mapped message so if we don't have it in the DB yet, we can
    insert it.
    """

    msg: RawMessageIn


@dataclass(frozen=True, slots=True)
class Delete:
    """Messages deleted in a channel that has ``allow_deletion`` turned on."""

    source_id: int
    external_ids: tuple[int, ...]


type Op = Insert | Edit | Delete


@dataclass(frozen=True, slots=True)
class SourceRef:
    id: int
    name: str
    # Just for reference (can change over time); backfill falls back to this if a peer isn't cached.
    username: str | None = None
    allow_deletion: bool = False


class IngestSink(Protocol):
    def submit(self, op: Op) -> None:
        """Enqueue an op without blocking (gets called straight from Telethon's update handlers)."""
        ...


class SourceLookup(Protocol):
    def lookup(self, peer_id: int) -> SourceRef | None:
        """Return the active source for a marked peer ID, or None if we don't track that peer."""
        ...


# ---------------------------------------------------------------- history


class RateLimitedError(RuntimeError):
    """Telegram told us to wait longer than Telethon is configured to sleep automatically."""

    def __init__(self, seconds: int) -> None:
        super().__init__(f"Telegram rate limit: retry in {seconds} s")
        self.seconds = seconds


class SourceUnavailableError(RuntimeError):
    """Raised when a single channel can't be read (left, private, unresolvable); other sources keep
    going.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class HistoryPage:
    """A page of historical messages ordered oldest-first.

    ``max_id`` is the highest message ID we *saw*, including service or media-only messages we
    skipped, so the backfill cursor can still advance past them.
    """

    msgs: tuple[RawMessageIn, ...]
    max_id: int


class HistoryReader(Protocol):
    def pages_after(
        self, source: SourceRef, peer_id: int, min_id: int
    ) -> AsyncIterator[HistoryPage]:
        """Yield pages of messages with ID > ``min_id``, oldest first."""
        ...

    def pages_since(
        self, source: SourceRef, peer_id: int, since: datetime
    ) -> AsyncIterator[HistoryPage]:
        """Yield pages of messages published at or after ``since``, oldest first."""
        ...

    async def top_id(self, source: SourceRef, peer_id: int) -> int | None:
        """Return the latest message ID in the channel, or None if the channel is empty."""
        ...


class SourceEvents(Protocol):
    def on_connected(self, history: HistoryReader) -> None:
        """Fired once per `run` when the source is connected and ready for history reads."""
        ...

    def on_reconnected(self) -> None:
        """Fired after a drop and reconnect, since we might've missed updates in between."""
        ...


class NoEvents:
    """No-op `SourceEvents` used for replay and tests."""

    def on_connected(self, history: HistoryReader) -> None:
        pass

    def on_reconnected(self) -> None:
        pass


class MessageSource(Protocol):
    async def run(self, sink: IngestSink, sources: SourceLookup, hooks: SourceEvents) -> None:
        """Stream ops until `aclose` is called or the source dies permanently."""
        ...

    async def aclose(self) -> None:
        """Stop streaming so `run` exits; safe to call multiple times."""
        ...
