"""discord.py bot wiring: intents, cog loading, role-based command gating, feed relay."""

from __future__ import annotations

import logging
from dataclasses import replace

import discord
from discord import app_commands
from discord.ext import commands

from .archipelago.resolver import Resolver
from .archipelago.supervisor import Supervisor
from .config import Config
from .crypto import SecretBox
from .db import Binding, BindingStore, Source, Status, WatchRule
from .lobby_api import LobbyClient, LobbyOpenRoom
from .lobby_post import (
    match_forum_tags,
    render_lobby_post,
    render_thread_title,
    select_watch_rule,
)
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
        # Lobby watch config: per guild, each watched hashtag -> its destination channel + ping role.
        self.watch_rules: dict[int, dict[str, WatchRule]] = {}
        # Per forum channel: Discord forum tag id -> keywords that apply it to an auto-thread.
        self.forum_tag_keywords: dict[int, dict[int, tuple[str, ...]]] = {}
        self.date_prefix_guilds: set[int] = set()             # guilds prefixing thread names w/ date
        self.lobby = LobbyClient(config.lobby_api_base, config.lobby_api_key)
        self.resolver = Resolver(self.lobby, self.secrets)
        self.supervisor = Supervisor(
            store=self.store,
            resolver=self.resolver,
            feed_sink=self._relay_to_thread,
        )
        self.lobby_watcher = LobbyWatcher(
            lobby=self.lobby,
            watched_provider=self._active_watched_hashtags,
            on_event=self._on_lobby_event,
            interval=config.lobby_poll_seconds,
        )

    # -- lifecycle --------------------------------------------------------

    async def setup_hook(self) -> None:
        await self.store.connect()
        await self._load_permissions()
        from .cogs.ap import APCog

        await self.add_cog(APCog(self))
        self.tree.error(self._on_app_command_error)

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

    async def _on_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        """Log command failures with who/where context.

        A failed permission check already emitted its own audit line (and replied to the user), so
        it's swallowed here rather than logged as an unhandled traceback by discord.py's default.
        """
        if isinstance(error, app_commands.CheckFailure):
            return
        command = interaction.command
        name = f"/{command.qualified_name}" if command is not None else "(unknown command)"
        log.error(
            "%s raised for user %s in guild %s channel %s",
            name,
            getattr(interaction.user, "id", "?"),
            interaction.guild_id,
            interaction.channel_id,
            exc_info=error,
        )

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
        self.watch_rules = await self.store.get_all_watch_rules()
        self.forum_tag_keywords = await self.store.get_all_forum_tag_keywords()
        self.date_prefix_guilds = await self.store.get_all_date_prefix_guilds()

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

    # -- lobby watch configuration ---------------------------------------

    async def set_watch_rule(self, guild_id: int, rule: WatchRule) -> None:
        """Add or replace the rule for one hashtag (several may share a channel)."""
        rules = self.watch_rules.setdefault(guild_id, {})
        rules[rule.hashtag] = rule
        await self.store.set_watch_rules(guild_id, rules)

    async def remove_watch_rule(self, guild_id: int, hashtag: str) -> bool:
        rules = self.watch_rules.get(guild_id)
        if not rules or hashtag not in rules:
            return False
        del rules[hashtag]
        await self.store.set_watch_rules(guild_id, rules)
        return True

    async def set_watch_ping(self, guild_id: int, hashtag: str, role_id: int | None) -> bool:
        rules = self.watch_rules.get(guild_id)
        if not rules or hashtag not in rules:
            return False
        rules[hashtag] = replace(rules[hashtag], ping_role_id=role_id)
        await self.store.set_watch_rules(guild_id, rules)
        return True

    async def set_forum_tag_keywords(
        self, channel_id: int, tag_id: int, keywords: tuple[str, ...]
    ) -> None:
        """Set (or, with no keywords, drop) one forum tag's keyword list for a channel."""
        mapping = dict(self.forum_tag_keywords.get(channel_id) or {})
        if keywords:
            mapping[tag_id] = keywords
        else:
            mapping.pop(tag_id, None)
        self.forum_tag_keywords[channel_id] = mapping
        await self.store.set_forum_tag_keywords(channel_id, mapping)

    async def set_date_prefix(self, guild_id: int, enabled: bool) -> None:
        if enabled:
            self.date_prefix_guilds.add(guild_id)
        else:
            self.date_prefix_guilds.discard(guild_id)
        await self.store.set_date_prefix(guild_id, enabled)

    def _active_watched_hashtags(self) -> dict[int, set[str]]:
        """What the watcher polls for: each guild's watched hashtags.

        Every rule carries its own channel, so there's no half-built state to gate on - a guild is
        watched the moment it has one rule. Adding a rule makes the guild appear here, so the next
        poll emits ``entered`` for every currently-matching room (a natural reconcile).
        """
        return {gid: set(rules) for gid, rules in self.watch_rules.items() if rules}

    def _rule_for(self, guild_id: int, matched: frozenset[str]) -> WatchRule | None:
        """The winning watch rule for a room's matched tags, logging when the choice was ambiguous."""
        rule, candidates = select_watch_rule(self.watch_rules.get(guild_id) or {}, matched)
        if len(candidates) > 1:
            log.warning(
                "lobby watch [guild %s]: room matches %d rules (%s); using #%s",
                guild_id, len(candidates), ", ".join(f"#{t}" for t in candidates), candidates[0],
            )
        return rule

    async def _on_lobby_event(self, event: WatchEvent) -> None:
        """Turn a watcher event into a forum/text thread and its maintained top-of-thread post.

        ``entered`` opens (or, after a restart, re-adopts) the thread and pings once; ``updated``
        re-renders the post (closing-time/locked change); ``left`` marks the post closed - unless the
        drop is merely a config change (guild stopped watching), which leaves the thread untouched.
        """
        room = event.room
        if room is None:
            return
        log.info(
            "lobby watch [guild %s] %s: room %s (%s) - %s",
            event.guild_id, event.kind.upper(), event.room_id, room.name or "?", event.reason,
        )
        if event.kind == "entered":
            await self._open_or_adopt_lobby_thread(event, room)
        elif event.kind == "updated":
            await self._refresh_lobby_post(event, room, closed=False)
        elif event.kind == "left":
            if event.reason == "no longer watched":
                return  # config change, not a room lifecycle change - leave the creator's thread alone
            await self._refresh_lobby_post(event, room, closed=True)

    async def _open_or_adopt_lobby_thread(self, event: WatchEvent, room: LobbyOpenRoom) -> None:
        existing = await self.store.get_by_lobby_room(event.guild_id, event.room_id)
        if existing is not None:
            # Already have a thread (e.g. a post-restart re-emit) - refresh its post instead of
            # opening a duplicate. The UNIQUE(guild_id, lobby_room_id) index also backstops this.
            await self._refresh_lobby_post(event, room, closed=False, binding=existing)
            return
        rule = self._rule_for(event.guild_id, event.matched)
        if rule is None:
            return  # the rule was removed between the poll and now; nothing to open
        channel = self.get_channel(rule.channel_id) or await self._safe_fetch_channel(
            rule.channel_id
        )
        if not isinstance(channel, (discord.ForumChannel, discord.TextChannel)):
            log.warning(
                "lobby watch [guild %s]: #%s target channel %s missing or not a forum/text channel",
                event.guild_id, rule.hashtag, rule.channel_id,
            )
            return
        role = channel.guild.get_role(rule.ping_role_id) if rule.ping_role_id else None
        thread_id, message_id = await self._create_lobby_thread(channel, room, role)
        if thread_id is None:
            return
        await self.store.upsert(
            Binding(
                thread_id=thread_id,
                guild_id=event.guild_id,
                source=Source.LOBBY,
                lobby_room_id=event.room_id,
                status=Status.PENDING,
                auto_created=True,
                managed_message_id=message_id,
                close_at=room.close_date,
            )
        )
        log.info(
            "lobby watch [guild %s]: opened thread %s in channel %s for room %s (#%s)",
            event.guild_id, thread_id, rule.channel_id, event.room_id, rule.hashtag,
        )

    async def _create_lobby_thread(
        self,
        channel: "discord.ForumChannel | discord.TextChannel",
        room: LobbyOpenRoom,
        role: discord.Role | None,
    ) -> tuple[int | None, int | None]:
        """Open the thread + starter post. Returns (thread_id, managed_message_id) or (None, None)."""
        title = render_thread_title(
            room, date_prefix=channel.guild.id in self.date_prefix_guilds
        )
        body = render_lobby_post(
            room, closed=False, lobby_base_url=self.config.lobby_api_base
        )
        content = f"{role.mention}\n{body}" if role else body
        allowed = (
            discord.AllowedMentions(roles=[role]) if role else discord.AllowedMentions.none()
        )
        try:
            if isinstance(channel, discord.ForumChannel):
                created = await channel.create_thread(
                    name=title,
                    content=content,
                    allowed_mentions=allowed,
                    applied_tags=self._forum_tags_for(channel, room),
                )
                return created.thread.id, created.message.id
            thread = await channel.create_thread(
                name=title, type=discord.ChannelType.public_thread
            )
            message = await thread.send(content, allowed_mentions=allowed)
            return thread.id, message.id
        except discord.HTTPException as exc:
            log.warning("lobby watch: failed to open thread in channel %s: %s", channel.id, exc)
            return None, None

    def _forum_tags_for(
        self, channel: discord.ForumChannel, room: LobbyOpenRoom
    ) -> list[discord.ForumTag]:
        """Which of the channel's forum tags this room earns, per the admin's keyword map.

        Applied once at creation, like the title - the thread then belongs to the channel's members
        to re-tag. Tags deleted from the channel since being mapped are simply skipped.
        """
        keywords_by_tag = self.forum_tag_keywords.get(channel.id)
        if not keywords_by_tag:
            return []
        wanted = match_forum_tags(keywords_by_tag, room)
        by_id = {tag.id: tag for tag in channel.available_tags}
        tags = [by_id[tag_id] for tag_id in wanted if tag_id in by_id]
        if tags:
            log.info(
                "lobby watch: room %s earns forum tag(s) %s in channel %s",
                room.id, ", ".join(t.name for t in tags), channel.id,
            )
        return tags

    async def _refresh_lobby_post(
        self,
        event: WatchEvent,
        room: LobbyOpenRoom,
        *,
        closed: bool,
        binding: Binding | None = None,
    ) -> None:
        if binding is None:
            binding = await self.store.get_by_lobby_room(event.guild_id, event.room_id)
        if binding is None or not binding.auto_created or binding.managed_message_id is None:
            return  # only maintain posts in threads we opened
        body = render_lobby_post(
            room, closed=closed, lobby_base_url=self.config.lobby_api_base
        )
        if await self._edit_managed_post(binding, body):
            await self.store.set_managed_post(
                binding.thread_id,
                binding.managed_message_id,
                None if closed else room.close_date,
            )

    async def _edit_managed_post(self, binding: Binding, body: str) -> bool:
        thread = self.get_channel(binding.thread_id) or await self._safe_fetch_channel(
            binding.thread_id
        )
        if not isinstance(thread, discord.Thread):
            return False
        try:
            message = await thread.fetch_message(binding.managed_message_id)
            await message.edit(content=body, allowed_mentions=discord.AllowedMentions.none())
            return True
        except discord.HTTPException as exc:
            log.warning("lobby watch: failed to edit post in thread %s: %s", binding.thread_id, exc)
            return False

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
