"""``emap check``: match configured sources against Telegram and optionally verify saved history.

We grab joined channels in a single pass over the account's dialogs, and only look up the rest
by username one at a time (since Telegram rate-limits username lookups hard). The account never
auto-joins anything. ``--verify-since`` compares each channel's text-bearing message IDs in a
time window against ``raw_messages``; gaps in IDs are fine since Telegram IDs aren't contiguous.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol, cast

from sqlalchemy import Table, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from emap.db.models import RawMessage, Source
from emap.ingest.sources_sync import KIND_TELEGRAM

_SRC = cast(Table, Source.__table__)
_RAW = cast(Table, RawMessage.__table__)

MISSING_SHOWN = 20


# ---------------------------------------------------------------- Telegram port


@dataclass(frozen=True)
class ChannelInfo:
    peer_id: int  # marked ID (-100...) for channels
    title: str
    usernames: tuple[str, ...] = ()  # lowercased; channels can have multiple usernames
    # False means megagroup, basic group, or user (v1 only supports broadcast)
    is_broadcast: bool = True


class FailureReason(StrEnum):
    NOT_FOUND = "not_found"
    PRIVATE = "private"


@dataclass(frozen=True)
class ResolveFailure:
    reason: FailureReason
    detail: str = ""


type Resolution = ChannelInfo | ResolveFailure


class ChannelDirectory(Protocol):
    async def joined_channels(self) -> list[ChannelInfo]:
        """Return every channel and group in the account's dialogs, including archived ones."""
        ...

    async def resolve_username(self, username: str) -> Resolution: ...

    async def text_message_ids(self, peer_id: int, since: datetime, until: datetime) -> set[int]:
        """Return IDs of text-bearing messages posted within ``[since, until]``."""
        ...


# ---------------------------------------------------------------- planning (pure)


@dataclass(frozen=True)
class CheckSource:
    id: int
    name: str
    tg_username: str | None
    tg_peer_id: int | None
    is_active: bool = True


class CheckStatus(StrEnum):
    OK = "ok"
    RESOLVED = "resolved"  # peer ID was null in DB and we're filling it in now
    NOT_JOINED = "not_joined"
    NOT_FOUND = "not_found"
    PRIVATE = "private"
    NOT_A_CHANNEL = "not_a_channel"
    CONFLICT = "conflict"


GOOD = frozenset({CheckStatus.OK, CheckStatus.RESOLVED})


@dataclass(frozen=True)
class CheckLine:
    source: CheckSource
    status: CheckStatus
    peer_id: int | None = None  # peer ID this source resolves to now
    write_peer_id: int | None = None  # populated when we need to backfill a null tg_peer_id in DB
    detail: str = ""
    warnings: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.status in GOOD

    def describe(self) -> str:
        user = f"@{self.source.tg_username}" if self.source.tg_username else "-"
        peer = str(self.peer_id) if self.peer_id is not None else "-"
        text = f"{self.status.value:<14} {self.source.name} ({user}, peer {peer})"
        if self.detail:
            text += f": {self.detail}"
        return "\n".join([text, *(f"{'':<14} warning: {w}" for w in self.warnings)])


@dataclass(frozen=True)
class CheckReport:
    lines: list[CheckLine] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(line.ok for line in self.lines)

    @property
    def writes(self) -> dict[int, int]:
        """Map of source_id to the peer ID we should save."""
        return {
            line.source.id: line.write_peer_id
            for line in self.lines
            if line.write_peer_id is not None
        }


def _index(joined: Iterable[ChannelInfo]) -> tuple[dict[int, ChannelInfo], dict[str, ChannelInfo]]:
    by_peer: dict[int, ChannelInfo] = {}
    by_user: dict[str, ChannelInfo] = {}
    for ch in joined:
        by_peer[ch.peer_id] = ch
        for name in ch.usernames:
            by_user[name.lower()] = ch
    return by_peer, by_user


def usernames_to_resolve(
    sources: Sequence[CheckSource], joined: Iterable[ChannelInfo]
) -> list[str]:
    """Find usernames for active sources we couldn't match from the dialogs list."""
    by_peer, by_user = _index(joined)
    out: list[str] = []
    for s in sources:
        if not s.is_active or s.tg_username is None:
            continue
        if s.tg_peer_id is not None:
            found = by_peer.get(s.tg_peer_id)
        else:
            found = by_user.get(s.tg_username)
        if found is None and s.tg_username not in out:
            out.append(s.tg_username)
    return out


