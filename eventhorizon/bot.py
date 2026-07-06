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

log = logging.getLogger(__name__)


class EventHorizonBot(commands.Bot):
    def __init__(self, config: Config) -> None:
        intents = discord.Intents.default()
        intents.message_content = True  # needed to read posts for auto-detect
        super().__init__(command_prefix=commands.when_mentioned, intents=intents)

        self.config = config
        self.secrets = SecretBox(config.fernet_key)
        self.store = BindingStore(config.db_path)
        # Privileged roles are per-guild, runtime-managed and persisted; loaded in setup_hook.
        self.privileged_role_ids: dict[int, set[int]] = {}
        self.lobby = LobbyClient(config.lobby_api_base, config.lobby_api_key)
        self.resolver = Resolver(self.lobby, self.secrets)
        self.supervisor = Supervisor(
            store=self.store,
            resolver=self.resolver,
            feed_sink=self._relay_to_thread,
        )

    # -- lifecycle --------------------------------------------------------

    async def setup_hook(self) -> None:
        await self.store.connect()
        await self._load_privileged_roles()
        from .cogs.ap import APCog

        await self.add_cog(APCog(self))

        if self.config.guild_id:
            guild = discord.Object(id=self.config.guild_id)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()

        await self.supervisor.rehydrate()

    async def on_ready(self) -> None:
        log.info("logged in as %s (id=%s)", self.user, getattr(self.user, "id", "?"))

    async def close(self) -> None:
        await self.supervisor.shutdown()
        await self.resolver.close()
        await self.lobby.close()
        await self.store.close()
        await super().close()

    # -- permissions ------------------------------------------------------

    async def _load_privileged_roles(self) -> None:
        """Load persisted per-guild privileged roles; seed the configured guild from env once."""
        self.privileged_role_ids = await self.store.get_all_privileged_role_ids()
        gid = self.config.guild_id
        if gid is not None and gid not in self.privileged_role_ids and self.config.privileged_role_ids:
            seed = set(self.config.privileged_role_ids)
            await self.store.set_privileged_role_ids(gid, seed)
            self.privileged_role_ids[gid] = seed
            log.info("seeded privileged roles for guild %s from env: %s", gid, sorted(seed))

    def is_super_admin(self, member: discord.abc.User) -> bool:
        """True for the bootstrap super-admins (AP_SUPER_ADMIN_IDS). Global across all guilds."""
        return member.id in self.config.super_admin_ids

    def is_privileged(self, member: discord.abc.User, guild_id: int | None) -> bool:
        """True if the user is a super-admin or holds a privileged role in this guild."""
        if self.is_super_admin(member):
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
