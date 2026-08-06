"""Helpers for the Archipelago network protocol (JSON-over-WebSocket).

See https://github.com/ArchipelagoMW/Archipelago/blob/main/docs/network%20protocol.md

The protocol is a stream of JSON arrays; each element is a packet object with a ``cmd`` field.
We implement only the small slice a spectating admin bot needs: read ``RoomInfo`` / ``PrintJSON``,
send ``Connect`` and ``Say`` (the transport for ``!admin`` commands).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .datapackage import NameIndex

# Archipelago network protocol version we advertise in Connect. Servers are tolerant of the
# minor/build fields; major must be compatible. 0.5.x is widely deployed.
NETWORK_VERSION = {"major": 0, "minor": 5, "build": 0, "class": "Version"}

# items_handling flag: 0 == receive nothing (we are a spectator, not a real slot).
ITEMS_HANDLING_NONE = 0

# Tags that mark a connection as a non-player text/spectator client.
SPECTATOR_TAGS = ["AP", "TextOnly"]


def connect_packet(
    *,
    name: str,
    password: str | None,
    uuid: str,
    game: str = "",
    tags: list[str] | None = None,
    items_handling: int = ITEMS_HANDLING_NONE,
) -> dict[str, Any]:
    """Build a Connect packet for a spectating client."""
    return {
        "cmd": "Connect",
        "password": password or "",
        "game": game,
        "name": name,
        "uuid": uuid,
        "version": NETWORK_VERSION,
        "items_handling": items_handling,
        "tags": list(tags if tags is not None else SPECTATOR_TAGS),
        "slot_data": False,
    }


def get_data_package_packet(games: list[str]) -> dict[str, Any]:
    """Ask for the item/location tables of specific games.

    Always scoped to a game list. An unscoped GetDataPackage returns *every* game the server knows -
    megabytes of tables for games nobody in the room plays.
    """
    return {"cmd": "GetDataPackage", "games": list(games)}


def room_metadata(room_info: dict[str, Any]) -> dict[str, str]:
    """The game → data-package checksum map from RoomInfo, i.e. what to look up in the cache."""
    checksums = room_info.get("datapackage_checksums")
    if not isinstance(checksums, dict):
        return {}
    return {
        game: checksum
        for game, checksum in checksums.items()
        if isinstance(game, str) and isinstance(checksum, str)
    }


def slot_maps(connected: dict[str, Any]) -> tuple[dict[int, str], dict[int, str]]:
    """``(slot → display name, slot → game)`` out of a Connected packet.

    An **alias** wins over the name: it is what the room itself calls that player, so it's what the
    feed should. ``slot_info`` is keyed by stringified slot numbers on the wire.
    """
    players: dict[int, str] = {}
    for entry in connected.get("players") or []:
        if not isinstance(entry, dict):
            continue
        slot = entry.get("slot")
        label = entry.get("alias") or entry.get("name")
        if isinstance(slot, int) and isinstance(label, str) and label:
            players[slot] = label

    games: dict[int, str] = {}
    info = connected.get("slot_info")
    if isinstance(info, dict):
        for slot_key, entry in info.items():
            if not isinstance(entry, dict):
                continue
            game = entry.get("game")
            try:
                slot = int(slot_key)
            except (TypeError, ValueError):
                continue
            if isinstance(game, str) and game:
                games[slot] = game
    return players, games


def say_packet(text: str) -> dict[str, Any]:
    """Build a Say packet. Text beginning with ``!`` is routed to the server's command handler."""
    return {"cmd": "Say", "text": text}


def admin_login_text(password: str) -> str:
    return f"!admin login {password}"


def admin_command_text(command: str) -> str:
    """Wrap a server console command (e.g. ``/release``) as a remote ``!admin`` command."""
    command = command.strip()
    if not command.startswith("/"):
        command = "/" + command
    return f"!admin {command}"


def render_printjson(packet: dict[str, Any], names: NameIndex | None = None) -> str:
    """Flatten a PrintJSON packet's ``data`` segments into plain text.

    PrintJSON carries a list of segments, each a dict with ``text`` and an optional ``type`` saying
    what that text *is*. For the id-bearing types the text is a bare number - ``"3"``, not "Zelda" -
    so without ``names`` a relayed line reads "3 sent 60022 to 5". ``names`` resolves those against
    the room's slots and data package; anything it can't place keeps the number it came with.

    Older servers may send a plain ``text`` field instead of segments.
    """
    data = packet.get("data")
    if isinstance(data, list):
        return "".join(_render_segment(seg, names) for seg in data if isinstance(seg, dict))
    text = packet.get("text")
    return str(text) if text is not None else ""


def _render_segment(segment: dict[str, Any], names: NameIndex | None) -> str:
    raw = str(segment.get("text", ""))
    if names is None:
        return raw
    kind = segment.get("type")
    # `player` names the slot that *owns* the id, which is what picks the game to look it up in.
    owner = segment.get("player")
    if kind == "player_id":
        return names.player_name(raw) or raw
    if kind == "item_id":
        return names.item_name(raw, owner) or raw
    if kind == "location_id":
        return names.location_name(raw, owner) or raw
    # player_name / item_name / location_name / entrance_name / colour / plain text are already
    # human-readable - the server resolved them for us.
    return raw


@dataclass
class FeedEvent:
    """A relayable PrintJSON line, with the metadata needed to filter it."""

    type: str  # PrintJSON 'type' (Chat, Hint, Join, Release, …); "" if absent
    text: str  # rendered human-readable text


def parse_feed_event(packet: dict[str, Any], names: NameIndex | None = None) -> FeedEvent | None:
    """Parse a PrintJSON packet into a FeedEvent, or None if there's nothing to relay."""
    if packet.get("cmd") != "PrintJSON":
        return None
    text = render_printjson(packet, names)
    if not text:
        return None
    return FeedEvent(type=packet.get("type") or "", text=text)
