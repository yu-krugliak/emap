"""Event trust scoring: 1.000 for official sources, otherwise a weighted score capped below 1.000.

Forwarded reposts of the same original post only count as one independent source so echo chambers
can't artificially boost trust.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Sequence
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Protocol

from emap.worker.config import CredibilityConfig
from emap.worker.protocols import CredibilityResult, EvidenceItem

_ONE = Decimal("1.000")
_MAX_UNOFFICIAL = 0.999
_QUANT = Decimal("0.001")


class SourceIdentity(Protocol):
    @property
    def raw_message_id(self) -> int: ...

    @property
    def source_id(self) -> int: ...

    @property
    def published_at(self) -> datetime: ...

    @property
    def fwd_from_peer_id(self) -> int | None: ...

    @property
    def fwd_from_msg_id(self) -> int | None: ...


def _dedupe_independent[T: SourceIdentity](items: Sequence[T]) -> list[T]:
    """
    Keep the earliest post per source, ignoring forwards of an original post we've already counted.
    """
    seen_sources: set[int] = set()
    seen_forwards: set[tuple[int, int]] = set()
    unique: list[T] = []

    for item in sorted(items, key=lambda e: (e.published_at, e.raw_message_id)):
        if item.source_id in seen_sources:
            continue
        if item.fwd_from_peer_id is not None and item.fwd_from_msg_id is not None:
            fwd_key = (item.fwd_from_peer_id, item.fwd_from_msg_id)
            if fwd_key in seen_forwards:
                continue
            seen_forwards.add(fwd_key)
        seen_sources.add(item.source_id)
        unique.append(item)
    return unique


def _independent_evidence(items: Sequence[EvidenceItem]) -> list[EvidenceItem]:
    return _dedupe_independent(items)


def independent_source_count(items: Sequence[SourceIdentity]) -> int:
    """
    Count unique independent sources after dropping same-channel repeats and forwarded reposts.
    """
    return len(_dedupe_independent(items))


def exponential_saturation(count: int, decay_lambda: float) -> float:
    """
    Saturation curve in [0, 1): starts at 0 for count <= 1 and climbs quickly around 2-3 sources.
    """
    if count <= 1:
        return 0.0
    return 1.0 - math.exp(-decay_lambda * (count - 1))


def escalate_trust(
    base_trust: Decimal,
    count: int,
    decay_lambda: float,
    *,
    is_official: bool = False,
) -> Decimal:
    """Push trust toward 1.0 as more independent sources agree, capped at 0.999 for unofficial
    events.

    Uses ``T(k) = min(0.999, t0 + (1 - t0) * (1 - exp(-lambda * (k - 1))))``; ``1.000`` is only
    ever handed out when an official source confirms the event.
    """
    if is_official or base_trust >= _ONE:
        return _ONE
    base = min(max(float(base_trust), 0.0), _MAX_UNOFFICIAL)
    factor = exponential_saturation(count, decay_lambda)
    raw = base + (1.0 - base) * factor
    clamped = min(max(raw, 0.0), _MAX_UNOFFICIAL)
    return Decimal(str(clamped)).quantize(_QUANT, rounding=ROUND_HALF_UP)


class CredibilityScorer:
    def __init__(self, config: CredibilityConfig) -> None:
        self._cfg = config

    def score(self, evidence: Sequence[EvidenceItem]) -> CredibilityResult:
        if not evidence:
            return CredibilityResult(
                trust=Decimal("0.000"),
                independent_sources=0,
            )

        independent = _independent_evidence(evidence)
        k = len(independent)

        if any(e.is_official for e in evidence):
            return CredibilityResult(
                trust=_ONE,
                independent_sources=k,
                factors={"official_override": 1.0},
            )

        trusts = [float(e.source_trust) for e in independent]
        f_trust = 0.6 * max(trusts) + 0.4 * (sum(trusts) / len(trusts))

        f_sources = 1.0 - math.exp(-self._cfg.sources_decay_alpha * (k - 1)) if k > 1 else 0.0

        f_consistency = self._consistency(independent)

        f_temporal = self._temporal_proximity(independent)

        f_uncertainty = sum(1 for e in independent if e.uncertainty_detected) / k

        raw = (
            self._cfg.w_source_trust * f_trust
            + self._cfg.w_independent_sources * f_sources
            + self._cfg.w_detail_consistency * f_consistency
            + self._cfg.w_temporal_proximity * f_temporal
            + self._cfg.w_uncertainty_penalty * f_uncertainty
        )
        # Cap below 1.000 so a score of 1.000 unambiguously means an official source.
        clamped = min(max(raw, 0.0), _MAX_UNOFFICIAL)
        trust_dec = Decimal(str(clamped)).quantize(_QUANT, rounding=ROUND_HALF_UP)

        return CredibilityResult(
            trust=trust_dec,
            independent_sources=k,
            factors={
                "source_trust": round(f_trust, 4),
                "independent_sources": round(f_sources, 4),
                "detail_consistency": round(f_consistency, 4),
                "temporal_proximity": round(f_temporal, 4),
                "uncertainty": round(f_uncertainty, 4),
            },
        )

    @staticmethod
    def _consistency(independent: Sequence[EvidenceItem]) -> float:
        if len(independent) < 2:
            return 0.0
        parts: list[float] = []
        threats = [e.threat_subtype for e in independent if e.threat_subtype]
        if len(threats) >= 2:
            top_threat = Counter(threats).most_common(1)[0][1]
            parts.append(top_threat / len(threats))
        oblasts = [e.oblast_code for e in independent if e.oblast_code]
        if len(oblasts) >= 2:
            top_oblast = Counter(oblasts).most_common(1)[0][1]
            parts.append(top_oblast / len(oblasts))
        if not parts:
            return 0.5
        return sum(parts) / len(parts)

    def _temporal_proximity(self, independent: Sequence[EvidenceItem]) -> float:
        if len(independent) < 2:
            return 0.0
        times = sorted(e.published_at for e in independent)
        span_s = max((times[-1] - times[0]).total_seconds(), 0.0)
        avg_gap_s = span_s / (len(times) - 1)
        return math.exp(-avg_gap_s / self._cfg.temporal_tau_seconds)
