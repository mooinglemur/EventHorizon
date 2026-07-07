"""SQLite-backed store for per-thread room bindings (async, via aiosqlite)."""

from __future__ import annotations

import enum
import json
from dataclasses import dataclass, replace

import aiosqlite

# Per-guild id-set settings, stored as JSON under "<prefix><guild_id>":
#   privileged_role_ids:<guild_id>  -> role ids allowed to use /ap   (runtime, via /ap grant)
#   guild_admins:<guild_id>         -> user ids who administer the bot in that guild
_PRIVILEGED_ROLES_PREFIX = "privileged_role_ids:"
_GUILD_ADMINS_PREFIX = "guild_admins:"


class Source(str, enum.Enum):
    """Where a thread's room coordinates come from."""

    LOBBY = "lobby"  # ionium lobby room UUID; host/port via lobby API
    URL = "url"  # archipelago.gg/room/<key> link; host/port via scrape
    MANUAL = "manual"  # fixed host:port entered by hand


class Status(str, enum.Enum):
    """Connection lifecycle state for a bound thread."""

    PENDING = "pending"  # bound, but the room is not live yet (no host/port)
    LIVE = "live"  # connected and admin-authenticated
    DISCONNECTED = "disconnected"  # was live, currently retrying/backing off


@dataclass
class Binding:
    thread_id: int
    guild_id: int
    source: Source
    lobby_room_id: str | None = None
    room_url: str | None = None
    slot_name: str | None = None
    host: str | None = None
    port: int | None = None
    server_password_enc: str | None = None
    status: Status = Status.PENDING

    @classmethod
    def from_row(cls, row: aiosqlite.Row) -> "Binding":
        return cls(
            thread_id=row["thread_id"],
            guild_id=row["guild_id"],
            source=Source(row["source"]),
            lobby_room_id=row["lobby_room_id"],
            room_url=row["room_url"],
            slot_name=row["slot_name"],
            host=row["host"],
            port=row["port"],
            server_password_enc=row["server_password_enc"],
            status=Status(row["status"]),
        )


