"""Fetches a message's source info, reply chain, and recent analyses from the same channel."""

from __future__ import annotations

from emap.worker.config import ContextConfig
from emap.worker.protocols import ClaimedMessage, MessageContext
from emap.worker.repository import WorkerRepository


class MissingSourceError(RuntimeError):
    """Raised when a raw message points to a source_id that's missing from the DB."""


class ContextLoader:
    def __init__(self, repo: WorkerRepository, config: ContextConfig) -> None:
        self._repo = repo
        self._cfg = config

    async def load(self, msg: ClaimedMessage) -> MessageContext:
        source = await self._repo.load_source_info(msg.source_id)
        if source is None:
            raise MissingSourceError(
                f"source_id={msg.source_id} not found for raw_message {msg.id}"
            )

        reply_chain = await self._repo.load_reply_chain(
            msg.source_id,
            msg.reply_to_external_id,
            max_depth=self._cfg.reply_max_depth,
        )
        recent_items = await self._repo.load_recent_analyses(
            msg.source_id,
            msg.id,
            msg.published_at,
            window_minutes=self._cfg.recent_window_minutes,
            limit=self._cfg.recent_limit,
        )
        return MessageContext(
            source=source,
            reply_chain=tuple(reply_chain),
            recent_items=tuple(recent_items),
        )
