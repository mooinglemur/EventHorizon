"""PostgreSQL-backed store for per-thread room bindings (async, via asyncpg)."""

from __future__ import annotations

import asyncio
import enum
import json
import logging
from dataclasses import dataclass, replace

import asyncpg

log = logging.getLogger(__name__)

# Per-guild id-set settings, stored as JSON under "<prefix><guild_id>":
#   privileged_role_ids:<guild_id>  -> role ids allowed to use /ap        (runtime, via /ap grant)
#   guild_admins:<guild_id>         -> user ids who administer the bot in that guild
#   allowed_channel_ids:<guild_id>  -> forum channel ids where /ap may operate (via
#                                      /ap access channel_add; empty/unset -> allowed in any thread)
#   watched_hashtags:<guild_id>     -> lobby hashtags (strings) this guild watches for auto-tracking
#                                      (via /ap watch add; empty/unset -> watches nothing)
#   lobby_target:<guild_id>         -> JSON {channel_id, ping_role_id}: where the watcher opens
#                                      auto-threads and which role (if any) it pings
_PRIVILEGED_ROLES_PREFIX = "privileged_role_ids:"
_GUILD_ADMINS_PREFIX = "guild_admins:"
_ALLOWED_CHANNELS_PREFIX = "allowed_channel_ids:"
_WATCHED_HASHTAGS_PREFIX = "watched_hashtags:"
_LOBBY_TARGET_PREFIX = "lobby_target:"


@dataclass(frozen=True)
class LobbyTarget:
    """Per-guild destination for watcher auto-threads: the channel and an optional ping role."""

    channel_id: int | None = None
    ping_role_id: int | None = None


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
    # server_password_enc = the ADMIN password (host.yaml server_options.server_password, used for
    # !admin login). connect_password_enc = the JOIN password (host.yaml server_options.password).
    server_password_enc: str | None = None
    connect_password_enc: str | None = None
    feed_mode: str = "off"  # what room activity to relay into the thread ("off" by default)
    closed: bool = False  # admin-closed: keep the binding but stop connecting until reopened
    status: Status = Status.PENDING
    # Phase 2 auto-thread bookkeeping. ``auto_created`` marks a thread the lobby watcher opened (and
    # therefore may maintain the title/lifecycle post on). ``managed_message_id`` is the bot's
    # top-of-thread post it re-edits on lifecycle changes. ``close_at`` is the last-seen lobby
    # close time (Unix epoch seconds) used to detect closing-time changes and shown in the post.
    auto_created: bool = False
    managed_message_id: int | None = None
    close_at: int | None = None

    @classmethod
    def from_row(cls, row: asyncpg.Record) -> "Binding":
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
            connect_password_enc=row["connect_password_enc"],
            feed_mode=row["feed_mode"],
            closed=row["closed"],
            status=Status(row["status"]),
            auto_created=row["auto_created"],
            managed_message_id=row["managed_message_id"],
            close_at=row["close_at"],
        )


