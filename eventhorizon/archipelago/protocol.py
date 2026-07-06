"""Helpers for the Archipelago network protocol (JSON-over-WebSocket).

See https://github.com/ArchipelagoMW/Archipelago/blob/main/docs/network%20protocol.md

The protocol is a stream of JSON arrays; each element is a packet object with a ``cmd`` field.
We implement only the small slice a spectating admin bot needs: read ``RoomInfo`` / ``PrintJSON``,
send ``Connect`` and ``Say`` (the transport for ``!admin`` commands).
"""

from __future__ import annotations

from typing import Any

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


def render_printjson(packet: dict[str, Any]) -> str:
    """Flatten a PrintJSON packet's ``data`` segments into plain text.

    PrintJSON carries a list of segments, each a dict that may have ``text`` (and typing info we
    don't need for a text relay). Older servers may send a plain ``text`` field instead.
    """
    data = packet.get("data")
    if isinstance(data, list):
        return "".join(str(seg.get("text", "")) for seg in data if isinstance(seg, dict))
    text = packet.get("text")
    return str(text) if text is not None else ""
