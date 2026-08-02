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
from .protocol import FeedEvent

log = logging.getLogger(__name__)

# How long to collect PrintJSON output after issuing an admin command before returning it.
_ADMIN_RESULT_WINDOW = 1.5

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
    ) -> None:
        self.host = host
        self.port = port
        self._connect_password = connect_password  # host.yaml password - Connect packet
        self._admin_password = admin_password  # host.yaml server_password - !admin login
        self._slot_name = slot_name
        self._uuid = uuid
        self._on_feed = on_feed

        self._ws: websockets.WebSocketClientProtocol | None = None
        # When set, incoming PrintJSON text is appended here instead of relayed (command capture).
        self._capture: list[str] | None = None
        self._send_lock = asyncio.Lock()
        self.logged_in = False

    # -- connection setup -------------------------------------------------

    async def connect_and_login(self) -> None:
        """Open the socket, complete the Connect handshake, and authenticate as admin.

        Tries ``wss://`` first, then falls back to ``ws://`` (self-hosted rooms are often plain).
        """
        last_exc: Exception | None = None
        for scheme in ("wss", "ws"):
            uri = f"{scheme}://{self.host}:{self.port}"
            try:
                self._ws = await websockets.connect(
                    uri, open_timeout=15, ping_interval=30, max_size=2**22
                )
                log.info("connected to %s", uri)
                break
            except Exception as exc:  # noqa: BLE001 - try the other scheme
                last_exc = exc
                log.debug("connect to %s failed: %s", uri, exc)
        if self._ws is None:
            raise RoomConnectError(f"could not open websocket to {self.host}:{self.port}: {last_exc}")

        await self._handshake()
        await self._admin_login()

    async def _handshake(self) -> None:
        # Server greets with RoomInfo; we reply with Connect and expect Connected.
        await self._expect_cmd("RoomInfo")
        await self._send(
            protocol.connect_packet(
                name=self._slot_name, password=self._connect_password, uuid=self._uuid
            )
        )
        packet = await self._read_until({"Connected", "ConnectionRefused"})
        if packet["cmd"] == "ConnectionRefused":
            errors = packet.get("errors", [])
            raise RoomConnectError(f"connection refused: {', '.join(errors) or 'unknown'}")

    async def _admin_login(self) -> None:
        if not self._admin_password:
            raise AdminAuthError("no admin password configured for this room")
        # Capture the server's reply to the login attempt.
        self._capture = []
        await self._say(protocol.admin_login_text(self._admin_password))
        text = await self._drain_capture(_ADMIN_RESULT_WINDOW)
        if "incorrect" in text.lower():
            raise AdminAuthError("admin login rejected: password incorrect")
        self.logged_in = True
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
            text = protocol.render_printjson(packet)
            if text:
                self._capture.append(text)
            return
        if self._on_feed is not None:
            event = protocol.parse_feed_event(packet)
            if event is not None:
                await self._on_feed(event)

    # -- admin commands ---------------------------------------------------

    async def admin(self, command: str) -> str:
        """Issue ``!admin <command>`` and return the text the server prints in response."""
        if not self.logged_in:
            raise AdminAuthError("not authenticated; cannot run admin command")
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

    async def _drain_capture(self, window: float) -> str:
        """Collect captured PrintJSON text for ``window`` seconds, then stop capturing.

        The read loop must be running (or, during login, packets are read here). Admin results
        arrive as one or more PrintJSON messages shortly after the command; we give them a moment.
        """
        # If run_forever isn't driving reads yet (login happens before the loop starts), pump
        # reads ourselves for the window.
        deadline = window
        if self._loop_not_running():
            await self._pump_reads(deadline)
        else:
            await asyncio.sleep(deadline)
        captured = self._capture or []
        self._capture = None
        return "\n".join(captured).strip()

    def _loop_not_running(self) -> bool:
        # During connect_and_login the read loop hasn't started, so we pump reads inline.
        return not self.logged_in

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
            except asyncio.TimeoutError:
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
