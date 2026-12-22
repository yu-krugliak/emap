"""Merges duplicate newly inserted events into existing canonical ones within the lookback window.

Wakes up on Postgres ``NOTIFY events_inserted`` (with a periodic poll fallback). Safe across
multiple worker processes because the repository serializes each ``merge_key`` using
``pg_advisory_xact_lock``, preventing duplicate canonical rows or lost updates.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from emap.core.aio import wait_event
from emap.worker.config import MergeConfig
from emap.worker.notify import QueueNotifier
from emap.worker.protocols import LinkedMessageInfo, MergePassResult
from emap.worker.stages.credibility import (
    escalate_trust,
    exponential_saturation,
    independent_source_count,
)

if TYPE_CHECKING:
    from emap.worker.repository import WorkerRepository

log = logging.getLogger(__name__)

_ONE = Decimal("1.000")
_MAX_UNOFFICIAL = 0.999


@dataclass(frozen=True, slots=True)
class MergedEventUpdate:
    """Fields to write back to the canonical event row after merging in a duplicate."""

    trust: Decimal
    started_at: datetime
    last_seen_at: datetime
    expires_at: datetime
    is_expired: bool
    ended_at: datetime | None
    details: dict[str, Any]
    independent_count: int
    merged_events: int


def _dict_or_empty(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _extract_base_trust(row: Mapping[str, Any]) -> float:
    details = _dict_or_empty(row.get("details"))
    merge_meta = _dict_or_empty(details.get("merge"))
    raw = merge_meta.get("base_trust")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    return float(row["trust"])


def _extract_merge_counts(row: Mapping[str, Any], *, had_links: bool) -> tuple[int, int]:
    """Read ``(merged_events, unlinked_events)`` from an event row's details metadata."""
    details = _dict_or_empty(row.get("details"))
    merge_meta = _dict_or_empty(details.get("merge"))
    merged_raw = merge_meta.get("merged_events")
    merged = int(merged_raw) if isinstance(merged_raw, int) and merged_raw >= 1 else 1
    unlinked_raw = merge_meta.get("unlinked_events")
    if isinstance(unlinked_raw, int) and unlinked_raw >= 0:
        unlinked = unlinked_raw
    else:
        unlinked = 0 if had_links else 1
    return merged, unlinked


def _extract_source_trust_factor(details: Mapping[str, Any]) -> float | None:
    factors = details.get("credibility_factors")
    if isinstance(factors, Mapping):
        val = factors.get("source_trust")
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
    return None


def _merge_place_names(
    canonical_details: Mapping[str, Any], incoming_details: Mapping[str, Any]
) -> list[str]:
    names: list[str] = []
    for src in (canonical_details, incoming_details):
        raw = src.get("place_names")
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, str) and item and item not in names:
                    names.append(item)
    return names


def compute_merged_state(
    canonical: Mapping[str, Any],
    incoming: Mapping[str, Any],
    *,
    linked_messages: Sequence[LinkedMessageInfo],
    canonical_had_links: bool,
    incoming_had_links: bool,
    decay_lambda: float,
) -> MergedEventUpdate:
    """Fold an incoming duplicate event into the canonical event and return the new state."""
    canonical_details = _dict_or_empty(canonical.get("details"))
    incoming_details = _dict_or_empty(incoming.get("details"))

    canonical_trust = Decimal(str(canonical["trust"]))
    incoming_trust = Decimal(str(incoming["trust"]))
    any_official = (
        canonical_trust >= _ONE
        or incoming_trust >= _ONE
        or any(msg.is_official for msg in linked_messages)
    )

    canonical_merged, canonical_unlinked = _extract_merge_counts(
        canonical, had_links=canonical_had_links
    )
    incoming_merged, incoming_unlinked = _extract_merge_counts(
        incoming, had_links=incoming_had_links
    )
    merged_events = canonical_merged + incoming_merged
    unlinked_events = canonical_unlinked + incoming_unlinked

    independent_linked = independent_source_count(linked_messages)
    independent_count = max(1, independent_linked + unlinked_events)

    canonical_base = _extract_base_trust(canonical)
    incoming_base = _extract_base_trust(incoming)
    if any_official:
        unofficial_bases = [b for b in (canonical_base, incoming_base) if b < 1.0]
        base_trust = max(unofficial_bases) if unofficial_bases else 1.0
    else:
        base_trust = min(_MAX_UNOFFICIAL, max(canonical_base, incoming_base))

    new_trust = escalate_trust(
        Decimal(str(base_trust)),
        independent_count,
        decay_lambda,
        is_official=any_official,
    )

    started_at = min(canonical["started_at"], incoming["started_at"])
    last_seen_at = max(canonical["last_seen_at"], incoming["last_seen_at"])
    expires_at = max(canonical["expires_at"], incoming["expires_at"])
    is_expired = bool(canonical["is_expired"]) and bool(incoming["is_expired"])
    if is_expired:
        c_end = canonical.get("ended_at") or canonical["expires_at"]
        i_end = incoming.get("ended_at") or incoming["expires_at"]
        ended_at: datetime | None = max(c_end, i_end)
    else:
        ended_at = None

    details = dict(canonical_details)
    place_names = _merge_place_names(canonical_details, incoming_details)
    if place_names or "place_names" in details:
        details["place_names"] = place_names

    if any_official:
        details["credibility_factors"] = {"official_override": 1.0}
    else:
        source_factors = [
            v
            for v in (
                _extract_source_trust_factor(canonical_details),
                _extract_source_trust_factor(incoming_details),
            )
            if v is not None
        ]
        f_source_trust = max(source_factors) if source_factors else base_trust
        details["credibility_factors"] = {
            "source_trust": round(f_source_trust, 4),
            "independent_sources": round(
                exponential_saturation(independent_count, decay_lambda), 4
            ),
            "detail_consistency": 1.0 if independent_count >= 2 else 0.0,
        }

    details["merge"] = {
        "base_trust": round(base_trust, 4),
        "merged_events": merged_events,
        "independent_count": independent_count,
        "unlinked_events": unlinked_events,
        "decay_lambda": decay_lambda,
    }

    return MergedEventUpdate(
        trust=new_trust,
        started_at=started_at,
        last_seen_at=last_seen_at,
        expires_at=expires_at,
        is_expired=is_expired,
        ended_at=ended_at,
        details=details,
        independent_count=independent_count,
        merged_events=merged_events,
    )


