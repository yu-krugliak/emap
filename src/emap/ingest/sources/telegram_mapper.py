"""Maps a Telethon ``Message`` into `RawMessageIn` using an explicit field whitelist.

Nothing outside the fields below gets copied. Author info never leaves this module: we ignore
``post_author`` (channel signatures), ``from_id``, user forward origins, and hidden forward
names (``fwd_from.from_name``).
"""

from datetime import datetime
from enum import StrEnum
from typing import Any

from telethon import utils
from telethon.tl import types

from emap.db.models import Origin
from emap.ingest.schema import RawMessageIn


def has_text(message: Any) -> bool:
    """Return True if the message has non-blank text/caption (service messages always return False).

    Used by both ``check --verify-since`` and `to_raw` so they agree on which messages count.
    """
    if not isinstance(message, types.Message):
        return False
    text = message.message
    return isinstance(text, str) and bool(text.replace("\x00", "").strip())


class SkipReason(StrEnum):
    """Reason an incoming Telegram update wasn't converted into a row."""

    NOT_A_MESSAGE = "not_a_message"  # service message or something unexpected
    NO_TEXT = "no_text"  # media-only or whitespace-only


def peer_of(message: Any) -> int | None:
    """Return the marked peer ID (``-100...`` for channels) of the message's chat."""
    peer = getattr(message, "peer_id", None)
    if peer is None:
        return None
    return int(utils.get_peer_id(peer))


def _reply_to(message: types.Message, own_peer: int) -> int | None:
    # Keep same-channel replies for worker context, but drop cross-chat replies.
    header = message.reply_to
    if not isinstance(header, types.MessageReplyHeader) or header.reply_to_msg_id is None:
        return None
    other = header.reply_to_peer_id
    if other is not None and utils.get_peer_id(other) != own_peer:
        return None
    return int(header.reply_to_msg_id)


def _forward(message: types.Message) -> tuple[int | None, int | None]:
    # Only keep channel forwards; user forwards are personal data and hidden ones have no ID.
    header = message.fwd_from
    if not isinstance(header, types.MessageFwdHeader):
        return None, None
    if not isinstance(header.from_id, types.PeerChannel):
        return None, None
    post = header.channel_post
    return int(utils.get_peer_id(header.from_id)), None if post is None else int(post)


def to_raw(
    message: Any, *, source_id: int, received_at: datetime, origin: Origin
) -> RawMessageIn | SkipReason:
    if not isinstance(message, types.Message) or message.date is None:
        return SkipReason.NOT_A_MESSAGE
    if not has_text(message):
        return SkipReason.NO_TEXT
    own_peer = peer_of(message)
    if own_peer is None:
        return SkipReason.NOT_A_MESSAGE
    fwd_peer, fwd_msg = _forward(message)
    return RawMessageIn(
        source_id=source_id,
        external_id=int(message.id),
        text=message.message,
        published_at=message.date,
        received_at=received_at,
        edited_at=message.edit_date,
        reply_to_external_id=_reply_to(message, own_peer),
        fwd_from_peer_id=fwd_peer,
        fwd_from_msg_id=fwd_msg,
        grouped_id=None if message.grouped_id is None else int(message.grouped_id),
        origin=origin,
    )
