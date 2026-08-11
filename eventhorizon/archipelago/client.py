"""RoomClient: a single WebSocket session to one Archipelago MultiServer room.

Lifecycle of one session (reconnect/backoff lives in the supervisor):

    client = RoomClient(host, port, password, slot_name, on_feed=...)
    await client.connect_and_login()   # handshake + !admin login
    ...                                # await client.run_forever() in a task
    result = await client.admin("/release")

A session is a spectator (TextOnly) connection: it holds no game slot, receives no items, and
issues privileged actions only through ``!admin /...`` after logging in with the server password.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import websockets
from websockets.exceptions import ConnectionClosed

from . import protocol
from .datapackage import DataPackageStore, NameIndex
from .protocol import FeedEvent

log = logging.getLogger(__name__)

# How long to collect PrintJSON output after issuing an admin command before returning it.
_ADMIN_RESULT_WINDOW = 1.5

# Largest message we will accept. This is *our* cap, not the protocol's: websockets enforces it on
# receive, and answers an over-size message by closing the connection with 1009 - so setting it too
# low doesn't degrade a reply, it drops the room. 32 MiB is headroom for the one case batching
# cannot help with, a single game whose tables don't fit in a frame; it stays finite so a broken or
# hostile room can't make us buffer without bound.
MAX_FRAME = 2**25

# Games per GetDataPackage request. The server answers each request with one frame, and a big room
# is genuinely big: a 90-game room produced a reply past the 4 MiB frame limit live (2026-08-10),
# which the transport answers by closing the connection - so batching keeps the *room* alive, not
# just the tables. Sized well under the limit for headroom, since one request per ~10 games is a
# handful of round trips on connect and the results are cached to disk afterwards.
DATA_PACKAGE_BATCH = 10

FeedCallback = Callable[[FeedEvent], Awaitable[None]]


class RoomConnectError(RuntimeError):
    """Raised when the initial connect/handshake/login fails."""


class AdminAuthError(RoomConnectError):
    """Raised specifically when ``!admin login`` is rejected (bad/absent password)."""


class RoomClient:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        connect_password: str | None,
        admin_password: str | None,
        slot_name: str,
        uuid: str,
        on_feed: FeedCallback | None = None,
        data_package: DataPackageStore | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self._connect_password = connect_password  # host.yaml password - Connect packet
        self._admin_password = admin_password  # host.yaml server_password - !admin login
        self._slot_name = slot_name
        self._uuid = uuid
        self._on_feed = on_feed
        # Shared across every room, so a game's tables are fetched once for the whole bot.
        self._data_package = data_package if data_package is not None else DataPackageStore()
        # Who the slots are and what they play - filled in during the handshake, then used to turn
        # the numbers in PrintJSON into names.
        self.names = NameIndex()

        self._ws: websockets.WebSocketClientProtocol | None = None
        # When set, incoming PrintJSON text is appended here instead of relayed (command capture).
        self._capture: list[str] | None = None
        self._send_lock = asyncio.Lock()
        # Two independent things. ``connected`` means we joined the room and the feed is flowing -
        # that alone is worth having. ``logged_in`` means ``!admin`` is also available, which needs
        # a password the room may simply not have given us.
        self.connected = False
        self.logged_in = False
        self.admin_error: str | None = None  # why !admin is unavailable, for the user

    # -- connection setup -------------------------------------------------

    async def connect_and_login(self) -> None:
        """Open the socket, complete the Connect handshake, and *try* to authenticate as admin.

        Admin auth is deliberately not required: joining the room is what makes the feed relay work,
        and plenty of rooms are worth following without anyone holding the admin password. A room we
        couldn't log into is still connected - only ``admin()`` is refused, with ``admin_error``
        saying why. Failing to *join* is still fatal (RoomConnectError).

        Tries ``wss://`` first, then falls back to ``ws://`` (self-hosted rooms are often plain).
        """
        last_exc: Exception | None = None
        for scheme in ("wss", "ws"):
            uri = f"{scheme}://{self.host}:{self.port}"
            try:
                self._ws = await websockets.connect(
                    uri, open_timeout=15, ping_interval=30, max_size=MAX_FRAME
                )
                log.info("connected to %s", uri)
                break
            except Exception as exc:  # noqa: BLE001 - try the other scheme
                last_exc = exc
                log.debug("connect to %s failed: %s", uri, exc)
        if self._ws is None:
            raise RoomConnectError(f"could not open websocket to {self.host}:{self.port}: {last_exc}")

        await self._handshake()
        self.connected = True
        await self._try_admin_login(pump=True)  # nothing is reading the socket yet

    async def _handshake(self) -> None:
        # Server greets with RoomInfo; we reply with Connect and expect Connected.
        room_info = await self._expect_cmd("RoomInfo")
        checksums = protocol.room_metadata(room_info)
        await self._send(
            protocol.connect_packet(
                name=self._slot_name, password=self._connect_password, uuid=self._uuid
            )
        )
        packet = await self._read_until({"Connected", "ConnectionRefused"})
        if packet["cmd"] == "ConnectionRefused":
            errors = packet.get("errors", [])
            raise RoomConnectError(f"connection refused: {', '.join(errors) or 'unknown'}")
        self.names.players, self.names.slot_games = protocol.slot_maps(packet)
        await self._load_data_package(checksums)

    async def _load_data_package(self, checksums: dict[str, str]) -> None:
        """Fill ``names.games`` from the cache, asking the server only for what's missing.

        Mostly best-effort: this is presentation, and a room whose tables we can't get is still
        worth relaying with raw ids, so a timeout or a malformed reply leaves us connected. Losing
        the *socket* is different - see below.
        """
        for game, checksum in checksums.items():
            cached = self._data_package.get(game, checksum)
            if cached is not None:
                self.names.games[game] = cached
        wanted = self._data_package.missing(checksums)
        if not wanted:
            return
        log.info(
            "fetching data package for %d game(s) from %s:%s", len(wanted), self.host, self.port
        )
        log.debug("data package games: %s", ", ".join(wanted))
        for start in range(0, len(wanted), DATA_PACKAGE_BATCH):
            batch = wanted[start : start + DATA_PACKAGE_BATCH]
            try:
                await self._send(protocol.get_data_package_packet(batch))
                packet = await self._read_until({"DataPackage"})
            except ConnectionClosed as exc:
                # An over-size reply is answered by *closing* the socket (1009), so this is not a
                # cosmetic failure: the room is gone. Say so instead of reporting a live connection
                # that the read loop would drop a moment later.
                raise RoomConnectError(f"connection closed fetching data package: {exc}") from exc
            except (TimeoutError, OSError) as exc:
                log.warning("data package fetch failed (ids will show as numbers): %s", exc)
                return
            games = (packet.get("data") or {}).get("games")
            if not isinstance(games, dict):
                log.warning("data package reply had no games; ids will show as numbers")
                return
            for game, raw in games.items():
                if isinstance(game, str) and game in checksums:
                    self.names.games[game] = self._data_package.put(game, checksums[game], raw)

    async def _try_admin_login(self, *, pump: bool) -> None:
        """Best-effort ``!admin login`` during connect. Records why it didn't happen, never raises."""
        if not self._admin_password:
            self.admin_error = "no admin password is set for this room (`/ap password`)"
            log.info("no admin password for %s:%s - connected without !admin", self.host, self.port)
            return
        await self._admin_login_exchange(pump=pump)

    async def login_admin(self, password: str) -> bool:
        """Log in as admin on a connection that is already open. Returns whether it worked.

        For a password supplied *after* we joined: an admin sets one on a room the bot was following
        without it. ``!admin login`` is just a chat line, so the room needn't be left and rejoined -
        the feed keeps flowing throughout and nobody sees a reconnect.
        """
        if not self.connected:
            raise RoomConnectError("not connected; cannot log in")
        self._admin_password = password
        await self._admin_login_exchange(pump=False)  # run_forever owns the socket by now
        return self.logged_in

    async def _admin_login_exchange(self, *, pump: bool) -> None:
        """Send ``!admin login`` and read the verdict off the reply.

        Holds the send lock like ``admin()`` does: once the feed loop is running this can race a
        concurrent command for the capture buffer.
        """
        async with self._send_lock:
            self._capture = []
            await self._say(protocol.admin_login_text(self._admin_password))
            text = await self._drain_capture(_ADMIN_RESULT_WINDOW, pump=pump)
        if "incorrect" in text.lower():
            self.admin_error = "the stored admin password was rejected (`/ap password`)"
            log.warning("admin login rejected for %s:%s", self.host, self.port)
            return
        self.logged_in = True
        self.admin_error = None  # cleared so an error is present exactly when !admin is unavailable
        log.info("admin login accepted for %s:%s", self.host, self.port)

    # -- main loop --------------------------------------------------------

    async def run_forever(self) -> None:
        """Read messages until the connection drops; relay PrintJSON to the feed callback."""
        assert self._ws is not None
        try:
            async for raw in self._ws:
                for packet in _decode(raw):
                    await self._dispatch(packet)
        except ConnectionClosed as exc:
            log.info("connection to %s:%s closed: %s", self.host, self.port, exc)

    async def _dispatch(self, packet: dict[str, Any]) -> None:
        if packet.get("cmd") != "PrintJSON":
            return
        if self._capture is not None:
            # Capturing an admin command's reply - keep it plain text, don't relay.
            text = protocol.render_printjson(packet, self.names)
            if text:
                self._capture.append(text)
            return
        if self._on_feed is not None:
            event = protocol.parse_feed_event(packet, self.names)
            if event is not None:
                await self._on_feed(event)

    # -- admin commands ---------------------------------------------------

    async def admin(self, command: str) -> str:
        """Issue ``!admin <command>`` and return the text the server prints in response."""
        if not self.logged_in:
            raise AdminAuthError(self.admin_error or "not authenticated; cannot run admin command")
        # Serialize command capture so concurrent commands don't cross their output streams.
        async with self._send_lock:
            self._capture = []
            await self._say(protocol.admin_command_text(command))
            return await self._drain_capture(_ADMIN_RESULT_WINDOW)

    # -- low-level helpers ------------------------------------------------

    async def _say(self, text: str) -> None:
        await self._send(protocol.say_packet(text))

    async def _send(self, packet: dict[str, Any]) -> None:
        assert self._ws is not None
        await self._ws.send(json.dumps([packet]))

    async def _expect_cmd(self, cmd: str) -> dict[str, Any]:
        return await self._read_until({cmd})

    async def _read_until(self, cmds: set[str]) -> dict[str, Any]:
        """Read packets until one whose ``cmd`` is in ``cmds`` (during handshake only)."""
        assert self._ws is not None
        while True:
            raw = await asyncio.wait_for(self._ws.recv(), timeout=20)
            for packet in _decode(raw):
                if packet.get("cmd") in cmds:
                    return packet
                # PrintJSON etc. that arrive mid-handshake are ignored here.

    async def _drain_capture(self, window: float, *, pump: bool = False) -> str:
        """Collect captured PrintJSON text for ``window`` seconds, then stop capturing.

        Admin results arrive as one or more PrintJSON messages shortly after the command, so we give
        them a moment. ``pump`` says who is reading the socket: only the login inside
        ``connect_and_login`` runs before ``run_forever`` exists and has to read for itself. Every
        other caller waits, because reading here as well would mean two concurrent ``recv()`` calls
        on one websocket - which is precisely what a *later* login (an admin password set once we
        were already in the room) would otherwise do.
        """
        deadline = window
        if pump:
            await self._pump_reads(deadline)
        else:
            await asyncio.sleep(deadline)
        captured = self._capture or []
        self._capture = None
        return "\n".join(captured).strip()

    async def _pump_reads(self, window: float) -> None:
        assert self._ws is not None
        loop = asyncio.get_event_loop()
        end = loop.time() + window
        while True:
            remaining = end - loop.time()
            if remaining <= 0:
                break
            try:
                raw = await asyncio.wait_for(self._ws.recv(), timeout=remaining)
            except TimeoutError:
                break
            for packet in _decode(raw):
                await self._dispatch(packet)

    async def close(self) -> None:
        if self._ws is not None:
            try:
                await self._ws.close()
            finally:
                self._ws = None
        self.logged_in = False


def _decode(raw: str | bytes) -> list[dict[str, Any]]:
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return []
    return [p for p in data if isinstance(p, dict)] if isinstance(data, list) else []