_SCHEMA = """
CREATE TABLE IF NOT EXISTS thread_bindings (
    thread_id           INTEGER PRIMARY KEY,
    guild_id            INTEGER NOT NULL,
    source              TEXT    NOT NULL,
    lobby_room_id       TEXT,
    room_url            TEXT,
    slot_name           TEXT,
    host                TEXT,
    port                INTEGER,
    server_password_enc TEXT,
    status              TEXT    NOT NULL DEFAULT 'pending',
    created_at          TEXT    NOT NULL DEFAULT (datetime('now')),
    updated_at          TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class BindingStore:
    """Async CRUD over the thread_bindings table."""

    def __init__(self, path: str) -> None:
        self._path = path
        self._db: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self._db = await aiosqlite.connect(self._path)
        self._db.row_factory = aiosqlite.Row
        await self._db.executescript(_SCHEMA)
        await self._db.commit()

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    @property
    def _conn(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("BindingStore.connect() was not called")
        return self._db

    async def upsert(self, binding: Binding) -> None:
        """Insert or replace a binding, refreshing updated_at."""
        await self._conn.execute(
            """
            INSERT INTO thread_bindings
                (thread_id, guild_id, source, lobby_room_id, room_url, slot_name,
                 host, port, server_password_enc, status, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
            ON CONFLICT(thread_id) DO UPDATE SET
                guild_id            = excluded.guild_id,
                source              = excluded.source,
                lobby_room_id       = excluded.lobby_room_id,
                room_url            = excluded.room_url,
                slot_name           = excluded.slot_name,
                host                = excluded.host,
                port                = excluded.port,
                server_password_enc = excluded.server_password_enc,
                status              = excluded.status,
                updated_at          = datetime('now')
            """,
            (
                binding.thread_id,
                binding.guild_id,
                binding.source.value,
                binding.lobby_room_id,
                binding.room_url,
                binding.slot_name,
                binding.host,
                binding.port,
                binding.server_password_enc,
                binding.status.value,
            ),
        )
        await self._conn.commit()

    async def get(self, thread_id: int) -> Binding | None:
        async with self._conn.execute(
            "SELECT * FROM thread_bindings WHERE thread_id = ?", (thread_id,)
        ) as cur:
            row = await cur.fetchone()
        return Binding.from_row(row) if row else None

    async def all(self) -> list[Binding]:
        async with self._conn.execute("SELECT * FROM thread_bindings") as cur:
            rows = await cur.fetchall()
        return [Binding.from_row(r) for r in rows]

    async def delete(self, thread_id: int) -> bool:
        cur = await self._conn.execute(
            "DELETE FROM thread_bindings WHERE thread_id = ?", (thread_id,)
        )
        await self._conn.commit()
        return cur.rowcount > 0

    async def set_status(self, thread_id: int, status: Status) -> None:
        await self._conn.execute(
            "UPDATE thread_bindings SET status = ?, updated_at = datetime('now') "
            "WHERE thread_id = ?",
            (status.value, thread_id),
        )
        await self._conn.commit()

    async def set_host_port(self, thread_id: int, host: str, port: int) -> None:
        """Record the last-resolved coordinates (they can change on re-host)."""
        await self._conn.execute(
            "UPDATE thread_bindings SET host = ?, port = ?, updated_at = datetime('now') "
            "WHERE thread_id = ?",
            (host, port, thread_id),
        )
        await self._conn.commit()

    async def set_password(self, thread_id: int, server_password_enc: str | None) -> None:
        await self._conn.execute(
            "UPDATE thread_bindings SET server_password_enc = ?, updated_at = datetime('now') "
            "WHERE thread_id = ?",
            (server_password_enc, thread_id),
        )
        await self._conn.commit()

    async def set_slot_name(self, thread_id: int, slot_name: str) -> None:
        await self._conn.execute(
            "UPDATE thread_bindings SET slot_name = ?, updated_at = datetime('now') "
            "WHERE thread_id = ?",
            (slot_name, thread_id),
        )
        await self._conn.commit()

    # -- settings (key/value) --------------------------------------------

    async def get_setting(self, key: str) -> str | None:
        async with self._conn.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ) as cur:
            row = await cur.fetchone()
        return row["value"] if row else None

    async def set_setting(self, key: str, value: str) -> None:
        await self._conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        await self._conn.commit()

    # -- per-guild id sets (generic over a key prefix) -------------------

    async def _get_guild_id_set(self, prefix: str, guild_id: int) -> set[int] | None:
        raw = await self.get_setting(f"{prefix}{guild_id}")
        return {int(x) for x in json.loads(raw)} if raw is not None else None

    async def _set_guild_id_set(self, prefix: str, guild_id: int, ids: set[int]) -> None:
        await self.set_setting(f"{prefix}{guild_id}", json.dumps(sorted(ids)))

    async def _get_all_guild_id_sets(self, prefix: str) -> dict[int, set[int]]:
        async with self._conn.execute(
            "SELECT key, value FROM settings WHERE key LIKE ?", (prefix + "%",)
        ) as cur:
            rows = await cur.fetchall()
        return {
            int(row["key"][len(prefix):]): {int(x) for x in json.loads(row["value"])}
            for row in rows
        }

    # privileged roles (per guild)
    async def get_privileged_role_ids(self, guild_id: int) -> set[int] | None:
        return await self._get_guild_id_set(_PRIVILEGED_ROLES_PREFIX, guild_id)

    async def set_privileged_role_ids(self, guild_id: int, ids: set[int]) -> None:
        await self._set_guild_id_set(_PRIVILEGED_ROLES_PREFIX, guild_id, ids)

    async def get_all_privileged_role_ids(self) -> dict[int, set[int]]:
        return await self._get_all_guild_id_sets(_PRIVILEGED_ROLES_PREFIX)

    # per-guild bot admins (users)
    async def get_guild_admin_ids(self, guild_id: int) -> set[int] | None:
        return await self._get_guild_id_set(_GUILD_ADMINS_PREFIX, guild_id)

    async def set_guild_admin_ids(self, guild_id: int, ids: set[int]) -> None:
        await self._set_guild_id_set(_GUILD_ADMINS_PREFIX, guild_id, ids)

    async def get_all_guild_admin_ids(self) -> dict[int, set[int]]:
        return await self._get_all_guild_id_sets(_GUILD_ADMINS_PREFIX)


def with_updates(binding: Binding, **changes) -> Binding:
    """Return a copy of a binding with fields replaced (convenience for cogs)."""
    return replace(binding, **changes)
