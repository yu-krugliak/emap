"""Telethon 1.x integration: client setup, interactive login, the ``check`` directory, and the live
source.

Only this module and `telegram_mapper` are allowed to import ``telethon``.
"""

import asyncio
import contextlib
import getpass
import logging
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from telethon import TelegramClient, errors, events, utils
from telethon.tl import types

from emap import __version__
from emap.core.settings import SessionRole, TelegramSettings
from emap.db.models import Origin
from emap.ingest.check import ChannelInfo, FailureReason, Resolution, ResolveFailure
from emap.ingest.connection import ConnectionMonitor
from emap.ingest.schema import RawMessageIn
from emap.ingest.sources.base import (
    Delete,
    Edit,
    HistoryPage,
    IngestSink,
    Insert,
    RateLimitedError,
    SourceEvents,
    SourceLookup,
    SourceRef,
    SourceUnavailableError,
)
from emap.ingest.sources.telegram_mapper import SkipReason, has_text, peer_of, to_raw
from emap.observability import metrics

log = logging.getLogger(__name__)


class TelegramRateLimitedError(RateLimitedError):
    """FloodWait exceeded ``flood_sleep_threshold``, so Telethon didn't sleep through it for us."""


def _login_hint(role: SessionRole) -> str:
    """Return the `emap login` flag needed for ``role``'s session."""
    return "" if role is SessionRole.LISTENER else f" --session {role.value}"


class NotLoggedInError(RuntimeError):
    def __init__(self, role: SessionRole) -> None:
        super().__init__(
            f"the {role.value!r} session is not logged in; run `emap login{_login_hint(role)}`"
        )


class SessionInvalidError(RuntimeError):
    """Telegram rejected the session auth key (logged out or AUTH_KEY_DUPLICATED)."""

    def __init__(self, role: SessionRole, cause: BaseException) -> None:
        super().__init__(
            f"Telegram revoked the {role.value!r} session ({type(cause).__name__}); "
            f"run `emap login{_login_hint(role)}` again"
        )


@contextmanager
def _raise_rate_limited(cls: type[RateLimitedError]) -> Iterator[None]:
    """Translate any FloodWait that Telethon didn't auto-sleep into ``cls``."""
    try:
        yield
    except errors.FloodWaitError as exc:
        raise cls(exc.seconds) from exc


# Auth-key errors raised by the transport or RPC layer. We never re-prompt here since
# non-interactive processes should just fail and let an operator re-run `emap login`.
_REVOKED = (
    errors.AuthKeyNotFound,
    errors.AuthKeyUnregisteredError,
    errors.AuthKeyDuplicatedError,
    errors.SessionRevokedError,
)


class ListenerClient(TelegramClient):  # type: ignore[misc]  # telethon is untyped
    """`TelegramClient` subclass that fires a callback after automatic reconnects finish.

    Telethon 1.x doesn't emit a "reconnected" event and leaves ``is_connected()`` True while
    reconnecting. We hook into its private ``_handle_auto_reconnect`` method instead, and keep
    a unit test around to catch if a Telethon upgrade ever breaks it.
    """

    on_reconnected: Callable[[], None] | None = None

    async def _handle_auto_reconnect(self) -> None:
        await super()._handle_auto_reconnect()
        log.warning("telegram connection re-established; missed posts will be backfilled")
        metrics.note_reconnect()
        if self.on_reconnected is not None:
            self.on_reconnected()


def transport_connected(client: TelegramClient) -> bool:
    """Check whether the underlying socket is actually up (reaches into Telethon internals)."""
    return bool(client._sender._transport_connected())


def make_client(
    tg: TelegramSettings,
    role: SessionRole,
    *,
    flood_sleep_threshold: int,
    receive_updates: bool,
    sequential_updates: bool = False,
    client_cls: type[TelegramClient] = TelegramClient,
) -> TelegramClient:
    return client_cls(
        str(tg.session_path(role)),
        tg.api_id,
        tg.api_hash.get_secret_value(),
        flood_sleep_threshold=flood_sleep_threshold,
        receive_updates=receive_updates,
        sequential_updates=sequential_updates,
        # Keep retrying forever, spacing attempts by timeout + retry_delay.
        auto_reconnect=True,
        connection_retries=tg.connection_retries,
        retry_delay=tg.retry_delay,
        timeout=tg.timeout,
        # Shows up in Telegram -> Settings -> Devices so it's obvious which session is which.
        device_model=f"emap-{role.value}",
        app_version=__version__,
    )


def _restrict_permissions(path: Path) -> None:
    # Session files are full account credentials. Only chmod on POSIX since Windows inherits
    # the user profile ACL.
    if os.name == "posix":
        for p in (path, path.with_name(path.name + "-journal")):
            if p.exists():
                p.chmod(0o600)


