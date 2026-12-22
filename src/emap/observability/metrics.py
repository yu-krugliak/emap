"""OpenTelemetry metrics for the listener (safe no-ops until `setup_telemetry` is called).

In Prometheus, dots turn into underscores, units get appended (``listener.ingest.lag`` ->
``listener_ingest_lag_seconds``), counters get ``_total``, and ``{...}`` units are omitted.
Privacy rule: never count non-source chats and never put post text in a label.
"""

from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from opentelemetry import metrics
from opentelemetry.metrics import CallbackOptions, Observation

# Histogram buckets in seconds: tighter around our 2 s target, coarser further out.
LAG_BUCKETS = (0.25, 0.5, 1.0, 2.0, 3.0, 5.0, 10.0, 15.0, 30.0, 60.0, 300.0)
WRITE_BUCKETS = (0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0)
# Messages arriving this soon after a reconnect might be Telethon catching up, not fresh pushes.
AFTER_RECONNECT = timedelta(seconds=60)

_meter = metrics.get_meter("emap.listener")

INGESTED = _meter.create_counter(
    "listener.messages.ingested", unit="{message}", description="New rows stored"
)
SKIPPED = _meter.create_counter(
    "listener.messages.skipped",
    unit="{message}",
    description="Updates not stored: no_text, not_a_message, not_edited, duplicate",
)
QUARANTINED = _meter.create_counter(
    "listener.messages.quarantined", unit="{message}", description="Rows the DB rejected"
)
EDITS = _meter.create_counter("listener.edits", unit="{edit}", description="Edits by result")
DELETES = _meter.create_counter(
    "listener.deletes",
    unit="{message}",
    description="Deleted posts observed from Telegram sources",
)
LAG = _meter.create_histogram(
    "listener.ingest.lag",
    unit="s",
    description="received_at - published_at of live posts",
    explicit_bucket_boundaries_advisory=LAG_BUCKETS,
)
WRITE_DELAY = _meter.create_histogram(
    "listener.write.delay",
    unit="s",
    description="Commit time - received_at of new live rows (batching and DB time)",
    explicit_bucket_boundaries_advisory=WRITE_BUCKETS,
)
BACKFILL_WON = _meter.create_counter(
    "listener.backfill.won",
    unit="{message}",
    description="Live pushes that arrived after backfill had stored the post (late pushes)",
)
BACKFILL_RECOVERED = _meter.create_counter(
    "listener.backfill.recovered", unit="{message}", description="New rows stored by backfill"
)
BACKFILL_RUNS = _meter.create_counter(
    "listener.backfill.runs", unit="{run}", description="Backfill passes per source"
)
BACKFILL_ERRORS = _meter.create_counter(
    "listener.backfill.errors", unit="{error}", description="Backfill passes that failed"
)
FLOOD_WAIT = _meter.create_counter(
    "listener.flood_wait", unit="s", description="Time slept on Telegram FLOOD_WAIT"
)
RECONNECTS = _meter.create_counter(
    "listener.reconnects", unit="{reconnect}", description="Completed Telegram reconnects"
)


def observations(
    value: float | None, attrs: Mapping[str, Any] | None = None
) -> Iterable[Observation]:
    """Wrap a value in a single Observation, or return empty if it's None."""
    return [] if value is None else [Observation(value, attrs)]


# Shared process state

_names: dict[int, str] = {}
_last_published: dict[int, datetime] = {}
_reconnected_at: datetime | None = None
_bound = False


def set_source_names(names: Mapping[int, str]) -> None:
    """Update the source_id -> label map (called by the registry on every reload)."""
    _names.update(names)


def source_label(source_id: int) -> str:
    return _names.get(source_id, str(source_id))


def note_published(source_id: int, at: datetime) -> None:
    prev = _last_published.get(source_id)
    if prev is None or at > prev:
        _last_published[source_id] = at


def note_reconnect(at: datetime | None = None) -> None:
    global _reconnected_at
    _reconnected_at = at or datetime.now(UTC)
    RECONNECTS.add(1)


def record_live(
    source_id: int, published_at: datetime, received_at: datetime, *, new: bool, now: datetime
) -> None:
    """Record ingest lag for a live post, plus write delay if it's a new row."""
    after = _reconnected_at is not None and received_at - _reconnected_at < AFTER_RECONNECT
    attrs = {
        "source": source_label(source_id),
        "stored": "new" if new else "duplicate",
        "after_reconnect": after,
    }
    LAG.record(max((received_at - published_at).total_seconds(), 0.0), attrs)
    if new:
        WRITE_DELAY.record(max((now - received_at).total_seconds(), 0.0))


# State gauges


def bind(
    *,
    backlog: Callable[[], int],
    capacity: int,
    connected: Callable[[], bool | None],
    queue_depth: Callable[[], int | None],
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    """Register the listener's observable gauges (safe to call more than once; only binds once)."""
    global _bound
    if _bound:
        return
    _bound = True

    def up(_: CallbackOptions) -> Iterable[Observation]:
        return observations(1)

    def is_connected(_: CallbackOptions) -> Iterable[Observation]:
        state = connected()
        return observations(None if state is None else int(state))

    def buffer(_: CallbackOptions) -> Iterable[Observation]:
        return observations(backlog())

    def buffer_capacity(_: CallbackOptions) -> Iterable[Observation]:
        return observations(capacity)

    def depth(_: CallbackOptions) -> Iterable[Observation]:
        return observations(queue_depth())

    def age(_: CallbackOptions) -> Iterable[Observation]:
        now = clock()
        return [
            Observation((now - at).total_seconds(), {"source": source_label(sid)})
            for sid, at in _last_published.items()
        ]

    _meter.create_observable_gauge("listener.up", [up], unit="{process}")
    _meter.create_observable_gauge("listener.connected", [is_connected], unit="{state}")
    _meter.create_observable_gauge("listener.buffer.size", [buffer], unit="{op}")
    _meter.create_observable_gauge("listener.buffer.capacity", [buffer_capacity], unit="{op}")
    _meter.create_observable_gauge("raw_messages.queue.depth", [depth], unit="{message}")
    _meter.create_observable_gauge("listener.last_message.age", [age], unit="s")
