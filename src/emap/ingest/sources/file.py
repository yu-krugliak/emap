"""`FileSource`: feeds a JSONL export through the regular writer pipeline (no Telethon needed).

Each record becomes an `Insert` with ``origin = 'replay'``, paced using the gaps between
``published_at`` timestamps divided by ``speed`` (or unpaced when ``speed`` is ``None``).
Timestamps are rebased so the first post lands at "now" unless ``keep_time`` is set. In unpaced
mode we throttle whenever the writer's backlog gets high so huge files don't blow up the queue.
"""

import asyncio
import logging
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta

from emap.db.models import Origin
from emap.ingest.jsonl import MessageRecord
from emap.ingest.schema import RawMessageIn
from emap.ingest.sources.base import IngestSink, Insert, SourceEvents, SourceLookup

log = logging.getLogger(__name__)

_HIGH_WATER = 1000  # back off when unwritten ops exceed this


class FileSource:
    finite = True

    def __init__(
        self,
        records: Iterable[MessageRecord],
        source_ids: Mapping[str, int],
        *,
        speed: float | None,
        keep_time: bool = False,
        backlog: Callable[[], int] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if speed is not None and speed <= 0:
            raise ValueError("speed must be positive")
        self._records = records
        self._ids = source_ids
        self._speed = speed
        self._keep_time = keep_time
        self._backlog = backlog
        self._clock = clock
        self._closed = False
        self.emitted = 0

    async def run(self, sink: IngestSink, sources: SourceLookup, hooks: SourceEvents) -> None:
        loop = asyncio.get_running_loop()
        first_at: datetime | None = None
        wall0 = loop.time()
        now0 = self._clock()
        for rec in self._records:
            if self._closed:
                return
            if first_at is None:
                first_at = rec.published_at
            offset = (rec.published_at - first_at).total_seconds()
            if self._speed is not None:
                offset /= self._speed
                delay = wall0 + offset - loop.time()
                if delay > 0:
                    await asyncio.sleep(delay)
            else:
                while self._backlog is not None and self._backlog() > _HIGH_WATER:  # noqa: ASYNC110 - polling a counter
                    await asyncio.sleep(0.01)
                if self.emitted % 200 == 0:
                    await asyncio.sleep(0)  # yield so the writer task gets a turn
            if self._closed:
                return
            sink.submit(Insert(self._row(rec, now0, offset)))
            self.emitted += 1
        log.info("replay: all %d post(s) submitted", self.emitted)

    def _row(self, rec: MessageRecord, now0: datetime, offset: float) -> RawMessageIn:
        published = rec.published_at
        edited = rec.edited_at
        if not self._keep_time:
            published = now0 + timedelta(seconds=offset)
            if edited is not None:
                edited = published + (edited - rec.published_at) / (self._speed or 1)
        return RawMessageIn(
            source_id=self._ids[rec.source],
            external_id=rec.external_id,
            text=rec.text,
            published_at=published,
            received_at=self._clock(),
            edited_at=edited,
            reply_to_external_id=rec.reply_to_external_id,
            fwd_from_peer_id=rec.fwd_from_peer_id,
            fwd_from_msg_id=rec.fwd_from_msg_id,
            grouped_id=rec.grouped_id,
            origin=Origin.REPLAY,
        )

    async def aclose(self) -> None:
        self._closed = True