class LoginResult(StrEnum):
    ALREADY = "already logged in"
    LOGGED_IN = "logged in"


async def login(
    tg: TelegramSettings, role: SessionRole, *, flood_sleep_threshold: int
) -> LoginResult:
    """Interactive login flow (phone, code, 2FA). Caller must hold the session lock."""
    path = tg.session_path(role)
    path.parent.mkdir(parents=True, exist_ok=True)
    client = make_client(
        tg, role, flood_sleep_threshold=flood_sleep_threshold, receive_updates=False
    )
    await client.connect()
    try:
        if await client.is_user_authorized():
            return LoginResult.ALREADY
        await client.start(
            phone=tg.phone or (lambda: input("Phone number (international format): ")),
            code_callback=lambda: input("Login code from Telegram: "),
            password=lambda: getpass.getpass("2FA password: "),
        )
    finally:
        await client.disconnect()
        _restrict_permissions(path)
    return LoginResult.LOGGED_IN


def _usernames(entity: Any) -> tuple[str, ...]:
    names: list[str] = []
    if isinstance(getattr(entity, "username", None), str):
        names.append(entity.username.lower())
    for extra in getattr(entity, "usernames", None) or []:
        if extra.active and extra.username.lower() not in names:
            names.append(extra.username.lower())
    return tuple(names)


def _channel_info(entity: Any) -> ChannelInfo:
    title = getattr(entity, "title", None) or "(user)"
    return ChannelInfo(
        peer_id=int(utils.get_peer_id(entity)),
        title=str(title),
        usernames=_usernames(entity),
        is_broadcast=isinstance(entity, types.Channel) and bool(entity.broadcast),
    )


class TelethonDirectory:
    """`emap.ingest.check.ChannelDirectory` implementation backed by a logged-in Telethon client."""

    def __init__(self, client: TelegramClient) -> None:
        self._client = client

    async def joined_channels(self) -> list[ChannelInfo]:
        out: list[ChannelInfo] = []
        with _raise_rate_limited(TelegramRateLimitedError):
            async for dialog in self._client.iter_dialogs():  # includes archived dialogs by default
                if isinstance(dialog.entity, types.Channel | types.Chat):
                    out.append(_channel_info(dialog.entity))
        return out

    async def resolve_username(self, username: str) -> Resolution:
        try:
            with _raise_rate_limited(TelegramRateLimitedError):
                entity = await self._client.get_entity(username)
        except (errors.ChannelPrivateError, errors.ChannelInvalidError) as exc:
            return ResolveFailure(FailureReason.PRIVATE, type(exc).__name__)
        except (errors.UsernameNotOccupiedError, errors.UsernameInvalidError, ValueError) as exc:
            return ResolveFailure(FailureReason.NOT_FOUND, type(exc).__name__)
        return _channel_info(entity)

    async def text_message_ids(self, peer_id: int, since: datetime, until: datetime) -> set[int]:
        ids: set[int] = set()
        with _raise_rate_limited(TelegramRateLimitedError):
            entity = await self._client.get_input_entity(peer_id)
            # offset_date is exclusive and Telegram timestamps have 1s resolution, so back up
            # a second and filter exact bounds in Python.
            async for msg in self._client.iter_messages(
                entity, offset_date=since - timedelta(seconds=1), reverse=True
            ):
                if msg.date > until:
                    break
                if msg.date >= since and has_text(msg):
                    ids.add(int(msg.id))
        return ids


@asynccontextmanager
async def open_directory(
    tg: TelegramSettings, role: SessionRole, *, flood_sleep_threshold: int
) -> AsyncIterator[TelethonDirectory]:
    """Open a directory using an existing session without prompting. Caller must hold the lock."""
    if not tg.session_path(role).exists():
        raise NotLoggedInError(role)
    client = make_client(
        tg, role, flood_sleep_threshold=flood_sleep_threshold, receive_updates=False
    )
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise NotLoggedInError(role)
        yield TelethonDirectory(client)
    finally:
        await client.disconnect()


# ---------------------------------------------------------------- live ingestion


class Handled(StrEnum):
    """Outcome of handling a single incoming update."""

    QUEUED = "queued"
    UNKNOWN_PEER = "unknown_peer"  # not one of our active sources (filtered by us, not Telethon)
    NOT_EDITED = "not_edited"  # edit event with no edit_date (reactions, views, button updates)
    NOT_A_MESSAGE = SkipReason.NOT_A_MESSAGE.value
    NO_TEXT = SkipReason.NO_TEXT.value