_SCHEMA = """
CREATE TABLE IF NOT EXISTS thread_bindings (
    thread_id            BIGINT PRIMARY KEY,
    guild_id             BIGINT NOT NULL,
    source               TEXT NOT NULL,
    lobby_room_id        TEXT,
    room_url             TEXT,
    slot_name            TEXT,
    host                 TEXT,
    port                 INTEGER,
    server_password_enc  TEXT,
    connect_password_enc TEXT,
    feed_mode            TEXT NOT NULL DEFAULT 'off',
    closed               BOOLEAN NOT NULL DEFAULT FALSE,
    status               TEXT NOT NULL DEFAULT 'pending',
    auto_created         BOOLEAN NOT NULL DEFAULT FALSE,
    managed_message_id   BIGINT,
    close_at             BIGINT,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- At most one thread per (guild, lobby room) so the watcher's auto-thread flow can't double-create.
-- Partial: only rows that actually carry a lobby UUID are constrained.
CREATE UNIQUE INDEX IF NOT EXISTS thread_bindings_guild_lobby_room
    ON thread_bindings (guild_id, lobby_room_id)
    WHERE lobby_room_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class BindingStore:
    """Async CRUD over the thread_bindings table, on a PostgreSQL connection pool."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._pool: asyncpg.Pool | None = None

    async def connect(self, *, retries: int = 15, delay: float = 2.0) -> None:
        """Open the pool (waiting for a starting-up sidecar), create tables, run migrations."""
        last_exc: Exception | None = None
        for attempt in range(1, retries + 1):
            try:
                self._pool = await asyncpg.create_pool(self._dsn, min_size=1, max_size=10)
                break
            except (OSError, asyncpg.PostgresError) as exc:  # DB not up / still starting
                last_exc = exc
                log.warning("postgres not ready (attempt %d/%d): %s", attempt, retries, exc)
                await asyncio.sleep(delay)
        if self._pool is None:
            raise RuntimeError(f"could not connect to postgres at {self._dsn!r}: {last_exc}")
        await self._pool.execute(_SCHEMA)
        await self._migrate()

    async def _migrate(self) -> None:
        """Apply additive schema migrations for databases created by an older schema.

        Fresh databases already get the full current schema from ``_SCHEMA``; these steps only
        matter for databases created by an older schema.
        """
        # Phase 2 auto-thread bookkeeping (added after the initial release).
        await self._add_column_if_missing(
            "thread_bindings", "auto_created", "BOOLEAN NOT NULL DEFAULT FALSE"
        )
        await self._add_column_if_missing("thread_bindings", "managed_message_id", "BIGINT")
        await self._add_column_if_missing("thread_bindings", "close_at", "BIGINT")
        await self._db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS thread_bindings_guild_lobby_room "
            "ON thread_bindings (guild_id, lobby_room_id) WHERE lobby_room_id IS NOT NULL"
        )

    async def _add_column_if_missing(self, table: str, column: str, decl: str) -> None:
        """Idempotently add a column (for additive migrations).

        Table/column/decl are internal constants, not user input — safe to interpolate.
        """
        await self._db.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {decl}")

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    @property
    def _db(self) -> asyncpg.Pool:
        if self._pool is None:
            raise RuntimeError("BindingStore.connect() was not called")
        return self._pool

    async def upsert(self, binding: Binding) -> None:
        """Insert or replace a binding, refreshing updated_at."""
        await self._db.execute(
            """
            INSERT INTO thread_bindings
                (thread_id, guild_id, source, lobby_room_id, room_url, slot_name,
                 host, port, server_password_enc, connect_password_enc, feed_mode, closed,
                 status, auto_created, managed_message_id, close_at, updated_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, now())
            ON CONFLICT (thread_id) DO UPDATE SET
                guild_id             = EXCLUDED.guild_id,
                source               = EXCLUDED.source,
                lobby_room_id        = EXCLUDED.lobby_room_id,
                room_url             = EXCLUDED.room_url,
                slot_name            = EXCLUDED.slot_name,
                host                 = EXCLUDED.host,
                port                 = EXCLUDED.port,
                server_password_enc  = EXCLUDED.server_password_enc,
                connect_password_enc = EXCLUDED.connect_password_enc,
                feed_mode            = EXCLUDED.feed_mode,
                closed               = EXCLUDED.closed,
                status               = EXCLUDED.status,
                auto_created         = EXCLUDED.auto_created,
                managed_message_id   = EXCLUDED.managed_message_id,
                close_at             = EXCLUDED.close_at,
                updated_at           = now()
            """,
            binding.thread_id,
            binding.guild_id,
            binding.source.value,
            binding.lobby_room_id,
            binding.room_url,
            binding.slot_name,
            binding.host,
            binding.port,
            binding.server_password_enc,
            binding.connect_password_enc,
            binding.feed_mode,
            binding.closed,
            binding.status.value,
            binding.auto_created,
            binding.managed_message_id,
            binding.close_at,
        )

    async def get(self, thread_id: int) -> Binding | None:
        row = await self._db.fetchrow(
            "SELECT * FROM thread_bindings WHERE thread_id = $1", thread_id
        )
        return Binding.from_row(row) if row else None

    async def get_by_lobby_room(self, guild_id: int, lobby_room_id: str) -> Binding | None:
        """Reverse lookup: the thread bound to a lobby room UUID in a guild (auto-thread dedupe)."""
        row = await self._db.fetchrow(
            "SELECT * FROM thread_bindings WHERE guild_id = $1 AND lobby_room_id = $2",
            guild_id, lobby_room_id,
        )
        return Binding.from_row(row) if row else None

    async def all(self) -> list[Binding]:
        rows = await self._db.fetch("SELECT * FROM thread_bindings")
        return [Binding.from_row(r) for r in rows]

    async def set_managed_post(
        self, thread_id: int, message_id: int | None, close_at: int | None
    ) -> None:
        """Record the bot's maintained top-of-thread post and the close time it currently shows."""
        await self._db.execute(
            "UPDATE thread_bindings SET managed_message_id = $1, close_at = $2, updated_at = now() "
            "WHERE thread_id = $3",
            message_id, close_at, thread_id,
        )

    async def delete(self, thread_id: int) -> bool:
        row = await self._db.fetchrow(
            "DELETE FROM thread_bindings WHERE thread_id = $1 RETURNING thread_id", thread_id
        )
        return row is not None

    async def reset_live_status(self) -> None:
        """On startup nothing is connected — demote any persisted 'live' to 'disconnected'."""
        await self._db.execute(
            "UPDATE thread_bindings SET status = $1 WHERE status = $2",
            Status.DISCONNECTED.value, Status.LIVE.value,
        )

    async def set_status(self, thread_id: int, status: Status) -> None:
        await self._db.execute(
            "UPDATE thread_bindings SET status = $1, updated_at = now() WHERE thread_id = $2",
            status.value, thread_id,
        )

    async def set_host_port(self, thread_id: int, host: str, port: int) -> None:
        """Record the last-resolved coordinates (they can change on re-host)."""
        await self._db.execute(
            "UPDATE thread_bindings SET host = $1, port = $2, updated_at = now() "
            "WHERE thread_id = $3",
            host, port, thread_id,
        )

    async def set_admin_password(self, thread_id: int, server_password_enc: str | None) -> None:
        """Set the !admin login password (host.yaml server_password)."""
        await self._db.execute(
            "UPDATE thread_bindings SET server_password_enc = $1, updated_at = now() "
            "WHERE thread_id = $2",
            server_password_enc, thread_id,
        )

    async def set_connect_password(self, thread_id: int, connect_password_enc: str | None) -> None:
        """Set the join/connect password (host.yaml password)."""
        await self._db.execute(
            "UPDATE thread_bindings SET connect_password_enc = $1, updated_at = now() "
            "WHERE thread_id = $2",
            connect_password_enc, thread_id,
        )

    async def set_feed_mode(self, thread_id: int, mode: str) -> None:
        await self._db.execute(
            "UPDATE thread_bindings SET feed_mode = $1, updated_at = now() WHERE thread_id = $2",
            mode, thread_id,
        )

    async def set_closed(self, thread_id: int, closed: bool) -> None:
        await self._db.execute(
            "UPDATE thread_bindings SET closed = $1, updated_at = now() WHERE thread_id = $2",
            closed, thread_id,
        )

    async def set_slot_name(self, thread_id: int, slot_name: str) -> None:
        await self._db.execute(
            "UPDATE thread_bindings SET slot_name = $1, updated_at = now() WHERE thread_id = $2",
            slot_name, thread_id,
        )

    # -- settings (key/value) --------------------------------------------

    async def get_setting(self, key: str) -> str | None:
        return await self._db.fetchval("SELECT value FROM settings WHERE key = $1", key)

    async def set_setting(self, key: str, value: str) -> None:
        await self._db.execute(
            "INSERT INTO settings (key, value) VALUES ($1, $2) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            key, value,
        )

    # -- per-guild id sets (generic over a key prefix) -------------------

    async def _get_guild_id_set(self, prefix: str, guild_id: int) -> set[int] | None:
        raw = await self.get_setting(f"{prefix}{guild_id}")
        return {int(x) for x in json.loads(raw)} if raw is not None else None

    async def _set_guild_id_set(self, prefix: str, guild_id: int, ids: set[int]) -> None:
        await self.set_setting(f"{prefix}{guild_id}", json.dumps(sorted(ids)))

    async def _get_all_guild_id_sets(self, prefix: str) -> dict[int, set[int]]:
        rows = await self._db.fetch(
            "SELECT key, value FROM settings WHERE key LIKE $1", prefix + "%"
        )
        return {
            int(row["key"][len(prefix):]): {int(x) for x in json.loads(row["value"])}
            for row in rows
        }

    # -- per-guild string sets (generic over a key prefix) ---------------

    async def _get_guild_str_set(self, prefix: str, guild_id: int) -> set[str] | None:
        raw = await self.get_setting(f"{prefix}{guild_id}")
        return {str(x) for x in json.loads(raw)} if raw is not None else None

    async def _set_guild_str_set(self, prefix: str, guild_id: int, values: set[str]) -> None:
        await self.set_setting(f"{prefix}{guild_id}", json.dumps(sorted(values)))

    async def _get_all_guild_str_sets(self, prefix: str) -> dict[int, set[str]]:
        rows = await self._db.fetch(
            "SELECT key, value FROM settings WHERE key LIKE $1", prefix + "%"
        )
        return {
            int(row["key"][len(prefix):]): {str(x) for x in json.loads(row["value"])}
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

    # allowed forum channels (per guild): where /ap may operate. Empty/unset == any thread.
    async def get_allowed_channel_ids(self, guild_id: int) -> set[int] | None:
        return await self._get_guild_id_set(_ALLOWED_CHANNELS_PREFIX, guild_id)

    async def set_allowed_channel_ids(self, guild_id: int, ids: set[int]) -> None:
        await self._set_guild_id_set(_ALLOWED_CHANNELS_PREFIX, guild_id, ids)

    async def get_all_allowed_channel_ids(self) -> dict[int, set[int]]:
        return await self._get_all_guild_id_sets(_ALLOWED_CHANNELS_PREFIX)

    # watched lobby hashtags (per guild): normalized tag strings (no '#'). Empty/unset == none.
    async def get_watched_hashtags(self, guild_id: int) -> set[str] | None:
        return await self._get_guild_str_set(_WATCHED_HASHTAGS_PREFIX, guild_id)

    async def set_watched_hashtags(self, guild_id: int, tags: set[str]) -> None:
        await self._set_guild_str_set(_WATCHED_HASHTAGS_PREFIX, guild_id, tags)

    async def get_all_watched_hashtags(self) -> dict[int, set[str]]:
        return await self._get_all_guild_str_sets(_WATCHED_HASHTAGS_PREFIX)

    # -- per-guild lobby auto-thread target (scalar config: channel + optional ping role) -----

    async def set_lobby_target(
        self, guild_id: int, channel_id: int | None, ping_role_id: int | None
    ) -> None:
        await self.set_setting(
            f"{_LOBBY_TARGET_PREFIX}{guild_id}",
            json.dumps({"channel_id": channel_id, "ping_role_id": ping_role_id}),
        )

    async def get_all_lobby_targets(self) -> dict[int, LobbyTarget]:
        rows = await self._db.fetch(
            "SELECT key, value FROM settings WHERE key LIKE $1", _LOBBY_TARGET_PREFIX + "%"
        )
        out: dict[int, LobbyTarget] = {}
        for row in rows:
            data = json.loads(row["value"])
            gid = int(row["key"][len(_LOBBY_TARGET_PREFIX):])
            out[gid] = LobbyTarget(
                channel_id=data.get("channel_id"), ping_role_id=data.get("ping_role_id")
            )
        return out


def with_updates(binding: Binding, **changes) -> Binding:
    """Return a copy of a binding with fields replaced (convenience for cogs)."""
    return replace(binding, **changes)