def plan_check(
    sources: Sequence[CheckSource],
    joined: Iterable[ChannelInfo],
    resolved: Mapping[str, Resolution],
) -> CheckReport:
    """Pure planning step that figures out the status for every active source (no I/O).

    Make sure ``sources`` includes *all* Telegram sources, even inactive ones. Inactive rows still
    hold onto their peer IDs under the unique constraint, so a new source can't claim one of them.
    """
    by_peer, by_user = _index(joined)
    owner = {s.tg_peer_id: s for s in sources if s.tg_peer_id is not None}
    lines: list[CheckLine] = []

    for s in sources:
        if not s.is_active:
            continue

        if s.tg_peer_id is not None:
            lines.append(_known_peer(s, s.tg_peer_id, by_peer.get(s.tg_peer_id), resolved))
            continue
        # sync won't create rows like this, though the DB schema allows it
        if s.tg_username is None:
            lines.append(CheckLine(s, CheckStatus.NOT_FOUND, detail="no username or peer id"))
            continue

        ch = by_user.get(s.tg_username)
        joined_now = ch is not None
        if ch is None:
            res = resolved.get(s.tg_username)
            if res is None:
                lines.append(CheckLine(s, CheckStatus.NOT_FOUND, detail="not resolved"))
                continue
            if isinstance(res, ResolveFailure):
                status = (
                    CheckStatus.PRIVATE
                    if res.reason is FailureReason.PRIVATE
                    else CheckStatus.NOT_FOUND
                )
                lines.append(CheckLine(s, status, detail=res.detail))
                continue
            ch = res

        if not ch.is_broadcast:
            lines.append(
                CheckLine(s, CheckStatus.NOT_A_CHANNEL, ch.peer_id, detail="group or user")
            )
            continue
        other = owner.get(ch.peer_id)
        if other is not None and other.id != s.id:
            lines.append(
                CheckLine(
                    s,
                    CheckStatus.CONFLICT,
                    ch.peer_id,
                    detail=f"peer already belongs to source {other.id} ({other.name!r})",
                )
            )
            continue
        # Claim this peer ID now so another source pointing to the same channel flags a conflict.
        owner[ch.peer_id] = s
        if joined_now:
            lines.append(CheckLine(s, CheckStatus.RESOLVED, ch.peer_id, write_peer_id=ch.peer_id))
        else:
            # Peer IDs don't change, so save it now even though the account hasn't joined yet.
            lines.append(
                CheckLine(
                    s,
                    CheckStatus.NOT_JOINED,
                    ch.peer_id,
                    write_peer_id=ch.peer_id,
                    detail="channel exists; join it with the listener account",
                )
            )
    return CheckReport(lines)


def _known_peer(
    s: CheckSource, peer_id: int, ch: ChannelInfo | None, resolved: Mapping[str, Resolution]
) -> CheckLine:
    if ch is not None:
        if not ch.is_broadcast:
            return CheckLine(s, CheckStatus.NOT_A_CHANNEL, ch.peer_id, detail="group or user")
        warnings: tuple[str, ...] = ()
        if s.tg_username is not None and s.tg_username not in ch.usernames:
            now = ", ".join(f"@{u}" for u in ch.usernames) or "no public username"
            warnings = (f"username changed: Telegram has {now}; update config/sources.yaml",)
        return CheckLine(s, CheckStatus.OK, ch.peer_id, warnings=warnings)

    # Not in dialogs, so check the resolved username (if we have one) for more context.
    res = resolved.get(s.tg_username) if s.tg_username is not None else None
    if isinstance(res, ChannelInfo) and res.peer_id != peer_id:
        return CheckLine(
            s,
            CheckStatus.CONFLICT,
            peer_id,
            detail=f"@{s.tg_username} now points to peer {res.peer_id}, DB has {peer_id}",
        )
    detail = "not in the account's dialogs; join it with the listener account"
    if isinstance(res, ResolveFailure):
        detail += f" (@{s.tg_username}: {res.reason.value})"
    return CheckLine(s, CheckStatus.NOT_JOINED, peer_id, detail=detail)


# ---------------------------------------------------------------- verify (pure)


@dataclass(frozen=True)
class VerifyResult:
    source: CheckSource
    telegram: int
    stored: int
    missing: list[int]  # on Telegram, missing from our DB (missed posts)
    extra: list[int]  # in our DB, gone from Telegram (probably deleted in the channel)

    @property
    def ok(self) -> bool:
        return not self.missing

    def describe(self) -> str:
        text = (
            f"{'ok' if self.ok else 'MISSING':<14} {self.source.name}: telegram {self.telegram}, "
            f"stored {self.stored}, missing {len(self.missing)}, extra {len(self.extra)}"
        )
        if self.missing:
            shown = ", ".join(map(str, self.missing[:MISSING_SHOWN]))
            more = " …" if len(self.missing) > MISSING_SHOWN else ""
            text += f"\n{'':<14} missing ids: {shown}{more}"
        return text