def count_skip(result: Handled) -> None:
    """Increment the skipped metric for tracked sources. We ignore unknown chats so we don't leak
    activity from the account's private conversations."""
    if result not in (Handled.QUEUED, Handled.UNKNOWN_PEER):
        metrics.SKIPPED.add(1, {"reason": result.value})


def handle_message(
    message: Any,
    *,
    edited: bool,
    sink: IngestSink,
    sources: SourceLookup,
    received_at: datetime,
) -> Handled:
    """
    Convert one Telegram update into an op synchronously (keep Telethon handlers fast/non-blocking).
    """
    peer = peer_of(message)
    source = None if peer is None else sources.lookup(peer)
    if source is None:
        return Handled.UNKNOWN_PEER
    if edited and getattr(message, "edit_date", None) is None:
        return Handled.NOT_EDITED
    mapped = to_raw(message, source_id=source.id, received_at=received_at, origin=Origin.LIVE)
    if isinstance(mapped, SkipReason):
        if edited and mapped is SkipReason.NO_TEXT:
            # We don't store textless posts, and if an edit wipes out the text we just keep
            # whatever text we already saved.
            log.info("edit of %s/%s removed the text; ignored", source.name, message.id)
        return Handled(mapped.value)
    sink.submit(Edit(mapped) if edited else Insert(mapped))
    return Handled.QUEUED


def handle_delete(
    chat_id: int | None,
    deleted_ids: Sequence[int] | None,
    *,
    sink: IngestSink,
    sources: SourceLookup,
) -> int:
    """Track deleted posts for known sources and enqueue DB deletion if ``allow_deletion`` is on."""
    ref = None if chat_id is None else sources.lookup(int(chat_id))
    if ref is None:
        return 0
    ids = tuple(int(mid) for mid in (deleted_ids or ()))
    if not ids:
        return 0
    metrics.DELETES.add(len(ids), {"source": ref.username or ref.name})
    if ref.allow_deletion:
        sink.submit(Delete(source_id=ref.id, external_ids=ids))
    return len(ids)


_PAGE = 100  # messages per HistoryPage (matches one GetHistory request)
_DIALOGS_REFRESH_S = 600.0


class TelethonHistory:
    """`emap.ingest.sources.base.HistoryReader` using the listener's live client."""

    def __init__(self, client: TelegramClient) -> None:
        self._client = client
        self._dialogs_refreshed: float | None = None

    async def _entity(self, ref: SourceRef, peer_id: int) -> Any:
        try:
            return await self._client.get_input_entity(peer_id)
        except ValueError:
            pass  # not cached yet (probably a source added after startup)
        if ref.username:
            with contextlib.suppress(
                ValueError, errors.UsernameNotOccupiedError, errors.UsernameInvalidError
            ):
                entity = await self._client.get_input_entity(ref.username)
                if utils.get_peer_id(entity) == peer_id:
                    return entity
        now = time.monotonic()
        if self._dialogs_refreshed is None or now - self._dialogs_refreshed > _DIALOGS_REFRESH_S:
            self._dialogs_refreshed = now
            await self._client.get_dialogs()
            with contextlib.suppress(ValueError):
                return await self._client.get_input_entity(peer_id)
        raise SourceUnavailableError("channel not found among the account's dialogs")

    async def _pages(
        self, ref: SourceRef, messages: AsyncIterator[Any]
    ) -> AsyncIterator[HistoryPage]:
        rows: list[RawMessageIn] = []
        seen = 0
        max_id = 0
        async for msg in messages:
            seen += 1
            max_id = max(max_id, int(msg.id))
            mapped = to_raw(
                msg, source_id=ref.id, received_at=datetime.now(UTC), origin=Origin.BACKFILL
            )
            if isinstance(mapped, RawMessageIn):
                rows.append(mapped)
            if seen >= _PAGE:
                yield HistoryPage(tuple(rows), max_id)
                rows, seen = [], 0
        if seen:
            yield HistoryPage(tuple(rows), max_id)

    async def _guarded(
        self, ref: SourceRef, peer_id: int, read: Callable[[Any], AsyncIterator[Any]]
    ) -> AsyncIterator[HistoryPage]:
        try:
            with _raise_rate_limited(RateLimitedError):
                entity = await self._entity(ref, peer_id)
                async for page in self._pages(ref, read(entity)):
                    yield page
        except (
            errors.ChannelPrivateError,
            errors.ChannelInvalidError,
            errors.ChatAdminRequiredError,
        ) as exc:
            raise SourceUnavailableError(type(exc).__name__) from exc

    def pages_after(
        self, source: SourceRef, peer_id: int, min_id: int
    ) -> AsyncIterator[HistoryPage]:
        return self._guarded(
            source,
            peer_id,
            lambda e: self._client.iter_messages(e, min_id=min_id, reverse=True),
        )

    def pages_since(
        self, source: SourceRef, peer_id: int, since: datetime
    ) -> AsyncIterator[HistoryPage]:
        # offset_date is exclusive and Telegram dates are whole seconds, so back up by 1s.
        start = since - timedelta(seconds=1)
        return self._guarded(
            source,
            peer_id,
            lambda e: self._client.iter_messages(e, offset_date=start, reverse=True),
        )

    async def top_id(self, source: SourceRef, peer_id: int) -> int | None:
        try:
            with _raise_rate_limited(RateLimitedError):
                entity = await self._entity(source, peer_id)
                newest = await self._client.get_messages(entity, limit=1)
        except (errors.ChannelPrivateError, errors.ChannelInvalidError) as exc:
            raise SourceUnavailableError(type(exc).__name__) from exc
        return int(newest[0].id) if newest else None


