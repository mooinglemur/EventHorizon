"""Client for the ionium lobby API (ap-lobby.ionium.us).

Auth is the shared ADMIN_TOKEN sent as ``X-Api-Key`` — the same mechanism the ``community-ap-tools``
crate uses against this API. Today the only endpoint we need is ``GET /api/room/<uuid>``, which
returns room metadata plus ``server_info { host, port }`` once the room is hosted (null before then).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import httpx

log = logging.getLogger(__name__)


def _as_int(value: object) -> int | None:
    """Discord ids may arrive as ints or numeric strings; normalize to int or None."""
    if value is None:
        return None
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


@dataclass
class ServerInfo:
    host: str
    port: int


@dataclass
class LobbyYaml:
    player_name: str | None
    owner_id: int | None  # submitter's Discord user id


@dataclass
class LobbyRoom:
    id: str
    name: str | None
    server_info: ServerInfo | None
    author_id: int | None = None  # room creator's Discord user id
    yamls: list[LobbyYaml] = field(default_factory=list)

    def suggest_slot_name(self, prefer_discord_id: int | None = None) -> str | None:
        """Best-effort spectator slot suggestion: a submission owned by ``prefer_discord_id``
        (e.g. the person binding) or the room creator, else the first submission's player name."""
        for wanted in (prefer_discord_id, self.author_id):
            if wanted is None:
                continue
            for y in self.yamls:
                if y.owner_id == wanted and y.player_name:
                    return y.player_name
        for y in self.yamls:
            if y.player_name:
                return y.player_name
        return None


class LobbyApiError(RuntimeError):
    pass


class LobbyClient:
    def __init__(self, base_url: str, api_key: str | None, *, timeout: float = 15.0) -> None:
        self._base = base_url.rstrip("/")
        headers = {"X-Api-Key": api_key} if api_key else {}
        self._http = httpx.AsyncClient(base_url=self._base, headers=headers, timeout=timeout)

    async def close(self) -> None:
        await self._http.aclose()

    async def get_room(self, room_uuid: str) -> LobbyRoom:
        """Fetch a lobby room. Raises LobbyApiError on HTTP/transport failure."""
        try:
            resp = await self._http.get(f"/api/room/{room_uuid}")
            resp.raise_for_status()
            data = resp.json()
        except httpx.HTTPError as exc:
            raise LobbyApiError(f"lobby GET /api/room/{room_uuid} failed: {exc}") from exc

        info_raw = data.get("server_info")
        server_info: ServerInfo | None = None
        if isinstance(info_raw, dict) and info_raw.get("host") and info_raw.get("port"):
            server_info = ServerInfo(host=str(info_raw["host"]), port=int(info_raw["port"]))

        yamls = [
            LobbyYaml(
                player_name=y.get("player_name"),
                owner_id=_as_int(y.get("owner_id")),
            )
            for y in data.get("yamls", [])
            if isinstance(y, dict)
        ]

        return LobbyRoom(
            id=str(data.get("id", room_uuid)),
            name=data.get("name"),
            server_info=server_info,
            author_id=_as_int(data.get("author_id")),
            yamls=yamls,
        )

    # Hook for a future lobby endpoint that could deliver the server password directly.
    # Not implemented server-side yet; see the Phase 1 "password provisioning gap".
    async def get_server_password(self, room_uuid: str) -> str | None:  # pragma: no cover
        return None
