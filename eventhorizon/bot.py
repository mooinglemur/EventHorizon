"""discord.py bot wiring: intents, cog loading, role-based command gating, feed relay."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands
from discord.utils import escape_mentions

from .archipelago.datapackage import DataPackageStore
from .archipelago.resolver import Resolver
from .archipelago.supervisor import Supervisor
from .config import Config
from .crypto import SecretBox
from .db import Binding, BindingStore, Source, Status, WatchRule
from .guild_checks import GuildChecker, fetch_guild_member
from .lobby_api import LobbyClient, LobbyOpenRoom
from .lobby_post import (
    match_forum_tags,
    reconcile_tags,
    render_announcement,
    render_lobby_post,
    render_room_announcement,
    render_thread_title,
    select_watch_rule,
)
from .lobby_watcher import LobbyWatcher, WatchEvent

log = logging.getLogger(__name__)


class EventHorizonBot(commands.Bot):
    def __init__(self, config: Config) -> None:
        intents = discord.Intents.default()
        intents.message_content = True  # needed to read posts for auto-detect
        # Privileged: must also be on in the Developer Portal, or login fails. Every new gateway
        # session downloads each server's member list, and joins/leaves/updates keep it current
        # (including `pending` when someone passes screening), so the lobby's guild checks and the
        # organizer lookup are cache hits instead of a REST call each.
        intents.members = True
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            # Nothing the bot posts pings anyone unless that message opts in explicitly. Much of
            # what it relays is untrusted - lobby room names and descriptions, Archipelago chat -
            # and discord.py's per-message default is the opposite: an AllowedMentions built
            # without `everyone=` leaves it as a *truthy* sentinel, i.e. @everyone would notify.
            allowed_mentions=discord.AllowedMentions.none(),
        )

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
        # The [YYYY-MM-DD] thread-name prefix is on by default; these guilds turned it off.
        self.date_prefix_off_guilds: set[int] = set()
        # Where a guild announces new rooms (and pings). Unset -> the ping happens in the thread.
        self.announce_channels: dict[int, int] = {}
        self.lobby = LobbyClient(config.lobby_api_base, config.lobby_api_key)
        self.resolver = Resolver(self.lobby, self.secrets)
        self.supervisor = Supervisor(
            store=self.store,
            resolver=self.resolver,
            feed_sink=self._relay_to_thread,
            status_sink=self._relay_to_thread,
            # Persisted under the data dir so a restart doesn't refetch every game's tables.
            data_package=DataPackageStore(Path(config.data_dir) / "datapackage"),
        )
        self.guild_checker = GuildChecker(lobby=self.lobby, get_guild=self.get_guild)
        self.lobby_watcher = LobbyWatcher(
            lobby=self.lobby,
            watched_provider=self._active_watched_hashtags,
            on_event=self._on_lobby_event,
            interval=config.lobby_poll_seconds,
            # Same cadence: flag lobby YAMLs whose uploader isn't in the room's Discord server.
            after_poll=self.guild_checker.run_once,
        )
        # Holds the "wait for READY, then poll" task so close() can cancel it mid-wait.
        self._watcher_start_task: asyncio.Task | None = None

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
        """Start the lobby poll loop, unless disabled or unusable (no API key).

        Deferred until the gateway is READY. ``setup_hook`` runs *before* the cache is populated, so
        a poll this early sees no channels, roles or guilds: every lookup misses, threads are
        re-fetched over REST one at a time, and - worse - a room entering on that first poll finds
        ``_announce_channel_for`` returning None and quietly falls back to pinging in the thread.
        Waiting costs a second at boot and makes the first poll behave like every other one.
        """
        if self.config.lobby_poll_seconds <= 0:
            log.info("lobby watcher disabled (AP_LOBBY_POLL_SECONDS <= 0)")
            return
        if not self.config.lobby_api_key:
            log.warning(
                "lobby watcher not started: no LOBBY_API_KEY (GET /api/rooms is admin-guarded)"
            )
            return
        self._watcher_start_task = asyncio.create_task(
            self._start_watcher_when_ready(), name="ap-lobby-watcher-start"
        )

    async def _start_watcher_when_ready(self) -> None:
        await self.wait_until_ready()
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
        if self._watcher_start_task is not None:
            self._watcher_start_task.cancel()  # may still be waiting on READY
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
        self.date_prefix_off_guilds = await self.store.get_date_prefix_off_guilds()
        self.announce_channels = await self.store.get_all_announce_channels()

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

    async def set_announce_channel(self, guild_id: int, channel_id: int | None) -> None:
        if channel_id:
            self.announce_channels[guild_id] = channel_id
        else:
            self.announce_channels.pop(guild_id, None)
        await self.store.set_announce_channel(guild_id, channel_id)

    async def set_date_prefix(self, guild_id: int, enabled: bool) -> None:
        if enabled:
            self.date_prefix_off_guilds.discard(guild_id)
        else:
            self.date_prefix_off_guilds.add(guild_id)
        await self.store.set_date_prefix(guild_id, enabled)

    def date_prefix_enabled(self, guild_id: int) -> bool:
        """On unless the guild opted out - a guild that never configured it still gets dates."""
        return guild_id not in self.date_prefix_off_guilds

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
        re-renders the post, re-checks forum tags and announces the archipelago.gg room when it
        appears; ``left`` is a last refresh as the room leaves the watch - unless the drop is merely
        a config change (guild stopped watching), which leaves the thread untouched.

        Whether the post reads as closed comes from ``event.closed`` - the room's own close date -
        not from which kind of event this is. A room stays in the listing for a day after closing,
        so it goes on being maintained (a late room URL, a rename) with the post already marked
        closed.

        Returns ``False`` for an ``entered`` the watcher should offer again next poll (the room's
        organizer isn't in the guild yet); see ``lobby_watcher.EventSink``.
        """
        room = event.room
        if room is None:
            return None
        log.info(
            "lobby watch [guild %s] %s: room %s (%s) - %s",
            event.guild_id, event.kind.upper(), event.room_id, room.name or "?", event.reason,
        )
        if event.kind == "entered":
            return await self._open_or_adopt_lobby_thread(event, room)
        if event.kind == "left" and event.reason == "no longer watched":
            return None  # config change, not a room lifecycle change - leave the thread alone
        await self._refresh_lobby_thread(event, room, closed=event.closed)
        return None

    async def _resolve_organizer(
        self, guild: discord.Guild, room: LobbyOpenRoom
    ) -> discord.Member | None:
        """The room creator as a member of this guild, or None if they aren't one.

        Uses the member cache (complete, with the members intent), falling back to a single REST
        lookup on a miss. A room whose creator isn't here is skipped entirely.
        """
        if not room.author_id:
            return None
        try:
            return await fetch_guild_member(guild, room.author_id)
        except discord.HTTPException as exc:
            log.warning(
                "lobby watch [guild %s]: member lookup for %s failed: %s",
                guild.id, room.author_id, exc,
            )
            return None

    async def _open_or_adopt_lobby_thread(self, event: WatchEvent, room: LobbyOpenRoom) -> bool:
        existing = await self.store.get_by_lobby_room(event.guild_id, event.room_id)
        if existing is not None:
            # Already have a thread (e.g. a post-restart re-emit) - refresh it instead of opening a
            # duplicate. The UNIQUE(guild_id, lobby_room_id) index also backstops this.
            await self._refresh_lobby_thread(event, room, closed=False, binding=existing)
            return True
        if event.closed:
            # Recently-closed rooms are in the listing so *existing* threads keep being maintained
            # (see above). Opening a brand-new thread for a room whose signups are already over
            # would just announce something nobody can join.
            log.info(
                "lobby watch [guild %s]: not opening a thread for room %s - it is already closed",
                event.guild_id, event.room_id,
            )
            return True
        rule = self._rule_for(event.guild_id, event.matched)
        if rule is None:
            return True  # the rule was removed between the poll and now; nothing to open
        channel = self.get_channel(rule.channel_id) or await self._safe_fetch_channel(
            rule.channel_id
        )
        if not isinstance(channel, (discord.ForumChannel, discord.TextChannel)):
            log.warning(
                "lobby watch [guild %s]: #%s target channel %s missing or not a forum/text channel",
                event.guild_id, rule.hashtag, rule.channel_id,
            )
            return True
        # No thread and no ping for a room whose organizer isn't in this guild - we'd be announcing
        # a room to people who can't reach its owner. Deferred, not dropped: returning False keeps
        # the room unmatched so a later poll retries it, e.g. once they join.
        organizer = await self._resolve_organizer(channel.guild, room)
        if organizer is None:
            log.info(
                "lobby watch [guild %s]: skipping room %s - creator %s is not a member "
                "(will retry on a later poll)",
                event.guild_id, event.room_id, room.author_id or "unknown",
            )
            return False
        role = channel.guild.get_role(rule.ping_role_id) if rule.ping_role_id else None
        # One ping, one place. With an announcement channel configured the ping rides on the
        # announcement instead of the thread post, so people aren't notified twice for one room.
        announce_to = self._announce_channel_for(event.guild_id)
        thread_role = None if announce_to is not None else role
        tags = self._forum_tags_for(channel, room)
        title = render_thread_title(room, date_prefix=self.date_prefix_enabled(event.guild_id))
        thread_id, message_id = await self._create_lobby_thread(
            channel, room, thread_role, organizer, tags, title
        )
        if thread_id is None:
            return True
        binding = Binding(
            thread_id=thread_id,
            guild_id=event.guild_id,
            source=Source.LOBBY,
            lobby_room_id=event.room_id,
            status=Status.PENDING,
            auto_created=True,
            managed_message_id=message_id,
            close_at=room.close_date,
            organizer_id=organizer.id,
            applied_tag_ids=tuple(t.id for t in tags),
            managed_title=title,
            ping_role_id=thread_role.id if thread_role else None,
        )
        if announce_to is not None:
            binding.announcement_message_id = await self._post_announcement(
                announce_to, binding, room, role
            )
        await self.store.upsert(binding)
        log.info(
            "lobby watch [guild %s]: opened thread %s in channel %s for room %s (#%s) with tag(s) %s",
            event.guild_id, thread_id, rule.channel_id, event.room_id, rule.hashtag,
            ", ".join(t.name for t in tags) or "none",
        )
        # A room already carrying its archipelago.gg link gets announced right away.
        await self._sync_room_up_post(binding, room)
        return True

    def _announce_channel_for(self, guild_id: int) -> discord.TextChannel | None:
        """The guild's announcement channel, or None if unset or currently unusable.

        Resolved *before* the thread is created so an unusable channel degrades to the in-thread
        ping rather than dropping the notification entirely. Announcement (news) channels are
        TextChannels in discord.py, so both kinds pass this check.
        """
        channel_id = self.announce_channels.get(guild_id)
        if channel_id is None:
            return None
        channel = self.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            log.warning(
                "lobby watch [guild %s]: announcement channel %s missing or not a text channel; "
                "falling back to pinging in the thread",
                guild_id, channel_id,
            )
            return None
        return channel

    async def _post_announcement(
        self,
        channel: discord.TextChannel,
        binding: Binding,
        room: LobbyOpenRoom,
        role: discord.Role | None,
    ) -> int | None:
        body = render_announcement(
            room,
            guild_id=binding.guild_id,
            thread_id=binding.thread_id,
            date_prefix=self.date_prefix_enabled(binding.guild_id),
            organizer_id=binding.organizer_id,
            ping_role_id=role.id if role else None,
        )
        # The role is notified; the organizer is only *rendered* as a mention. They are pinged by
        # the thread's own post for this same room, and one event should not notify them twice.
        # ``users=False`` is stated rather than left out: an unset AllowedMentions field is a truthy
        # sentinel, so omitting it would leave the organizer ping riding on the client-wide default.
        allowed = (
            discord.AllowedMentions(everyone=False, users=False, roles=[role])
            if role
            else discord.AllowedMentions.none()
        )
        try:
            message = await channel.send(body, allowed_mentions=allowed)
        except discord.HTTPException as exc:
            log.warning(
                "lobby watch: could not announce room %s in channel %s: %s",
                room.id, channel.id, exc,
            )
            return None
        log.info("lobby watch: announced room %s in channel %s", room.id, channel.id)
        return message.id

    async def _sync_announcement(
        self, binding: Binding, room: LobbyOpenRoom, ping_role_id: int | None, *, closed: bool
    ) -> None:
        """Keep the announcement-channel entry current: its title, closing time, and closes/closed.

        Edited in place rather than re-posted, so the feed keeps one entry per room and nobody is
        re-notified. Only reachable for rooms that were announced in the first place.

        The title is re-rendered from the room rather than read from ``managed_title``: a thread
        renamed by hand freezes that field (the bot stops renaming), and the announcement is the
        bot's own message, so it should keep stating the current room rather than freeze with it.
        """
        if binding.announcement_message_id is None:
            return
        channel = self._announce_channel_for(binding.guild_id)
        if channel is None:
            return
        body = render_announcement(
            room,
            guild_id=binding.guild_id,
            thread_id=binding.thread_id,
            date_prefix=self.date_prefix_enabled(binding.guild_id),
            closed=closed,
            organizer_id=binding.organizer_id,
            ping_role_id=ping_role_id,
        )
        try:
            message = await channel.fetch_message(binding.announcement_message_id)
            if message.content != body:
                await message.edit(content=body, allowed_mentions=discord.AllowedMentions.none())
                log.info("lobby watch: updated the announcement for room %s", room.id)
        except discord.HTTPException as exc:
            log.warning("lobby watch: could not update the announcement for %s: %s", room.id, exc)

    async def _create_lobby_thread(
        self,
        channel: discord.ForumChannel | discord.TextChannel,
        room: LobbyOpenRoom,
        role: discord.Role | None,
        organizer: discord.Member,
        tags: list[discord.ForumTag],
        title: str,
    ) -> tuple[int | None, int | None]:
        """Open the thread + starter post. Returns (thread_id, managed_message_id) or (None, None)."""
        body = render_lobby_post(
            room,
            closed=False,
            lobby_base_url=self.config.lobby_api_base,
            organizer_id=organizer.id,
        )
        content = f"{role.mention}\n{body}" if role else body
        allowed = discord.AllowedMentions(
            everyone=False, roles=[role] if role else False, users=[organizer]
        )
        try:
            if isinstance(channel, discord.ForumChannel):
                created = await channel.create_thread(
                    name=title,
                    content=content,
                    allowed_mentions=allowed,
                    applied_tags=tags,
                )
                thread, message = created.thread, created.message
            else:
                thread = await channel.create_thread(
                    name=title, type=discord.ChannelType.public_thread
                )
                message = await thread.send(content, allowed_mentions=allowed)
        except discord.HTTPException as exc:
            log.warning("lobby watch: failed to open thread in channel %s: %s", channel.id, exc)
            return None, None
        await self._pin(message)
        try:
            await thread.add_user(organizer)
        except discord.HTTPException as exc:
            log.debug("lobby watch: could not add organizer to thread %s: %s", thread.id, exc)
        return thread.id, message.id

    async def _pin(self, message: discord.Message) -> None:
        """Pin the bot's post. Needs Pin Messages on the parent channel; not fatal if refused."""
        try:
            await message.pin()
        except discord.HTTPException as exc:
            log.warning(
                "lobby watch: could not pin the post in thread %s (need Pin Messages?): %s",
                message.channel.id, exc,
            )

    def _forum_tags_for(
        self, channel: discord.ForumChannel, room: LobbyOpenRoom
    ) -> list[discord.ForumTag]:
        """Which of the channel's forum tags this room earns, per the admin's keyword map.

        Tags deleted from the channel since being mapped are simply skipped.

        Says nothing: this is a pure computation, run on every refresh as well as at creation, and
        logging here made a read-only recheck look like the bot was retagging. The two callers log
        what they actually *do* - the tags applied to a new thread, and the +/- of a real retag.
        """
        keywords_by_tag = self.forum_tag_keywords.get(channel.id)
        if not keywords_by_tag:
            return []
        wanted = match_forum_tags(keywords_by_tag, room)
        by_id = {tag.id: tag for tag in channel.available_tags}
        return [by_id[tag_id] for tag_id in wanted if tag_id in by_id]

    async def _refresh_lobby_thread(
        self,
        event: WatchEvent,
        room: LobbyOpenRoom,
        *,
        closed: bool,
        binding: Binding | None = None,
    ) -> None:
        """Bring a tracked thread back in line with the room: post, title, tags, announcements."""
        if binding is None:
            binding = await self.store.get_by_lobby_room(event.guild_id, event.room_id)
        if binding is None or not binding.auto_created or binding.managed_message_id is None:
            return  # only maintain threads we opened
        body = render_lobby_post(
            room,
            closed=closed,
            lobby_base_url=self.config.lobby_api_base,
            organizer_id=binding.organizer_id,
            # Re-rendered from the binding every time, so the ping can never be edited away.
            ping_role_id=binding.ping_role_id,
        )
        if await self._edit_managed_post(binding, body):
            # Always the last-seen close time, closed or not - it is what the post states.
            await self.store.set_managed_post(
                binding.thread_id, binding.managed_message_id, room.close_date
            )
        # Upkeep runs closed as well as open: the room URL usually appears *after* close, and a
        # room can be renamed or regenerated in the day it lingers in the listing. Each of these
        # compares against stored state and no-ops when nothing changed.
        await self._sync_thread_title(binding, room)
        await self._sync_forum_tags(binding, room)
        await self._sync_room_up_post(binding, room)
        rule = self._rule_for(event.guild_id, event.matched)
        await self._sync_announcement(
            binding, room, rule.ping_role_id if rule else None, closed=closed
        )

    async def _sync_thread_title(self, binding: Binding, room: LobbyOpenRoom) -> None:
        """Keep the thread name in step with the room - unless someone has renamed it by hand.

        Both halves of the name can drift: the lobby room's name, and (with the guild's date prefix
        on) its close date, which is the whole point of the prefix. The bot only renames while the
        thread still carries the name it set, so a human's rename wins permanently - the same rule
        as forum tags. Renaming needs no Manage Threads: the bot created the thread, and Discord
        lets a thread's creator edit its name.
        """
        desired = render_thread_title(room, date_prefix=self.date_prefix_enabled(binding.guild_id))
        if desired == binding.managed_title:
            return
        thread = self.get_channel(binding.thread_id) or await self._safe_fetch_channel(
            binding.thread_id
        )
        if not isinstance(thread, discord.Thread):
            return
        if binding.managed_title is not None and thread.name != binding.managed_title:
            # ``managed_title`` deliberately keeps the last name the *bot* set, never the human's:
            # adopting theirs would make the two equal again, and the next rename would sail past
            # this guard and overwrite them. Leaving it stale is what makes their rename permanent.
            log.info(
                "lobby watch: thread %s was renamed by hand (%r); leaving the title alone",
                thread.id, thread.name,
            )
            return
        try:
            await thread.edit(name=desired)
        except discord.HTTPException as exc:
            log.warning("lobby watch: could not rename thread %s: %s", thread.id, exc)
            return
        log.info("lobby watch: renamed thread %s to %r", thread.id, desired)
        binding.managed_title = desired
        await self.store.set_managed_title(binding.thread_id, desired)

    async def _sync_forum_tags(self, binding: Binding, room: LobbyOpenRoom) -> None:
        """Re-apply the bot's own tag choices after a room edit, leaving human edits intact."""
        thread = self.get_channel(binding.thread_id) or await self._safe_fetch_channel(
            binding.thread_id
        )
        if not isinstance(thread, discord.Thread):
            return
        parent = thread.parent
        if not isinstance(parent, discord.ForumChannel):
            return  # only forum threads carry tags
        desired = [t.id for t in self._forum_tags_for(parent, room)]
        current = [t.id for t in thread.applied_tags]
        final, added, removed = reconcile_tags(binding.applied_tag_ids, desired, current)
        if added or removed:
            by_id = {t.id: t for t in parent.available_tags}
            try:
                await thread.edit(applied_tags=[by_id[i] for i in final if i in by_id])
            except discord.HTTPException as exc:
                log.warning("lobby watch: could not retag thread %s: %s", thread.id, exc)
                return
            log.info(
                "lobby watch: thread %s tags +%s -%s", thread.id, added or "[]", removed or "[]"
            )
        if tuple(desired) != binding.applied_tag_ids:
            binding.applied_tag_ids = tuple(desired)
            await self.store.set_applied_tag_ids(binding.thread_id, binding.applied_tag_ids)

    async def _sync_room_up_post(self, binding: Binding, room: LobbyOpenRoom) -> None:
        """Keep the thread's "the room is up" message in step with the lobby's room URL.

        The maintained post already carries the URL, so this message exists purely to land in
        people's feeds - hence exactly one of them, replaced rather than added to. A URL that
        *changes* (a regeneration) replaces it; a URL that is *removed* deletes it, rather than
        leaving a link the lobby no longer advertises. Clearing the stored URL also means re-adding
        the same one later announces afresh instead of comparing equal and doing nothing.
        """
        url = room.room_url or None
        if url == binding.room_url:
            return
        thread = self.get_channel(binding.thread_id) or await self._safe_fetch_channel(
            binding.thread_id
        )
        if not isinstance(thread, discord.Thread):
            return
        if binding.room_up_message_id is not None:
            try:
                old = await thread.fetch_message(binding.room_up_message_id)
                await old.delete()
            except discord.HTTPException as exc:
                log.debug("lobby watch: old announcement in %s not removed: %s", thread.id, exc)
        if url is None:
            binding.room_url, binding.room_up_message_id = None, None
            await self.store.set_room_up_post(binding.thread_id, None, None)
            log.info(
                "lobby watch: room %s no longer lists a room URL; announcement withdrawn from "
                "thread %s", room.id, thread.id,
            )
            return
        try:
            message = await thread.send(
                render_room_announcement(room),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException as exc:
            log.warning("lobby watch: could not announce the room in %s: %s", thread.id, exc)
            return
        binding.room_url, binding.room_up_message_id = url, message.id
        await self.store.set_room_up_post(binding.thread_id, url, message.id)
        log.info(
            "lobby watch: announced room %s in thread %s (%s)", room.id, thread.id, url,
        )
        # A new URL is a changed binding: it is where the host and port come from, so this is the
        # moment the room becomes reachable (or moved). Also covers a URL set while the bot was
        # down - the first poll after startup lands here, which is why startup itself needn't.
        # restart, since a regenerated room may leave the old connection looking healthy.
        await self.supervisor.restart(binding.thread_id)

    async def _edit_managed_post(self, binding: Binding, body: str) -> bool:
        """Rewrite the maintained post, skipping the edit when it would change nothing.

        Returns True whenever the post now reads as ``body`` - including the no-op case, so the
        caller's bookkeeping still runs. A closed room is refreshed on every poll for a day, so
        the identical-content check is what keeps that from being an edit per minute.
        """
        thread = self.get_channel(binding.thread_id) or await self._safe_fetch_channel(
            binding.thread_id
        )
        if not isinstance(thread, discord.Thread):
            return False
        try:
            message = await thread.fetch_message(binding.managed_message_id)
            if message.content == body:
                return True
            await message.edit(content=body, allowed_mentions=discord.AllowedMentions.none())
            # Every other upkeep step logs the change it makes; this one is the most frequent, so
            # its silence made a refresh that *did* something look identical to one that didn't.
            log.info("lobby watch: updated the post in thread %s", binding.thread_id)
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
        """Post a room's relayed output into its Discord thread.

        Relayed text is whatever players typed in the Archipelago room - untrusted, so mentions are
        defused here as well as blocked by the client-wide AllowedMentions.
        """
        channel = self.get_channel(thread_id) or await self._safe_fetch_channel(thread_id)
        if channel is None:
            return
        try:
            await channel.send(escape_mentions(_truncate(text)))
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
