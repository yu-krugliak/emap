"""Syncs `config/sources.yaml` (our source of truth) into the `sources` table.

Specs match existing rows by ``tg_peer_id`` if both have one, falling back to ``tg_username``.
Omitting a peer ID or username in YAML never wipes out a value already in the DB (since
``check`` writes peer IDs back). Sources dropped from the file get deactivated rather than
deleted because ``raw_messages`` has foreign keys pointing to them.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Self, cast

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import Table, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from emap.db.models import Source

_SRC = cast(Table, Source.__table__)

KIND_TELEGRAM = "telegram"

# Telegram usernames are 5-32 chars (letters, digits, underscores) and must start with a letter.
USERNAME_PATTERN = r"^[a-z][a-z0-9_]{4,31}$"

# Fields managed by the YAML spec (also controls display order in the sync diff).
SYNCED_FIELDS = (
    "name",
    "tg_username",
    "tg_peer_id",
    "is_official",
    "trust",
    "default_region_code",
    "description",
    "is_active",
    "allow_deletion",
)
# Don't wipe these identity fields in the DB if they're omitted/null in YAML.
_KEEP_WHEN_NULL = frozenset({"tg_username", "tg_peer_id"})


class SyncError(ValueError):
    """Raised when the YAML and DB conflict in a way sync shouldn't guess how to fix."""


class SourceSpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    tg_username: str | None = Field(default=None, pattern=USERNAME_PATTERN)
    tg_peer_id: int | None = None
    is_official: bool
    trust: Decimal = Field(ge=0, le=1, max_digits=3, decimal_places=2)
    default_region_code: str | None = Field(default=None, min_length=1)
    description: str | None = Field(default=None, min_length=1)
    is_active: bool = True
    allow_deletion: bool = False

    @field_validator("tg_username", mode="before")
    @classmethod
    def _normalise_username(cls, value: object) -> object:
        # Telegram usernames aren't case-sensitive, and people often write them with a leading "@".
        if isinstance(value, str):
            return value.strip().removeprefix("@").lower()
        return value

    @field_validator("trust", mode="before")
    @classmethod
    def _float_to_decimal(cls, value: object) -> object:
        # YAML parses 0.8 as float; convert via str so we get Decimal("0.8") instead of float noise.
        return str(value) if isinstance(value, float) else value

    @model_validator(mode="after")
    def _has_identity(self) -> Self:
        if self.tg_username is None and self.tg_peer_id is None:
            raise ValueError("a source needs tg_username, tg_peer_id or both")
        return self


class SourcesFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sources: list[SourceSpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def _no_duplicates(self) -> Self:
        for attr in ("tg_username", "tg_peer_id"):
            seen: set[object] = set()
            for spec in self.sources:
                value = getattr(spec, attr)
                if value is None:
                    continue
                if value in seen:
                    raise ValueError(f"duplicate {attr} in sources file: {value}")
                seen.add(value)
        return self


def load_sources_file(path: Path) -> list[SourceSpec]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return SourcesFile.model_validate(raw).sources


@dataclass(frozen=True)
class ExistingSource:
    id: int
    name: str
    tg_username: str | None
    tg_peer_id: int | None
    is_official: bool
    trust: Decimal
    default_region_code: str | None
    is_active: bool
    description: str | None = None
    allow_deletion: bool = False


@dataclass(frozen=True)
class SourceUpdate:
    existing: ExistingSource
    changes: dict[str, Any]

    @property
    def reactivates(self) -> bool:
        return self.changes.get("is_active") is True


@dataclass(frozen=True)
class SyncPlan:
    inserts: list[SourceSpec] = field(default_factory=list)
    updates: list[SourceUpdate] = field(default_factory=list)
    deactivations: list[ExistingSource] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return not (self.inserts or self.updates or self.deactivations)

    def describe(self) -> list[str]:
        lines = [f"+ insert      {_label(s.name, s.tg_username)}" for s in self.inserts]
        for upd in self.updates:
            diff = ", ".join(
                f"{k}: {getattr(upd.existing, k)!r} -> {v!r}" for k, v in upd.changes.items()
            )
            verb = "reactivate" if upd.reactivates else "update    "
            lines.append(f"~ {verb}  {_label(upd.existing.name, upd.existing.tg_username)}: {diff}")
        lines += [f"- deactivate  {_label(e.name, e.tg_username)}" for e in self.deactivations]
        return lines or ["no changes"]


def _label(name: str, username: str | None) -> str:
    return f"{name} (@{username})" if username else name


def plan_sync(specs: Sequence[SourceSpec], existing: Iterable[ExistingSource]) -> SyncPlan:
    """
    Compute the sync diff without touching the DB so all the matching rules stay easy to unit-test.
    """
    existing = list(existing)
    by_peer = {e.tg_peer_id: e for e in existing if e.tg_peer_id is not None}
    by_user = {e.tg_username.lower(): e for e in existing if e.tg_username}

    plan = SyncPlan()
    matched: dict[int, SourceSpec] = {}
    for spec in specs:
        match = by_peer.get(spec.tg_peer_id) if spec.tg_peer_id is not None else None
        if match is None and spec.tg_username is not None:
            match = by_user.get(spec.tg_username)
            if (
                match is not None
                and spec.tg_peer_id is not None
                and match.tg_peer_id is not None
                and match.tg_peer_id != spec.tg_peer_id
            ):
                raise SyncError(
                    f"@{spec.tg_username}: file says peer {spec.tg_peer_id}, "
                    f"DB has {match.tg_peer_id}. Fix the file or the DB row by hand."
                )
        if match is None:
            plan.inserts.append(spec)
            continue
        if match.id in matched:
            raise SyncError(
                f"sources {matched[match.id].name!r} and {spec.name!r} both match DB row "
                f"{match.id} ({match.name!r})"
            )
        matched[match.id] = spec

        changes: dict[str, Any] = {}
        for attr in SYNCED_FIELDS:
            new = getattr(spec, attr)
            if new is None and attr in _KEEP_WHEN_NULL:
                continue
            if new != getattr(match, attr):
                changes[attr] = new
        if changes:
            plan.updates.append(SourceUpdate(match, changes))

    plan.deactivations.extend(e for e in existing if e.id not in matched and e.is_active)
    return plan


async def _load_existing(conn: AsyncConnection) -> list[ExistingSource]:
    cols = [_SRC.c.id, *(_SRC.c[name] for name in SYNCED_FIELDS)]
    rows = await conn.execute(
        select(*cols).where(_SRC.c.kind == KIND_TELEGRAM).order_by(_SRC.c.id).with_for_update()
    )
    return [ExistingSource(**row._asdict()) for row in rows]


async def _apply(conn: AsyncConnection, plan: SyncPlan) -> None:
    if plan.inserts:
        await conn.execute(
            insert(_SRC),
            [{"kind": KIND_TELEGRAM, **spec.model_dump()} for spec in plan.inserts],
        )
    for upd in plan.updates:
        await conn.execute(update(_SRC).where(_SRC.c.id == upd.existing.id).values(**upd.changes))
    if plan.deactivations:
        await conn.execute(
            update(_SRC)
            .where(_SRC.c.id.in_([e.id for e in plan.deactivations]))
            .values(is_active=False)
        )


async def sync_sources(
    engine: AsyncEngine, specs: Sequence[SourceSpec], *, dry_run: bool = False
) -> SyncPlan:
    """Plan and apply source changes in one transaction (rolls back on ``dry_run``)."""
    async with engine.connect() as conn, conn.begin() as tx:
        plan = plan_sync(specs, await _load_existing(conn))
        if dry_run or plan.is_empty:
            await tx.rollback()
        else:
            await _apply(conn, plan)
    return plan