class TelegramSource:
    """`emap.ingest.sources.base.MessageSource` backed by the listener's Telegram session."""

    def __init__(
        self, tg: TelegramSettings, *, flood_sleep_threshold: int, flood_wait_max_s: float = 900
    ) -> None:
        self._tg = tg
        self._flood_sleep_threshold = flood_sleep_threshold
        self._flood_wait_max_s = flood_wait_max_s
        self._client: TelegramClient | None = None
        self._closed = False
        self.monitor: ConnectionMonitor | None = None

    async def _load_dialogs(self, client: TelegramClient) -> None:
        # Warm up Telethon's entity cache with channel access hashes so getChannelDifference
        # and history reads actually work.
        while True:
            try:
                await client.get_dialogs()
                return
            except errors.FloodWaitError as exc:
                if exc.seconds > self._flood_wait_max_s:
                    raise TelegramRateLimitedError(exc.seconds) from exc
                log.warning("FLOOD_WAIT on startup; sleeping %d s", exc.seconds)
                metrics.FLOOD_WAIT.add(exc.seconds + 1)
                await asyncio.sleep(exc.seconds + 1)

    async def run(self, sink: IngestSink, sources: SourceLookup, hooks: SourceEvents) -> None:
        role = SessionRole.LISTENER
        if not self._tg.session_path(role).exists():
            raise NotLoggedInError(role)
        client = make_client(
            self._tg,
            role,
            flood_sleep_threshold=self._flood_sleep_threshold,
            receive_updates=True,
            # Process updates sequentially so an edit can't overtake the original post.
            sequential_updates=True,
            client_cls=ListenerClient,
        )
        client.on_reconnected = hooks.on_reconnected
        self._client = client

        def message_handler(edited: bool) -> Callable[[Any], Awaitable[None]]:
            async def on_message(event: Any) -> None:
                count_skip(
                    handle_message(
                        event.message,
                        edited=edited,
                        sink=sink,
                        sources=sources,
                        received_at=datetime.now(UTC),
                    )
                )

            return on_message

        async def on_delete(event: Any) -> None:
            handle_delete(
                getattr(event, "chat_id", None),
                getattr(event, "deleted_ids", None),
                sink=sink,
                sources=sources,
            )

        monitor = ConnectionMonitor(
            lambda: transport_connected(client), give_up_s=self._tg.disconnected_max_seconds
        )
        monitor_task: asyncio.Task[None] | None = None
        try:
            await client.connect()
            if not await client.is_user_authorized():
                raise NotLoggedInError(role)
            await self._load_dialogs(client)
            # Don't pass chats= here so hot-reloading sources doesn't require re-registering
            # handlers.
            client.add_event_handler(message_handler(edited=False), events.NewMessage())
            client.add_event_handler(message_handler(edited=True), events.MessageEdited())
            client.add_event_handler(on_delete, events.MessageDeleted())
            log.info("connected to Telegram, receiving updates")
            self.monitor = monitor
            hooks.on_connected(TelethonHistory(client))
            if not self._closed:
                monitor_task = asyncio.create_task(monitor.run(), name="telegram-monitor")
                disconnected = asyncio.ensure_future(client.disconnected)
                done, _ = await asyncio.wait(
                    {monitor_task, disconnected}, return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    task.result()  # propagate either our disconnect timeout or Telethon's error
        except _REVOKED as exc:
            raise SessionInvalidError(role, exc) from exc
        finally:
            if monitor_task is not None:
                monitor_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await monitor_task
            await client.disconnect()

    async def aclose(self) -> None:
        self._closed = True
        if self._client is not None:
            await self._client.disconnect()
