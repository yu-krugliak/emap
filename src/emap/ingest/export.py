"""``emap export``: dump stored posts to JSONL (read-only, no Telegram needed).

Streams rows ordered by ``(published_at, source_id, external_id)``, which is what replay expects.
With ``--anonymise``, source identities are replaced, message IDs are renumbered per source in
order (keeping reply chains intact), and phones, emails, handles, and links are scrubbed from
the text. Still give the output a quick manual look before committing it anywhere.
"""

import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import TextIO, cast

from sqlalchemy import Table, select
from sqlalchemy.ext.asyncio import AsyncEngine

from emap.db.models import Origin, RawMessage, Source
from emap.ingest.jsonl import HeaderRecord, MessageRecord, SourceRecord, write_line

_RAW = cast(Table, RawMessage.__table__)
_SRC = cast(Table, Source.__table__)

_FWD_PEER_BASE = -1_009_000_000_000  # fake marked channel IDs for anonymized forward origins

_SCRUB = [
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "[email]"),
    (re.compile(r"(?:https?://)?(?:t|telegram)\.me/\S+", re.IGNORECASE), "[link]"),
    (re.compile(r"(?<![\w@])@[A-Za-z][A-Za-z0-9_]{3,31}\b"), "@[user]"),
    (re.compile(r"(?<!\w)\+?\d[\d\s\-()]{7,}\d(?!\w)"), "[phone]"),
]


def scrub(text: str) -> str:
    for pattern, placeholder in _SCRUB:
        text = pattern.sub(placeholder, text)
    return text


@dataclass(frozen=True)
class SourceRow:
    id: int
    name: str
    tg_username: str | None
    is_official: bool
    trust: Decimal
    default_region_code: str | None

    @property
    def key(self) -> str:
        return self.tg_username or self.name


class Anonymiser:
    def __init__(self, sources: Sequence[SourceRow], ids: dict[int, list[int]]) -> None:
        self.keys: dict[int, str] = {}
        counters = {True: 0, False: 0}
        for src in sorted(sources, key=lambda s: s.id):
            counters[src.is_official] += 1
            kind = "official" if src.is_official else "community"
            self.keys[src.id] = f"{kind}_{counters[src.is_official]}"
        # Keep original ordering: the nth exported post for a source gets ID n.
        self._ids = {
            sid: {eid: n for n, eid in enumerate(sorted(eids), 1)} for sid, eids in ids.items()
        }
        self._fwd_peers: dict[int, int] = {}
        self._fwd_msgs: dict[tuple[int, int], int] = {}
        self._groups: dict[int, int] = {}

    def source(self, src: SourceRow) -> SourceRecord:
        key = self.keys[src.id]
        return SourceRecord(
            key=key,
            name=key,
            is_official=src.is_official,
            trust=src.trust,
            default_region_code=src.default_region_code,
        )

    def message(self, rec: MessageRecord, source_id: int) -> MessageRecord:
        ids = self._ids[source_id]
        fwd_peer = fwd_msg = None
        if rec.fwd_from_peer_id is not None:
            fwd_peer = self._fwd_peers.setdefault(
                rec.fwd_from_peer_id, _FWD_PEER_BASE - len(self._fwd_peers) - 1
            )
            if rec.fwd_from_msg_id is not None:
                fwd_msg = self._fwd_msgs.setdefault(
                    (rec.fwd_from_peer_id, rec.fwd_from_msg_id), len(self._fwd_msgs) + 1
                )
        group = None
        if rec.grouped_id is not None:
            group = self._groups.setdefault(rec.grouped_id, len(self._groups) + 1)
        reply = None if rec.reply_to_external_id is None else ids.get(rec.reply_to_external_id)
        return rec.model_copy(
            update={
                "source": self.keys[source_id],
                "external_id": ids[rec.external_id],
                "text": scrub(rec.text),
                "reply_to_external_id": reply,
                "fwd_from_peer_id": fwd_peer,
                "fwd_from_msg_id": fwd_msg,
                "grouped_id": group,
            }
        )


class UnknownSourcesError(ValueError):
    def __init__(self, names: Sequence[str]) -> None:
        super().__init__("no such source(s): " + ", ".join(names))


async def _sources(engine: AsyncEngine, wanted: Sequence[str] | None) -> list[SourceRow]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            select(
                _SRC.c.id,
                _SRC.c.name,
                _SRC.c.tg_username,
                _SRC.c.is_official,
                _SRC.c.trust,
                _SRC.c.default_region_code,
            ).order_by(_SRC.c.id)
        )
        found = [SourceRow(**r._mapping) for r in rows]
    if not wanted:
        return found
    want = {w.lower().lstrip("@") for w in wanted}
    picked = [s for s in found if s.name.lower() in want or (s.tg_username or "").lower() in want]
    names = {s.name.lower() for s in picked} | {(s.tg_username or "").lower() for s in picked}
    missing = sorted(w for w in want if w not in names)
    if missing:
        raise UnknownSourcesError(missing)
    return picked


async def export(
    engine: AsyncEngine,
    out: TextIO,
    *,
    since: datetime,
    until: datetime,
    sources: Sequence[str] | None = None,
    origins: Sequence[Origin] | None = None,
    anonymise: bool = False,
) -> int:
    """Write the header followed by all matching posts, returning how many posts were written."""
    picked = await _sources(engine, sources)
    by_id = {s.id: s for s in picked}
    where = (
        _RAW.c.source_id.in_(list(by_id))
        & (_RAW.c.published_at >= since)
        & (_RAW.c.published_at < until)
    )
    if origins:
        where &= _RAW.c.origin.in_([o.value for o in origins])

    anon: Anonymiser | None = None
    if anonymise:
        ids: dict[int, list[int]] = defaultdict(list)
        async with engine.connect() as conn:
            id_rows = await conn.execute(select(_RAW.c.source_id, _RAW.c.external_id).where(where))
            for source_id, external_id in id_rows:
                ids[int(source_id)].append(int(external_id))
        anon = Anonymiser(picked, ids)

    write_line(
        out,
        HeaderRecord(
            sources=[
                anon.source(s)
                if anon
                else SourceRecord(
                    key=s.key,
                    name=s.name,
                    tg_username=s.tg_username,
                    is_official=s.is_official,
                    trust=s.trust,
                    default_region_code=s.default_region_code,
                )
                for s in picked
            ]
        ),
    )

    count = 0
    query = (
        select(
            _RAW.c.source_id,
            _RAW.c.external_id,
            _RAW.c.text,
            _RAW.c.published_at,
            _RAW.c.edited_at,
            _RAW.c.received_at,
            _RAW.c.reply_to_external_id,
            _RAW.c.fwd_from_peer_id,
            _RAW.c.fwd_from_msg_id,
            _RAW.c.grouped_id,
        )
        .where(where)
        .order_by(_RAW.c.published_at, _RAW.c.source_id, _RAW.c.external_id)
    )
    async with engine.connect() as conn:
        result = await conn.stream(query.execution_options(yield_per=500))
        async for row in result:
            sid = int(row.source_id)
            rec = MessageRecord(
                source=by_id[sid].key,
                external_id=row.external_id,
                text=row.text,
                published_at=row.published_at,
                edited_at=row.edited_at,
                received_at=row.received_at,
                reply_to_external_id=row.reply_to_external_id,
                fwd_from_peer_id=row.fwd_from_peer_id,
                fwd_from_msg_id=row.fwd_from_msg_id,
                grouped_id=row.grouped_id,
            )
            write_line(out, anon.message(rec, sid) if anon else rec)
            count += 1
    return count
