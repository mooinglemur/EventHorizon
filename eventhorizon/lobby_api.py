"""Client for the ionium lobby API (ap-lobby.ionium.us).

Auth is the shared ADMIN_TOKEN sent as ``X-Api-Key`` - the same mechanism the ``community-ap-tools``
crate uses against this API. Endpoints used:

- ``GET /api/rooms`` - the open-room listing the watcher polls (admin-guarded).
- ``GET /api/room/<uuid>`` - one room's metadata plus ``server_info { host, port }`` once the room
  is hosted (null before then); fetched on demand.
- ``GET``/``POST /api/guild_checks`` - YAMLs whose uploader the bot checks for membership of the
  room's Discord server, and the results (admin-guarded; see ``guild_checks``).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum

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


def _coerce_epoch(value: object) -> int | None:
    """Normalize a room's ``close_date`` to a Unix timestamp (seconds, UTC), or None.

    The lobby's ``/api/rooms`` returns ``close_date`` as an integer epoch (``time_t``). We also
    accept a naive ISO 8601 string (the pre-amendment format, treated as UTC) so the bot works
    regardless of which side deploys first - see HANDOFF in the lobby repo.
    """
    if isinstance(value, bool):  # bool is an int subclass - reject it explicitly
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        try:
            return int(
                datetime.fromisoformat(value).replace(tzinfo=UTC).timestamp()
            )
        except ValueError:
            return None
    return None


def normalize_hashtag(tag: str) -> str:
    """Canonical form of a hashtag: no leading '#', lowercased, trimmed.

    Matches how the lobby's ``/api/rooms`` endpoint normalizes tags extracted from a room's
    description, so watched tags configured in Discord compare equal regardless of case or a
    leading '#'. ``"#MCLabSync"`` and ``"mclabsync"`` both become ``"mclabsync"``.
    """
    return tag.strip().lstrip("#").strip().lower()


# An archipelago.gg room link. Host-qualified on purpose: the lobby's own room pages are also
# ``/room/<id>``, so a bare "/room/…" pattern would happily match the lobby link in a description.
_AP_ROOM_URL_RE = re.compile(r"https?://(?:www\.)?archipelago\.gg/room/[A-Za-z0-9\-]+")


def extract_ap_room_url(text: str | None) -> str | None:
    """First archipelago.gg room link in a blob of text, or None."""
    if not text:
        return None
    match = _AP_ROOM_URL_RE.search(text)
    return match.group(0) if match else None


def room_page_url(base_url: str, room_id: str) -> str:
    """The human-facing lobby page for a room: ``<base>/room/<uuid>``.

    The lobby serves its web UI and its ``/api`` routes from the same host, so ``LOBBY_API_BASE``
    doubles as the site root (a staging base therefore yields staging links, which is what we
    want). This is the URL people need while a room is in signup - the archipelago.gg room doesn't
    exist yet at that point.
    """
    return f"{base_url.rstrip('/')}/room/{room_id}"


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
    """One room from ``GET /api/room/<uuid>``, fetched on demand rather than polled.

    Used for what the listing can't answer: the room's host/port (``server_info``), its YAML
    submissions (the ``/ap slot`` suggestion), and its archipelago.gg URL. Room *tracking* goes
    through the listing, which computes hashtags server-side - deliberately, so there is only one
    implementation of that rule and it is the lobby's.
    """

    id: str
    name: str | None
    server_info: ServerInfo | None  # only ever set for rooms hosted on the lobby itself
    author_id: int | None = None  # room creator's Discord user id
    yamls: list[LobbyYaml] = field(default_factory=list)
    # The organizer's archipelago.gg link. Gated server-side on admin token / author / having a
    # YAML in the room, and absent until they set one. This is how a lobby binding made by hand
    # (``/ap lobby <uuid>``, so no watcher-stored URL) still finds a host and port.
    room_url: str | None = None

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


@dataclass
class LobbyOpenRoom:
    """A currently-open lobby room as returned by ``GET /api/rooms`` (the poll listing).

    ``hashtags`` are parsed server-side from the room's description and normalized (no '#',
    lowercased). Kept intentionally lean - no yamls; fetch ``get_room(id)`` for slot detail.
    """

    id: str
    name: str | None
    description: str | None
    close_date: int | None  # Unix epoch seconds (UTC), or None
    locked: bool
    author_id: int | None
    hashtags: frozenset[str]
    # The archipelago.gg room, once the organizer has one. Preferred from the lobby's dedicated
    # Room URL field; until the lobby serializes it, read from a link in the description.
    room_url: str | None = None


class GuildStatus(StrEnum):
    """What the bot found about a YAML's owner, as ``POST /api/guild_checks`` takes it.

    The lobby rejects the whole request (422) on any other value, so this set must match its
    ``GuildCheckStatus`` exactly.
    """

    MEMBER = "member"  # in the server, screening passed
    NOT_MEMBER = "not_member"  # fetch_member -> 404 Unknown Member
    PENDING = "pending"  # a member who hasn't passed Membership Screening
    BOT_NOT_IN_GUILD = "bot_not_in_guild"  # can't check: the bot isn't in the server
    # Can't check: the room's author isn't in the server, and the bot won't tell anyone who is in
    # a server they aren't in themselves.
    AUTHOR_NOT_IN_GUILD = "author_not_in_guild"


@dataclass(frozen=True)
class GuildCheck:
    """One YAML ``GET /api/guild_checks`` asks the bot to check: is ``owner_id`` in ``guild_id``?"""

    yaml_id: str
    room_id: str
    guild_id: int
    owner_id: int
    room_author_id: int


@dataclass(frozen=True)
class GuildCheckResult:
    """The answer for one ``GuildCheck``. ``guild_id`` and ``owner_id`` echo the listing exactly:
    the lobby ignores a result about a server or owner the YAML no longer has."""

    yaml_id: str
    guild_id: int
    owner_id: int
    status: GuildStatus


class LobbyApiError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status  # the HTTP status, when the lobby answered at all


def _is_room(item: object) -> bool:
    return isinstance(item, dict) and bool(item.get("id"))


def _parse_open_room(item: dict) -> LobbyOpenRoom:
    """Build a LobbyOpenRoom from one ``/api/rooms`` entry (re-normalizing hashtags defensively)."""
    tags = {
        normalize_hashtag(h)
        for h in item.get("hashtags", [])
        if isinstance(h, str) and normalize_hashtag(h)
    }
    description = item.get("description")
    # The lobby has a dedicated room_url setting but doesn't serialize it yet; prefer it when it
    # appears, and meanwhile pick up a link pasted into the description. Empty string == unset.
    room_url = (item.get("room_url") or "").strip() or None
    return LobbyOpenRoom(
        id=str(item["id"]),
        name=item.get("name"),
        description=description,
        close_date=_coerce_epoch(item.get("close_date")),
        locked=bool(item.get("locked", False)),
        author_id=_as_int(item.get("author_id")),
        hashtags=frozenset(tags),
        room_url=room_url or extract_ap_room_url(description),
    )


def _parse_guild_check(item: object) -> GuildCheck | None:
    """One ``/api/guild_checks`` entry, or None if any field is missing or not an id."""
    if not isinstance(item, dict) or not item.get("yaml_id") or not item.get("room_id"):
        return None

    def snowflake(key: str) -> int | None:
        value = item.get(key)
        return None if isinstance(value, bool) else _as_int(value)

    guild_id, owner_id, room_author_id = (
        snowflake(k) for k in ("guild_id", "owner_id", "room_author_id")
    )
    if guild_id is None or owner_id is None or room_author_id is None:
        return None
    return GuildCheck(
        yaml_id=str(item["yaml_id"]),
        room_id=str(item["room_id"]),
        guild_id=guild_id,
        owner_id=owner_id,
        room_author_id=room_author_id,
    )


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
            room_url=data.get("room_url") or None,
        )

    async def list_open_rooms(self, closed_within: int = 0) -> list[LobbyOpenRoom]:
        """List open lobby rooms (admin-guarded ``GET /api/rooms``).

        ``closed_within`` additionally returns rooms that closed within that many seconds - the
        lobby closes a room before generation runs, so this is how a room stays visible long enough
        for its archipelago.gg URL to appear. The lobby clamps the window server-side; 0 means open
        rooms only.

        Requires the admin API key: without it the lobby redirects to login (HTTP 303) rather than
        returning JSON, so any non-200 is treated as an error. Redirects are NOT followed (httpx
        default), so a missing/bad key surfaces here instead of silently fetching an HTML page.
        """
        params = {"closed_within": closed_within} if closed_within else None
        data = await self._admin_json("GET", "/api/rooms", params=params)
        return [_parse_open_room(item) for item in data.get("rooms", []) if _is_room(item)]

    async def list_guild_checks(self, limit: int) -> list[GuildCheck]:
        """YAMLs to check against their room's Discord server (admin-guarded).

        Never-checked YAMLs come first, then checks older than an hour in rooms that are open or
        recently closed. A page of ``limit`` entries means there may be more. A lobby that predates
        the endpoint answers 404, raised as ``LobbyApiError`` with ``status=404``.
        """
        data = await self._admin_json("GET", "/api/guild_checks", params={"limit": limit})
        checks = []
        for item in data.get("checks", []):
            check = _parse_guild_check(item)
            if check is None:
                log.warning("lobby guild_checks: skipping malformed entry %r", item)
                continue
            checks.append(check)
        return checks

    async def post_guild_checks(self, results: list[GuildCheckResult]) -> int:
        """Send results for listed YAMLs; returns how many the lobby stored (deleted YAMLs and all
        but the last result per YAML are dropped). At most 1000 per request."""
        body = {
            "results": [
                {
                    "yaml_id": r.yaml_id,
                    "guild_id": r.guild_id,
                    "owner_id": r.owner_id,
                    "status": str(r.status),
                }
                for r in results
            ]
        }
        data = await self._admin_json("POST", "/api/guild_checks", json=body)
        return _as_int(data.get("stored")) or 0

    async def _admin_json(self, method: str, path: str, **kwargs) -> dict:
        """One admin-guarded request, returning its JSON object.

        Without a valid key the lobby redirects to login (HTTP 303) rather than returning JSON, so
        any non-200 is an error. Redirects are NOT followed (httpx default), so a missing/bad key
        surfaces here instead of silently fetching an HTML page.
        """
        what = f"lobby {method} {path}"
        try:
            resp = await self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise LobbyApiError(f"{what} failed: {exc}") from exc
        if resp.status_code != 200:
            raise LobbyApiError(
                f"{what} returned HTTP {resp.status_code} (check LOBBY_API_KEY / admin access)",
                status=resp.status_code,
            )
        try:
            data = resp.json()
        except ValueError as exc:
            raise LobbyApiError(f"{what} returned a non-JSON body", status=200) from exc
        if not isinstance(data, dict):
            raise LobbyApiError(f"{what} returned JSON that isn't an object", status=200)
        return data

    # Hook for a future lobby endpoint that could deliver the server password directly.
    # Not implemented server-side yet; see the Phase 1 "password provisioning gap".
    async def get_server_password(self, room_uuid: str) -> str | None:  # pragma: no cover
        return None
