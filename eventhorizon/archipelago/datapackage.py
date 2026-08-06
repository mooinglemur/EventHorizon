"""Archipelago data package: item/location id → name, cached per game.

A room's PrintJSON messages identify players, items and locations by **number**. Turning those into
something a human can read needs two things:

* per room - who each slot is (``Connected.players``) and what game they play
  (``Connected.slot_info``);
* per game - the item and location tables, which the server sends in a ``DataPackage`` packet on
  request and which are large (thousands of entries) and completely static for a given version.

So the tables are cached by ``(game, checksum)``. The checksum comes from ``RoomInfo`` and changes
whenever a game's table does, which makes the pair a content address: a cache hit is always current
and a stale entry is simply never asked for again. One process-wide store is shared across every
room, so the fifty threads following the same sync fetch each game once between them, and a disk
copy under the data dir carries that across restarts.

``NameIndex`` is the per-room view: the slot maps plus whichever games' tables it needs.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class GameData:
    """One game's id → name tables, the direction lookups actually go."""

    items: dict[int, str] = field(default_factory=dict)
    locations: dict[int, str] = field(default_factory=dict)


def parse_game_data(raw: object) -> GameData:
    """Read one game's entry from a ``DataPackage`` packet.

    The wire format is name → id (it is built for clients resolving names they were given); we want
    the reverse. Entries that aren't ``str: int`` are skipped rather than failing the whole game -
    a malformed table should cost that one name, not the room's whole feed.
    """
    if not isinstance(raw, dict):
        return GameData()
    return GameData(
        items=_reverse(raw.get("item_name_to_id")),
        locations=_reverse(raw.get("location_name_to_id")),
    )


def _reverse(table: object) -> dict[int, str]:
    if not isinstance(table, dict):
        return {}
    out: dict[int, str] = {}
    for name, ident in table.items():
        if isinstance(name, str) and isinstance(ident, int) and not isinstance(ident, bool):
            out[ident] = name
    return out


# Checksums are hex from the server, but this is a filename - don't trust it blindly.
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")


def _cache_name(game: str, checksum: str) -> str:
    return f"{_UNSAFE.sub('_', game)[:80]}.{_UNSAFE.sub('_', checksum)[:64]}.json"


class DataPackageStore:
    """Process-wide ``(game, checksum)`` → GameData cache, optionally persisted to disk.

    Constructed with no directory it is memory-only, which is what the tests use and what a bot with
    no writable data dir falls back to. Nothing here is invalidated: a new checksum is a new key, and
    old files are only ever inert.
    """

    def __init__(self, directory: str | Path | None = None) -> None:
        self._memory: dict[tuple[str, str], GameData] = {}
        self._dir: Path | None = None
        if directory is not None:
            path = Path(directory)
            try:
                path.mkdir(parents=True, exist_ok=True)
                self._dir = path
            except OSError as exc:
                log.warning("data package cache disabled (%s is not writable): %s", path, exc)

    def get(self, game: str, checksum: str) -> GameData | None:
        """The cached tables for this exact version of a game, or None if we have never seen it."""
        cached = self._memory.get((game, checksum))
        if cached is not None:
            return cached
        raw = self._read_disk(game, checksum)
        if raw is None:
            return None
        data = parse_game_data(raw)
        self._memory[(game, checksum)] = data
        return data

    def put(self, game: str, checksum: str, raw: object) -> GameData:
        """Store one game's table as it arrived on the wire, and return the parsed form."""
        data = parse_game_data(raw)
        self._memory[(game, checksum)] = data
        self._write_disk(game, checksum, raw)
        return data

    def missing(self, checksums: dict[str, str]) -> list[str]:
        """Which of these games we'd have to ask the server for. Sorted, so requests are stable."""
        return sorted(game for game, checksum in checksums.items() if self.get(game, checksum) is None)

    # -- disk ----------------------------------------------------------

    def _read_disk(self, game: str, checksum: str) -> object | None:
        if self._dir is None:
            return None
        path = self._dir / _cache_name(game, checksum)
        try:
            return json.loads(path.read_text())
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            # A truncated or unreadable cache file is worth one line and a refetch, not a crash.
            log.warning("ignoring unreadable data package cache %s: %s", path, exc)
            return None

    def _write_disk(self, game: str, checksum: str, raw: object) -> None:
        if self._dir is None:
            return
        path = self._dir / _cache_name(game, checksum)
        try:
            # Write-then-rename, so a crash mid-write can't leave a half file to be read back.
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(raw))
            tmp.replace(path)
        except (OSError, ValueError) as exc:
            log.warning("could not cache data package %s: %s", path, exc)


@dataclass
class NameIndex:
    """One room's view: who the slots are, and the tables for the games they play.

    Every lookup falls back to the number it was given. A feed line that says ``Item 42`` is worse
    than one that says ``Progressive Sword`` but far better than nothing, and the alternative -
    dropping the line, or waiting on a data package that may never arrive - loses information the
    room actually sent.
    """

    players: dict[int, str] = field(default_factory=dict)  # slot -> alias (else name)
    slot_games: dict[int, str] = field(default_factory=dict)  # slot -> game
    games: dict[str, GameData] = field(default_factory=dict)  # game -> tables

    def player_name(self, slot: object) -> str | None:
        ident = _as_int(slot)
        return self.players.get(ident) if ident is not None else None

    def item_name(self, item_id: object, slot: object) -> str | None:
        return self._lookup(item_id, slot, "items")

    def location_name(self, location_id: object, slot: object) -> str | None:
        return self._lookup(location_id, slot, "locations")

    def _lookup(self, ident: object, slot: object, table: str) -> str | None:
        """Resolve an id, preferring the table of the game that owns it.

        The owning slot is the authority - ids are only unique *within* a game - but a message can
        omit it, and games do not always overlap. So a miss falls back to scanning the tables we
        hold, which is what a human reading the log would do.
        """
        number = _as_int(ident)
        if number is None:
            return None
        game = self.slot_games.get(_as_int(slot)) if _as_int(slot) is not None else None
        if game is not None:
            owner = self.games.get(game)
            if owner is not None and number in getattr(owner, table):
                return getattr(owner, table)[number]
        for data in self.games.values():
            name = getattr(data, table).get(number)
            if name is not None:
                return name
        return None


def _as_int(value: object) -> int | None:
    """Ids arrive as ints or as numeric strings depending on where in a packet they sit."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None
