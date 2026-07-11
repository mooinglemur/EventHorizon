"""discord.py bot wiring: intents, cog loading, role-based command gating, feed relay."""

from __future__ import annotations

import logging

import discord
from discord.ext import commands

from .archipelago.resolver import Resolver
from .archipelago.supervisor import Supervisor
from .config import Config
from .crypto import SecretBox
from .db import BindingStore
from .lobby_api import LobbyClient
from .lobby_watcher import LobbyWatcher, WatchEvent

log = logging.getLogger(__name__)


class EventHorizonBot(commands.Bot):
    def __init__(self, config: Config) -> None:
        intents = discord.Intents.default()
        intents.message_content = True  # needed to read posts for auto-detect
        super().__init__(command_prefix=commands.when_mentioned, intents=intents)

        self.config = config
        self.secrets = SecretBox(config.fernet_key)
        self.store = BindingStore(config.database_url)
        # Per-guild permission state, loaded from the DB in setup_hook.
        self.guild_admin_ids: dict[int, set[int]] = {}       # users who administer the bot per guild
        self.privileged_role_ids: dict[int, set[int]] = {}   # roles allowed to use /ap per guild
        self.allowed_channel_ids: dict[int, set[int]] = {}   # forum channels /ap may operate in
        #                                                      (empty for a guild == any thread)
        self.watched_hashtags: dict[int, set[str]] = {}      # lobby hashtags each guild auto-tracks
        self.lobby = LobbyClient(config.lobby_api_base, config.lobby_api_key)
        self.resolver = Resolver(self.lobby, self.secrets)
        self.supervisor = Supervisor(
            store=self.store,
            resolver=self.resolver,
            feed_sink=self._relay_to_thread,
        )
        self.lobby_watcher = LobbyWatcher(
            lobby=self.lobby,
            watched_provider=lambda: self.watched_hashtags,
            on_event=self._on_lobby_event,
            interval=config.lobby_poll_seconds,
        )

    # -- lifecycle --------------------------------------------------------

    async def setup_hook(self) -> None:
        await self.store.connect()
        await self._load_permissions()
        from .cogs.ap import APCog

        await self.add_cog(APCog(self))

        # Global sync: /ap is available in every guild the bot is invited to. (First publish can
        # take up to ~1h to propagate; subsequent syncs are near-instant.)
        await self.tree.sync()

        await self.supervisor.rehydrate()
        self._start_lobby_watcher()

    def _start_lobby_watcher(self) -> None:
        """Start the lobby poll loop, unless disabled or unusable (no API key)."""
        if self.config.lobby_poll_seconds <= 0:
            log.info("lobby watcher disabled (AP_LOBBY_POLL_SECONDS <= 0)")
            return
        if not self.config.lobby_api_key:
            log.warning(
                "lobby watcher not started: no LOBBY_API_KEY (GET /api/rooms is admin-guarded)"
            )
            return
        self.lobby_watcher.start()

    async def on_ready(self) -> None:
        log.info(
            "logged in as %s (id=%s); active in %d guild(s): %s",
            self.user,
            getattr(self.user, "id", "?"),
            len(self.guilds),
            ", ".join(f"{g.name}({g.id})" for g in self.guilds) or "(none)",
        )
        # Guilds joined while the bot was offline (or before this feature) get their initial admin now.
        for guild in self.guilds:
            await self._bootstrap_guild_admin(guild)

    async def on_guild_join(self, guild: discord.Guild) -> None:
        log.info("joined guild %s (%s)", guild.name, guild.id)
        await self._bootstrap_guild_admin(guild)

    async def on_guild_remove(self, guild: discord.Guild) -> None:
        # Left/kicked. Persisted per-guild settings & bindings are kept (harmless if re-invited).
        log.info("removed from guild %s (%s)", guild.name, guild.id)

    async def close(self) -> None:
        await self.lobby_watcher.stop()
        await self.supervisor.shutdown()
        await self.resolver.close()
        await self.lobby.close()
        await self.store.close()
        await super().close()

    # -- permissions ------------------------------------------------------

    async def _load_permissions(self) -> None:
        """Load persisted per-guild admins, privileged roles, and channel allowlists from the DB."""
        self.guild_admin_ids = await self.store.get_all_guild_admin_ids()
        self.privileged_role_ids = await self.store.get_all_privileged_role_ids()
        self.allowed_channel_ids = await self.store.get_all_allowed_channel_ids()
        self.watched_hashtags = await self.store.get_all_watched_hashtags()

    def is_super_admin(self, member: discord.abc.User) -> bool:
        """True for the (optional) global super-admins (AP_SUPER_ADMIN_IDS)."""
        return member.id in self.config.super_admin_ids

    def is_guild_admin(self, member: discord.abc.User, guild_id: int | None) -> bool:
        """True for a super-admin or a per-guild bot admin. Admins manage roles and other admins."""
        if self.is_super_admin(member):
            return True
        if guild_id is None:
            return False
        admins = self.guild_admin_ids.get(guild_id)
        return bool(admins and member.id in admins)

    def is_privileged(self, member: discord.abc.User, guild_id: int | None) -> bool:
        """True if the user is a guild admin (or super-admin) or holds a privileged role here."""
        if self.is_guild_admin(member, guild_id):
            return True
        if guild_id is None:
            return False
        allowed = self.privileged_role_ids.get(guild_id)
        if not allowed:
            return False
        roles = getattr(member, "roles", [])
        return any(r.id in allowed for r in roles)

    async def add_privileged_role(self, guild_id: int, role_id: int) -> None:
        roles = self.privileged_role_ids.setdefault(guild_id, set())
        roles.add(role_id)
        await self.store.set_privileged_role_ids(guild_id, roles)

    async def remove_privileged_role(self, guild_id: int, role_id: int) -> None:
        roles = self.privileged_role_ids.get(guild_id)
        if not roles:
            return
        roles.discard(role_id)
        await self.store.set_privileged_role_ids(guild_id, roles)

    def is_channel_allowed(self, guild_id: int | None, channel_id: int | None) -> bool:
        """True if /ap may operate in this channel. Empty allowlist for a guild == any thread.

        ``channel_id`` is the thread's parent channel (the forum channel). A guild with no configured
        allowlist is unrestricted, so existing installs keep working until an admin scopes it.
        """
        if guild_id is None:
            return False
        allowed = self.allowed_channel_ids.get(guild_id)
        if not allowed:
            return True
        return channel_id in allowed

    async def add_allowed_channel(self, guild_id: int, channel_id: int) -> None:
        channels = self.allowed_channel_ids.setdefault(guild_id, set())
        channels.add(channel_id)
        await self.store.set_allowed_channel_ids(guild_id, channels)

    async def remove_allowed_channel(self, guild_id: int, channel_id: int) -> None:
        channels = self.allowed_channel_ids.get(guild_id)
        if not channels:
            return
        channels.discard(channel_id)
        await self.store.set_allowed_channel_ids(guild_id, channels)

    async def add_watched_hashtag(self, guild_id: int, tag: str) -> None:
        tags = self.watched_hashtags.setdefault(guild_id, set())
        tags.add(tag)
        await self.store.set_watched_hashtags(guild_id, tags)

    async def remove_watched_hashtag(self, guild_id: int, tag: str) -> None:
        tags = self.watched_hashtags.get(guild_id)
        if not tags:
            return
        tags.discard(tag)
        await self.store.set_watched_hashtags(guild_id, tags)

    async def _on_lobby_event(self, event: WatchEvent) -> None:
        """React to a room entering/leaving a guild's watched set.

        Phase 2 will turn ``entered`` into a forum thread + role ping and ``left`` into a lifecycle
        update. For now we log so the discovery loop is observable; the binding side isn't wired yet.
        """
        room_name = event.room.name if event.room else None
        log.info(
            "lobby watch [guild %s] %s: room %s (%s) — %s [matches %s]",
            event.guild_id,
            event.kind.upper(),
            event.room_id,
            room_name or "?",
            event.reason,
            ", ".join(f"#{t}" for t in sorted(event.matched)) or "—",
        )

    async def add_guild_admin(self, guild_id: int, user_id: int) -> None:
        admins = self.guild_admin_ids.setdefault(guild_id, set())
        admins.add(user_id)
        await self.store.set_guild_admin_ids(guild_id, admins)

    async def remove_guild_admin(self, guild_id: int, user_id: int) -> None:
        admins = self.guild_admin_ids.get(guild_id)
        if not admins:
            return
        admins.discard(user_id)
        await self.store.set_guild_admin_ids(guild_id, admins)

    async def _bootstrap_guild_admin(self, guild: discord.Guild) -> None:
        """Ensure a guild has an initial admin: whoever added the bot, else the guild owner.

        Only runs when the guild has no admins yet, so it's idempotent across reconnects and never
        overrides an existing admin list.
        """
        if self.guild_admin_ids.get(guild.id):
            return
        inviter = await self._resolve_bot_inviter(guild)
        if inviter is None:
            log.warning(
                "guild %s (%s): could not determine who added the bot and no owner is known; "
                "set AP_SUPER_ADMIN_IDS or add an admin manually",
                guild.name, guild.id,
            )
            return
        await self.add_guild_admin(guild.id, inviter)
        log.info("guild %s (%s): initial bot admin set to user %s", guild.name, guild.id, inviter)

    async def _resolve_bot_inviter(self, guild: discord.Guild) -> int | None:
        """The user who added the bot, via the audit log's bot_add entry; falls back to the owner.

        Reading the audit log needs the View Audit Log permission; without it we use the owner.
        """
        me = self.user
        if me is not None:
            try:
                async for entry in guild.audit_logs(
                    limit=10, action=discord.AuditLogAction.bot_add
                ):
                    target = entry.target
                    if target is not None and target.id == me.id and entry.user is not None:
                        return entry.user.id
            except discord.Forbidden:
                log.info("guild %s: no View Audit Log permission; using owner as initial admin", guild.id)
            except discord.HTTPException as exc:
                log.warning("guild %s: audit log fetch failed (%s); using owner", guild.id, exc)
        return guild.owner_id

    # -- helpers ----------------------------------------------------------

    async def _relay_to_thread(self, thread_id: int, text: str) -> None:
        """Post a room's relayed output into its Discord thread."""
        channel = self.get_channel(thread_id) or await self._safe_fetch_channel(thread_id)
        if channel is None:
            return
        try:
            await channel.send(_truncate(text))
        except discord.HTTPException as exc:
            log.debug("relay to thread %s failed: %s", thread_id, exc)

    async def _safe_fetch_channel(self, channel_id: int):
        try:
            return await self.fetch_channel(channel_id)
        except discord.HTTPException:
            return None


def _truncate(text: str, limit: int = 1900) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"