class EventMerger:
    """Listens for ``NOTIFY events_inserted`` and merges newly inserted duplicate events."""

    def __init__(
        self,
        repo: WorkerRepository,
        config: MergeConfig | None = None,
        *,
        notifier: QueueNotifier | None = None,
        on_merged: Callable[[int], None] | None = None,
    ) -> None:
        self._repo = repo
        self._cfg = config or MergeConfig()
        self._notifier = notifier
        self._on_merged = on_merged

    @property
    def notifier_connected(self) -> bool:
        return self._notifier.connected if self._notifier is not None else False

    async def merge_once(self) -> MergePassResult:
        """Grab up to ``config.batch_size`` distinct pending merge keys and merge them."""
        keys = await self._repo.list_pending_merge_keys(self._cfg.batch_size)
        total_checked = 0
        total_merged = 0
        for key in keys:
            res = await self._repo.merge_pending_for_key(
                key,
                window_minutes=self._cfg.window_minutes,
                decay_lambda=self._cfg.trust_decay_lambda,
            )
            total_checked += res.checked
            total_merged += res.merged
        if total_merged > 0 and self._on_merged is not None:
            self._on_merged(total_merged)
        return MergePassResult(checked=total_checked, merged=total_merged)

    async def merge_all(self, *, stop: asyncio.Event | None = None) -> MergePassResult:
        """Keep merging pending events until the queue is empty (or ``stop`` is signaled)."""
        total_checked = 0
        total_merged = 0
        while stop is None or not stop.is_set():
            res = await self.merge_once()
            total_checked += res.checked
            total_merged += res.merged
            if res.checked == 0:
                break
        return MergePassResult(checked=total_checked, merged=total_merged)

    async def run(self, stop: asyncio.Event) -> None:
        """
        Watch ``events_inserted`` notifications and merge pending events until ``stop`` is set.
        """
        notifier_task: asyncio.Task[None] | None = None
        if self._notifier is not None:
            notifier_task = asyncio.create_task(self._notifier.run(), name="worker-merge-notifier")
        try:
            while not stop.is_set():
                # Clear before draining so a NOTIFY that lands mid-pass kicks off another round.
                if self._notifier is not None:
                    self._notifier.wakeup.clear()
                try:
                    res = await self.merge_all(stop=stop)
                    if res.merged > 0:
                        log.info(
                            "merged %d duplicate event(s) (checked=%d)",
                            res.merged,
                            res.checked,
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.warning("event merger pass failed: %s", type(exc).__name__)
                    await wait_event(stop, self._cfg.poll_interval_seconds)
                    continue
                if stop.is_set():
                    break
                await self._wait_for_wakeup(stop)
        finally:
            if self._notifier is not None:
                self._notifier.stop()
            if notifier_task is not None:
                notifier_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await notifier_task

    async def _wait_for_wakeup(self, stop: asyncio.Event) -> None:
        timeout_s = self._cfg.poll_interval_seconds
        if self._notifier is None:
            await wait_event(stop, timeout_s)
            return
        wake_task = asyncio.create_task(self._notifier.wakeup.wait())
        stop_task = asyncio.create_task(stop.wait())
        try:
            await asyncio.wait(
                {wake_task, stop_task},
                timeout=timeout_s,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for task in (wake_task, stop_task):
                task.cancel()
            await asyncio.gather(wake_task, stop_task, return_exceptions=True)
