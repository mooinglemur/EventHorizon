"""Owns one RoomClient per bound thread, with LAZY reconnect.

Per-thread lifecycle (persisted status in parentheses):

    bring-up ─NotYetLive─▶ poll every _PENDING_POLL   (PENDING)   ← signup phase / no port yet
       │                    (read-only: scrape/API, never revives a room)
       ▼ Resolved + connect + login
    LIVE ─── run_forever (relay feed) ─── server drops us ─▶ DORMANT   (DISCONNECTED)
                                                               │
    on-demand: a command (run_admin) re-resolves (re-scrapes the port) and reconnects ◀┘

Once a room has been live and the server disconnects us, we do NOT auto-reconnect - we stay dormant
and only reconnect when a command needs the room. Every bring-up re-resolves first, so an async
room that went idle and re-hosted on a new port is picked up automatically.

What *does* reconnect: a binding change (a new room URL from the lobby, or a (re)bind command), a
command that talks to the room, and ``/ap connect`` - a deliberately ungated "please retry" signal
anyone in the thread can send. What does not: the disconnect itself, and bot startup (``rehydrate``
connects nothing). A binding that changed while the bot was down still comes up, but through the
first path rather than this one - the watcher notices the new URL on its first poll.

Both edges are announced in the thread once each (``status_sink``), so a room going quiet is
visible rather than silent.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable

from ..db import BindingStore, Status
from . import feed
from .client import RoomClient, RoomConnectError
from .datapackage import DataPackageStore
from .protocol import FeedEvent
from .resolver import NotYetLive, ResolveError, Resolver

log = logging.getLogger(__name__)

_PENDING_POLL = 60  # how often to re-check a room that isn't live yet (signup phase)

# Stable UUID namespace so a thread reuses the same client identity across reconnects.
_UUID_NS = uuid.UUID("6f1d8a2e-0000-4000-8000-000000000001")

FeedSink = Callable[[int, str], Awaitable[None]]


class _ThreadConn:
    def __init__(self) -> None:
        self.client: RoomClient | None = None
        self.run_task: asyncio.Task | None = None  # background run_forever (feed relay)
        self.bringup_task: asyncio.Task | None = None  # start()/poll-until-live
        self.lock = asyncio.Lock()  # serialize bring-up attempts for this thread
        self.feed_mode: str = feed.DEFAULT_MODE  # what room activity to relay

    @property
    def live(self) -> bool:
        """Joined the room, feed flowing. Not the same as being able to run ``!admin``."""
        return bool(self.client and self.client.connected)


class Supervisor:
    def __init__(
        self,
        *,
        store: BindingStore,
        resolver: Resolver,
        feed_sink: FeedSink,
        status_sink: FeedSink | None = None,
        data_package: DataPackageStore | None = None,
    ) -> None:
        self._store = store
        self._resolver = resolver
        self._feed_sink = feed_sink
        self._status_sink = status_sink
        # One store for every room: games repeat heavily across a guild's rooms, and their tables
        # are large and immutable per checksum, so fetching each one once is the whole point.
        self._data_package = data_package if data_package is not None else DataPackageStore()
        self._conns: dict[int, _ThreadConn] = {}

    # -- public API used by cogs -----------------------------------------

    async def rehydrate(self) -> None:
        """Fully lazy startup: do NOT connect to any room.

        The binding list is append-only, so eagerly connecting every thread across every guild on
        boot would be a reconnect storm (and would revive idle async rooms). Rooms connect on demand
        when a command needs them (run_admin). We only mark everything not-connected so status is
        honest until then.
        """
        bindings = await self._store.all()
        await self._store.reset_live_status()
        log.info("rehydrated %d binding(s); connecting lazily on demand", len(bindings))

    def start(self, thread_id: int) -> None:
        """Bring a thread up to LIVE, polling while it's not live yet. Safe to call repeatedly.

        Used after (re)binding or setting slot/password. Does not force a reconnect if already live
        or if a bring-up is already in flight.
        """
        conn = self._conns.get(thread_id)
        if conn and (conn.live or (conn.bringup_task and not conn.bringup_task.done())):
            return
        conn = self._ensure_conn(thread_id)
        conn.bringup_task = asyncio.create_task(
            self._start_until_live(thread_id), name=f"ap-bringup-{thread_id}"
        )

    async def restart(self, thread_id: int) -> None:
        """Drop any existing connection, then bring the thread up again.

        For a binding whose *coordinates changed* - a rebind, or a new room URL. ``start()`` is a
        no-op while a thread is live, which is right for "make sure it's up" and wrong here: it
        would leave the thread talking to the room it was bound to before. The teardown is ours, so
        it announces nothing; the fresh connection announces itself.
        """
        await self.stop(thread_id)
        self.start(thread_id)

    async def stop(self, thread_id: int) -> None:
        conn = self._conns.pop(thread_id, None)
        if conn is None:
            return
        for task in (conn.bringup_task, conn.run_task):
            if task is not None:
                task.cancel()
        for task in (conn.bringup_task, conn.run_task):
            if task is not None:
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        if conn.client is not None:
            await conn.client.close()

    def is_live(self, thread_id: int) -> bool:
        """In the room with the feed flowing. Says nothing about ``!admin`` - see ``admin_error``."""
        conn = self._conns.get(thread_id)
        return bool(conn and conn.live)

    def admin_error(self, thread_id: int) -> str | None:
        """Why ``!admin`` is unavailable on a connected thread, or None if it works (or we're out).

        The client clears ``admin_error`` when a login succeeds, so it answers on its own.
        """
        conn = self._conns.get(thread_id)
        return conn.client.admin_error if conn and conn.client else None

    def set_feed_mode(self, thread_id: int, mode: str) -> None:
        """Set the live feed filter for a thread (takes effect immediately if connected)."""
        conn = self._conns.get(thread_id)
        if conn is not None:
            conn.feed_mode = mode

    async def authenticate(self, thread_id: int, password: str) -> bool:
        """Take up an admin password that arrived after we joined, without leaving the room.

        ``!admin login`` is only a chat line, so a thread already in the room upgrades in place -
        the feed never stops and nobody sees a reconnect. A thread that *isn't* connected just gets
        a normal bring-up, so the caller needn't know which state it was in.
        """
        conn = self._conns.get(thread_id)
        if conn is None or conn.client is None or not conn.live:
            self.start(thread_id)
            return False
        if conn.client.logged_in:
            return True
        if not await conn.client.login_admin(password):
            return False
        log.info("thread %s gained admin access without reconnecting", thread_id)
        await self._say(thread_id, "🔑 Admin access granted - `!admin` commands work now.")
        return True

    async def connect_now(self, thread_id: int) -> bool:
        """Try to connect right now and report whether the room ended up live.

        The explicit-request path (``/ap connect``), as against ``start()`` which is fire-and-forget:
        the caller wants an answer to relay back. A room that simply isn't hosted yet keeps being
        polled in the background, so "not yet" doesn't mean "and never again".
        """
        if await self._try_bring_up(thread_id):
            return True
        binding = await self._store.get(thread_id)
        if binding is not None and not binding.closed and binding.status == Status.PENDING:
            self.start(thread_id)
        return False

    async def run_admin(self, thread_id: int, command: str) -> str:
        """Run an admin command, connecting on demand if the room is dormant.

        A dormant thread is reconnected here (which re-resolves and re-scrapes the port first).
        Raises NotLiveError if the room can't be reached at all. Being *in* the room without being
        able to administer it is a different problem with a different fix, and the client raises
        AdminAuthError (carrying the reason) for that one.
        """
        conn = self._conns.get(thread_id)
        if not (conn and conn.live):
            await self._try_bring_up(thread_id)  # lazy reconnect; re-resolves the port
            conn = self._conns.get(thread_id)
        if not (conn and conn.live):
            raise NotLiveError(thread_id)
        return await conn.client.admin(command)

    async def shutdown(self) -> None:
        for thread_id in list(self._conns):
            await self.stop(thread_id)

    # -- internals --------------------------------------------------------

    async def _say(self, thread_id: int, text: str) -> None:
        """Tell the thread the connection state changed.

        No de-duplication here on purpose: both callers sit on an actual edge - one where the client
        has just been attached, one where it has just been lost - and a *failed* attempt announces
        nothing at all. So a room that is simply down never accrues a message per retry.
        """
        if self._status_sink is not None:
            await self._status_sink(thread_id, text)

    async def _maybe_relay(self, thread_id: int, event: FeedEvent) -> None:
        """Relay a feed event into the thread if the thread's feed filter passes it."""
        conn = self._conns.get(thread_id)
        if conn is not None and feed.event_passes(conn.feed_mode, event):
            await self._feed_sink(thread_id, event.text)

    def _ensure_conn(self, thread_id: int) -> _ThreadConn:
        conn = self._conns.get(thread_id)
        if conn is None:
            conn = _ThreadConn()
            self._conns[thread_id] = conn
        return conn

    async def _start_until_live(self, thread_id: int) -> None:
        """Try to bring a thread up, polling only while it is not-yet-live (PENDING).

        Once a room has been reachable and later drops, we do NOT loop here - reconnect is lazy
        (on demand via run_admin).

        Polling is only for states the *world* can leave on its own - a room mid-signup that will
        eventually be hosted. A thread nobody has finished configuring is not one of those: without
        a spectator slot there is nothing to connect as, and no amount of waiting changes that. So
        it stops instead of retrying once a minute forever. Nothing is lost by stopping, because
        every action that could make it connectable (`/ap slot`, `/ap password`, a rebind,
        `/ap connect`) starts a bring-up itself.
        """
        while thread_id in self._conns:
            if await self._try_bring_up(thread_id):
                return  # live; feed relay running in the background
            binding = await self._store.get(thread_id)
            if binding is None or binding.closed or not binding.slot_name:
                return
            if binding.status == Status.PENDING:
                await asyncio.sleep(_PENDING_POLL)  # signup phase / no port yet - keep watching
                continue
            return  # DISCONNECTED / auth issue → dormant, reconnect on demand

    async def _try_bring_up(self, thread_id: int) -> bool:
        """Resolve (re-scraping the port), connect, and log in; start the relay on success.

        Returns True if the thread is now live. Serialized per-thread so concurrent commands don't
        open duplicate connections.
        """
        conn = self._ensure_conn(thread_id)
        async with conn.lock:
            if conn.live:
                return True

            binding = await self._store.get(thread_id)
            if binding is None or binding.closed:
                return False  # closed rooms never connect (until /ap open)
            conn.feed_mode = binding.feed_mode
            if not binding.slot_name:
                log.info("thread %s waiting for spectator slot name (/ap slot)", thread_id)
                await self._store.set_status(thread_id, Status.PENDING)
                return False

            try:
                resolved = await self._resolver.resolve(binding)  # re-scrapes / re-queries the port
            except NotYetLive:
                await self._store.set_status(thread_id, Status.PENDING)
                return False
            except ResolveError as exc:
                log.warning("thread %s resolve error: %s", thread_id, exc)
                await self._store.set_status(thread_id, Status.PENDING)
                return False

            client = RoomClient(
                host=resolved.host,
                port=resolved.port,
                connect_password=resolved.connect_password,
                admin_password=resolved.admin_password,
                slot_name=binding.slot_name,
                uuid=str(uuid.uuid5(_UUID_NS, str(thread_id))),
                on_feed=lambda event: self._maybe_relay(thread_id, event),
                data_package=self._data_package,
            )
            try:
                await client.connect_and_login()
            except RoomConnectError as exc:
                log.info("thread %s connect failed: %s (dormant; retry on demand)", thread_id, exc)
                await client.close()
                await self._store.set_status(thread_id, Status.DISCONNECTED)
                return False

            conn.client = client
            await self._store.set_host_port(thread_id, resolved.host, resolved.port)
            await self._store.set_status(thread_id, Status.LIVE)
            log.info("thread %s live on %s:%s", thread_id, resolved.host, resolved.port)
            conn.run_task = asyncio.create_task(
                self._relay_until_drop(thread_id, client), name=f"ap-run-{thread_id}"
            )
            # Say so when we joined but can't run !admin - otherwise the first admin command is
            # where anyone finds out, and it isn't obvious that the feed working means little.
            caveat = (
                f" Admin commands are unavailable: {client.admin_error}."
                if not client.logged_in
                else ""
            )
            await self._say(
                thread_id, f"🟢 Connected to the room (`{resolved.host}:{resolved.port}`).{caveat}"
            )
            return True

    async def _relay_until_drop(self, thread_id: int, client: RoomClient) -> None:
        """Relay the room feed until the connection drops, then go dormant (lazy reconnect).

        Nothing is said when the thread's connection was *torn down* by us - ``stop()`` pops the
        conn before cancelling, so `/ap close` and bot shutdown fall through the guard below and
        stay silent. Only the room dropping us is worth announcing.
        """
        try:
            await client.run_forever()
        finally:
            conn = self._conns.get(thread_id)
            if conn is not None and conn.client is client:
                conn.client = None
                await self._store.set_status(thread_id, Status.DISCONNECTED)
                log.info("thread %s disconnected → dormant (reconnect on demand)", thread_id)
                await self._say(
                    thread_id,
                    "🔴 Disconnected from the room. I won't retry on my own - run `/ap connect` "
                    "(anyone can) or any `/ap` command that talks to the room.",
                )
            await client.close()


class NotLiveError(RuntimeError):
    def __init__(self, thread_id: int) -> None:
        super().__init__(f"thread {thread_id} is not connected to a live room")
        self.thread_id = thread_id
