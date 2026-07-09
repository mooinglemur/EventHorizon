"""Resolve a thread binding into current room coordinates (host, port, password).

The port is treated as volatile: for long asyncs the archipelago.gg room is re-hosted on a new
port after it goes inactive, so we re-resolve from the stable identifier (lobby UUID or room key)
every time rather than trusting the last-stored port.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

import httpx

from ..crypto import SecretBox
from ..db import Binding, Source
from ..lobby_api import LobbyApiError, LobbyClient

log = logging.getLogger(__name__)


@dataclass
class Resolved:
    host: str
    port: int
    connect_password: str | None  # host.yaml password — to join the room
    admin_password: str | None  # host.yaml server_password — for !admin login


class NotYetLive(RuntimeError):
    """The binding is valid but the room isn't hosted yet (stay pending)."""


class ResolveError(RuntimeError):
    """The binding could not be resolved due to a hard error (bad url, api failure)."""


# archipelago.gg room pages advertise the connect target somewhere in the HTML. The exact markup
# is version-dependent, so we match a few shapes: an explicit "archipelago.gg:<port>", or a
# host:port pair, or a labelled port near the word "port". Verify against a live page when the
# scrape source is actually used.
_HOSTPORT_RE = re.compile(r"\b([a-z0-9.\-]+\.[a-z]{2,}):(\d{2,5})\b", re.IGNORECASE)
_PORT_LABEL_RE = re.compile(r"port[^0-9]{0,12}(\d{2,5})", re.IGNORECASE)
_ROOM_KEY_RE = re.compile(r"/room/([A-Za-z0-9\-]+)")
_DEFAULT_AP_HOST = "archipelago.gg"


class Resolver:
    def __init__(self, lobby: LobbyClient, secrets: SecretBox) -> None:
        self._lobby = lobby
        self._secrets = secrets
        self._http = httpx.AsyncClient(timeout=15.0, follow_redirects=True)

    async def close(self) -> None:
        await self._http.aclose()

    async def resolve(self, binding: Binding) -> Resolved:
        admin_password = self._secrets.decrypt(binding.server_password_enc)
        connect_password = self._secrets.decrypt(binding.connect_password_enc)

        if binding.source is Source.MANUAL:
            if not binding.host or not binding.port:
                raise ResolveError("manual binding missing host/port")
            host, port = binding.host, binding.port
        elif binding.source is Source.LOBBY:
            host, port = await self._resolve_lobby(binding)
        elif binding.source is Source.URL:
            host, port = await self._resolve_url(binding)
        else:
            raise ResolveError(f"unknown binding source {binding.source!r}")

        return Resolved(host, port, connect_password, admin_password)

    async def _resolve_lobby(self, binding: Binding) -> tuple[str, int]:
        if not binding.lobby_room_id:
            raise ResolveError("lobby binding missing room id")
        try:
            room = await self._lobby.get_room(binding.lobby_room_id)
        except LobbyApiError as exc:
            raise ResolveError(str(exc)) from exc
        if room.server_info is None:
            raise NotYetLive(f"lobby room {binding.lobby_room_id} has no server_info yet")
        return room.server_info.host, room.server_info.port

    async def _resolve_url(self, binding: Binding) -> tuple[str, int]:
        if not binding.room_url:
            raise ResolveError("url binding missing room_url")
        try:
            resp = await self._http.get(binding.room_url)
            resp.raise_for_status()
            body = resp.text
        except httpx.HTTPError as exc:
            raise ResolveError(f"fetch {binding.room_url} failed: {exc}") from exc
        return _scrape_host_port(body, binding.room_url)


def _scrape_host_port(html: str, room_url: str) -> tuple[str, int]:
    """Best-effort extraction of host:port from a room page.

    Prefers an explicit ``host:port`` pair; falls back to a bare port label combined with the
    room URL's host (defaulting to archipelago.gg). Raises NotYetLive if no port is present yet
    (the room page exists during signup before the server is up).
    """
    m = _HOSTPORT_RE.search(html)
    if m:
        return m.group(1), int(m.group(2))

    m = _PORT_LABEL_RE.search(html)
    if m:
        host = _DEFAULT_AP_HOST
        if "://" in room_url:
            host = room_url.split("://", 1)[1].split("/", 1)[0].split(":", 1)[0]
        return host, int(m.group(1))

    raise NotYetLive(f"no host:port found on {room_url} yet")


def extract_room_key(url: str) -> str | None:
    """Return the ``<key>`` from an archipelago.gg/room/<key> URL, if present."""
    m = _ROOM_KEY_RE.search(url)
    return m.group(1) if m else None
