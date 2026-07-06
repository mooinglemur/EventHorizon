"""Owns one RoomClient per bound thread and keeps it connected.

Per-thread state machine (persisted status in parentheses):

    resolve ──NotYetLive──▶ wait & retry            (PENDING)
       │
       ▼ Resolved
    connect+login ──ok──▶ run_forever ──drop──▶ backoff & reconnect   (LIVE / DISCONNECTED)
       │
       └─ AdminAuthError ─▶ stop (needs a password fix)               (PENDING)

Reconnects re-resolve first, so a rotated async port is picked up automatically.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable

from ..db import Binding, BindingStore, Status
from .client import AdminAuthError, RoomClient, RoomConnectError
from .resolver import NotYetLive, ResolveError, Resolved, Resolver

log = logging.getLogger(__name__)

# Backoff bounds (seconds).
_RECONNECT_MIN = 5
_RECONNECT_MAX = 300
_PENDING_POLL = 60  # how often to re-check a room that isn't live yet

# Stable UUID namespace so a thread reuses the same client identity across reconnects.
_UUID_NS = uuid.UUID("6f1d8a2e-0000-4000-8000-000000000001")

FeedSink = Callable[[int, str], Awaitable[None]]


class _ThreadConn:
    def __init__(self, task: asyncio.Task) -> None:
        self.task = task
        self.client: RoomClient | None = None


class Supervisor:
    def __init__(
        self,
        *,
        store: BindingStore,
        resolver: Resolver,
        feed_sink: FeedSink,
    ) -> None:
        self._store = store
        self._resolver = resolver
        self._feed_sink = feed_sink
        self._conns: dict[int, _ThreadConn] = {}

    # -- public API used by cogs -----------------------------------------

    async def rehydrate(self) -> None:
        """Start managing every persisted binding (called once on startup)."""
        for binding in await self._store.all():
            self.start(binding.thread_id)
        log.info("rehydrated %d thread binding(s)", len(self._conns))

    def start(self, thread_id: int) -> None:
        """(Re)start the supervisor loop for a thread. Safe to call repeatedly."""
        existing = self._conns.get(thread_id)
        if existing and not existing.task.done():
            return
        task = asyncio.create_task(self._supervise(thread_id), name=f"ap-thread-{thread_id}")
        self._conns[thread_id] = _ThreadConn(task)

    async def stop(self, thread_id: int) -> None:
        conn = self._conns.pop(thread_id, None)
        if conn is None:
            return
        conn.task.cancel()
        try:
            await conn.task
        except asyncio.CancelledError:
            pass
        if conn.client is not None:
            await conn.client.close()

    def is_live(self, thread_id: int) -> bool:
        conn = self._conns.get(thread_id)
        return bool(conn and conn.client and conn.client.logged_in)

    async def run_admin(self, thread_id: int, command: str) -> str:
        """Run an admin command on a thread's live room. Raises if not currently live."""
        conn = self._conns.get(thread_id)
        if not conn or not conn.client or not conn.client.logged_in:
            raise NotLiveError(thread_id)
        return await conn.client.admin(command)

    async def shutdown(self) -> None:
        for thread_id in list(self._conns):
            await self.stop(thread_id)

    # -- the per-thread loop ---------------------------------------------

    async def _supervise(self, thread_id: int) -> None:
        backoff = _RECONNECT_MIN
        while True:
            binding = await self._store.get(thread_id)
            if binding is None:
                return  # unbound while we were away

            # A valid slot name is mandatory — Archipelago refuses slotless connections.
            if not binding.slot_name:
                log.info("thread %s waiting for spectator slot name (/ap slot)", thread_id)
                await self._store.set_status(thread_id, Status.PENDING)
                await asyncio.sleep(_PENDING_POLL)
                continue

            try:
                resolved = await self._resolver.resolve(binding)
            except NotYetLive:
                await self._store.set_status(thread_id, Status.PENDING)
                await asyncio.sleep(_PENDING_POLL)
                continue
            except ResolveError as exc:
                log.warning("thread %s resolve error: %s", thread_id, exc)
                await self._store.set_status(thread_id, Status.PENDING)
                await asyncio.sleep(_PENDING_POLL)
                continue

            try:
                await self._connect_and_run(thread_id, binding, resolved)
                backoff = _RECONNECT_MIN  # clean drop → reset backoff, reconnect promptly
            except AdminAuthError as exc:
                # A password problem won't fix itself; stop until the user re-binds/re-passwords.
                log.warning("thread %s admin auth failed: %s", thread_id, exc)
                await self._store.set_status(thread_id, Status.PENDING)
                return
            except RoomConnectError as exc:
                log.info("thread %s connect failed: %s (retry in %ss)", thread_id, exc, backoff)
                await self._store.set_status(thread_id, Status.DISCONNECTED)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, _RECONNECT_MAX)

    async def _connect_and_run(
        self, thread_id: int, binding: Binding, resolved: Resolved
    ) -> None:
        client = RoomClient(
            host=resolved.host,
            port=resolved.port,
            password=resolved.password,
            slot_name=binding.slot_name,
            uuid=str(uuid.uuid5(_UUID_NS, str(thread_id))),
            on_feed=lambda text: self._feed_sink(thread_id, text),
        )
        conn = self._conns[thread_id]
        conn.client = client
        try:
            await client.connect_and_login()
            await self._store.set_host_port(thread_id, resolved.host, resolved.port)
            await self._store.set_status(thread_id, Status.LIVE)
            log.info("thread %s live on %s:%s", thread_id, resolved.host, resolved.port)
            await client.run_forever()
        finally:
            conn.client = None
            await client.close()


class NotLiveError(RuntimeError):
    def __init__(self, thread_id: int) -> None:
        super().__init__(f"thread {thread_id} is not connected to a live room")
        self.thread_id = thread_id