_UNITS = {"m": "minutes", "h": "hours", "d": "days"}


def parse_when(value: str, now: datetime) -> datetime:
    """Parse a relative offset like ``30m``, ``2h``, ``1d`` before ``now``, or an ISO 8601
    timestamp.

    Naive timestamps are treated as local time, and the returned datetime is always tz-aware.
    """
    value = value.strip()
    unit = _UNITS.get(value[-1:].lower())
    if unit is not None and value[:-1].isdigit():
        return now - timedelta(**{unit: int(value[:-1])})
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        msg = f"not a time: {value!r} (use e.g. 30m, 2h, 1d or 2026-11-28T14:00)"
        raise ValueError(msg) from None
    return parsed if parsed.tzinfo is not None else parsed.astimezone()


def diff_ids(source: CheckSource, tg_ids: set[int], db_ids: set[int]) -> VerifyResult:
    return VerifyResult(
        source=source,
        telegram=len(tg_ids),
        stored=len(db_ids),
        missing=sorted(tg_ids - db_ids),
        extra=sorted(db_ids - tg_ids),
    )


# ---------------------------------------------------------------- DB side


async def load_sources(engine: AsyncEngine) -> list[CheckSource]:
    """Load every Telegram source, including inactive ones (needed by `plan_check`)."""
    async with engine.connect() as conn:
        rows = await conn.execute(
            select(_SRC.c.id, _SRC.c.name, _SRC.c.tg_username, _SRC.c.tg_peer_id, _SRC.c.is_active)
            .where(_SRC.c.kind == KIND_TELEGRAM)
            .order_by(_SRC.c.id)
        )
        return [CheckSource(**row._asdict()) for row in rows]


async def write_peer_ids(engine: AsyncEngine, writes: Mapping[int, int]) -> int:
    """Fill in null ``tg_peer_id`` values in a single transaction and return the updated row count.

    The ``IS NULL`` check makes sure we don't clobber a peer ID that another check or sync just
    wrote. Doing it all in one transaction lets Postgres coalesce the duplicate ``sources_changed``
    notifications into a single one.
    """
    if not writes:
        return 0
    changed = 0
    async with engine.begin() as conn:
        for source_id, peer_id in writes.items():
            result = await conn.execute(
                update(_SRC)
                .where((_SRC.c.id == source_id) & _SRC.c.tg_peer_id.is_(None))
                .values(tg_peer_id=peer_id)
            )
            changed += result.rowcount
    return changed


async def stored_ids(
    engine: AsyncEngine, source_id: int, since: datetime, until: datetime
) -> set[int]:
    async with engine.connect() as conn:
        rows = await conn.scalars(
            select(_RAW.c.external_id).where(
                (_RAW.c.source_id == source_id)
                & (_RAW.c.published_at >= since)
                & (_RAW.c.published_at <= until)
            )
        )
        return {int(r) for r in rows}


# ---------------------------------------------------------------- orchestration


async def run_check(
    engine: AsyncEngine, directory: ChannelDirectory, *, dry_run: bool = False
) -> tuple[CheckReport, int]:
    """Run the check and return ``(report, written_count)`` (always 0 on a dry run)."""
    sources = await load_sources(engine)
    joined = await directory.joined_channels()
    resolved: dict[str, Resolution] = {}
    # Look up sequentially because Telegram rate-limits username resolution pretty aggressively.
    for username in usernames_to_resolve(sources, joined):
        resolved[username] = await directory.resolve_username(username)
    report = plan_check(sources, joined, resolved)
    written = 0 if dry_run else await write_peer_ids(engine, report.writes)
    return report, written


async def run_verify(
    engine: AsyncEngine,
    directory: ChannelDirectory,
    report: CheckReport,
    since: datetime,
    until: datetime,
) -> list[VerifyResult]:
    """Verify stored history for each joined source from the check report, one channel at a time."""
    results: list[VerifyResult] = []
    for line in report.lines:
        if not line.ok or line.peer_id is None:
            continue
        tg = await directory.text_message_ids(line.peer_id, since, until)
        db = await stored_ids(engine, line.source.id, since, until)
        results.append(diff_ids(line.source, tg, db))
    return results
