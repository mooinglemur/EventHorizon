"""The ``/ap`` slash command group: thread↔room binding + admin actions.

All commands are gated to the configured privileged roles and must be run inside a forum thread.
Binding commands manage the persisted per-thread binding and (re)start the connection supervisor;
admin-action commands proxy to ``!admin /...`` on the thread's live room.
"""

from __future__ import annotations

import logging

import discord
from discord import app_commands
from discord.ext import commands

from .. import audit
from ..archipelago import feed
from ..archipelago.client import AdminAuthError
from ..archipelago.resolver import normalize_room_url
from ..archipelago.supervisor import NotLiveError
from ..db import Binding, Source, Status, WatchRule
from ..lobby_api import LobbyApiError, normalize_hashtag
from ..lobby_post import parse_keywords

log = logging.getLogger(__name__)


def _bot(interaction: discord.Interaction):
    # The client is always our EventHorizonBot; typed loosely to avoid a circular import.
    return interaction.client


def log_command(
    interaction: discord.Interaction,
    *,
    command: str | None = None,
    params: dict | None = None,
    outcome: str | None = None,
) -> None:
    """Emit one INFO audit line for a command (or modal) interaction.

    Called from ``APGroup.interaction_check``, which runs exactly once per ``/ap`` invocation -
    for nested groups discord.py only runs the *immediate* parent's check, so there's no double
    logging. Modal submissions don't pass through a check and log themselves.
    """
    if command is None:
        invoked = interaction.command
        command = f"/{invoked.qualified_name}" if invoked is not None else "/?"
    if params is None:
        namespace = getattr(interaction, "namespace", None)
        params = dict(vars(namespace)) if namespace is not None else {}
    user = interaction.user
    log.info(
        "%s",
        audit.format_invocation(
            command=command,
            user=getattr(user, "name", "?"),
            user_id=getattr(user, "id", None),
            guild_id=interaction.guild_id,
            channel_id=interaction.channel_id,
            params=params,
            outcome=outcome,
        ),
    )


async def _require_thread(interaction: discord.Interaction) -> discord.Thread | None:
    channel = interaction.channel
    if not isinstance(channel, discord.Thread):
        await interaction.response.send_message(
            "Run this inside the room's forum thread.", ephemeral=True
        )
        return None
    if not _bot(interaction).is_channel_allowed(interaction.guild_id, channel.parent_id):
        log_command(interaction, outcome="denied: channel not allowed")
        await interaction.response.send_message(
            "`/ap` isn't enabled in this channel. A bot admin can allow it with "
            "`/ap access channel_add`.",
            ephemeral=True,
        )
        return None
    return channel


def _channel_allowlist_warning(bot, guild_id: int | None, channel) -> str:
    """Warn when auto-threads would land somewhere ``/ap`` is switched off.

    The watcher opens threads wherever a watch rule points and never consults the ``/ap`` channel
    allowlist - the two settings answer different questions ("where do auto-threads go" vs "where
    may people run ``/ap``"), and keeping them independent is deliberate. But a rule aimed outside a
    *non-empty* allowlist yields bot-managed threads in which every ``/ap`` command is refused,
    which is almost never intended. Uses the same predicate as the refusal itself, so the warning
    can't drift from the behaviour. Empty allowlist == unrestricted == no warning.
    """
    if bot.is_channel_allowed(guild_id, channel.id):
        return ""
    return (
        f"\n\n⚠️ `/ap` isn't enabled in {channel.mention}, so commands like `/ap slot` and "
        f"`/ap release` will be refused in the threads opened there. A bot admin can allow it "
        f"with `/ap access channel_add`."
    )


def _forum_channel_from(interaction: discord.Interaction, value) -> discord.ForumChannel | None:
    """The real ForumChannel behind a namespace value, or None.

    In an **autocomplete** interaction a channel option arrives as ``AppCommandChannel`` - a partial
    built from the interaction payload, carrying id/name/type and *not* ``available_tags``. Reading
    the tags off it silently yields nothing, so the partial has to be resolved against the cache
    first. (A command callback is handed the full channel, which is why only autocomplete was
    affected.) ``resolve()`` is cache-only and can miss, so fall back to the client's own lookup.
    """
    if isinstance(value, discord.ForumChannel):
        return value
    channel_id = getattr(value, "id", None)
    if channel_id is None:
        return None
    resolved = value.resolve() if hasattr(value, "resolve") else None
    if resolved is None:
        resolved = _bot(interaction).get_channel(channel_id)
    return resolved if isinstance(resolved, discord.ForumChannel) else None


def stranded_watch_rules(bot, guild_id: int | None) -> list:
    """Watch rules whose destination channel is outside a non-empty ``/ap`` allowlist.

    "Stranded" because the watcher will still open threads there - they just end up somewhere no
    one can run `/ap`. Sorted by hashtag for a stable listing. See ``_channel_allowlist_warning``
    for why the two settings are independent in the first place.
    """
    rules = bot.watch_rules.get(guild_id) or {}
    return [
        rule
        for _, rule in sorted(rules.items())
        if not bot.is_channel_allowed(guild_id, rule.channel_id)
    ]


class PasswordModal(discord.ui.Modal, title="Set room passwords"):
    """Private popup for the room's two Archipelago passwords (never shown in the channel):

    - **Admin password** (host.yaml ``server_password``) - required for ``!admin`` actions.
    - **Connect password** (host.yaml ``password``) - only if the room requires one to join.

    A blank field leaves that password unchanged. Inputs are built per-instance so values can't
    leak across concurrent modals.
    """

    def __init__(self, cog: APCog, thread_id: int) -> None:
        super().__init__()
        self._cog = cog
        self._thread_id = thread_id
        self.admin: discord.ui.TextInput = discord.ui.TextInput(
            label="Admin password (!admin login)",
            placeholder="blank = leave unchanged",
            style=discord.TextStyle.short,
            required=False,
            max_length=200,
        )
        self.connect: discord.ui.TextInput = discord.ui.TextInput(
            label="Connect/join password (optional)",
            placeholder="only if the room needs one to join; blank = unchanged",
            style=discord.TextStyle.short,
            required=False,
            max_length=200,
        )
        self.add_item(self.admin)
        self.add_item(self.connect)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self._cog._store_passwords(
            interaction,
            self._thread_id,
            admin=str(self.admin.value),
            connect=str(self.connect.value),
        )


class SlotModal(discord.ui.Modal, title="Set spectator slot name"):
    """Popup for the Archipelago slot the bot connects as (required - no slotless spectators).

    Pre-filled with a suggested slot when we can derive one from the lobby, but always editable and
    confirmed here so it's explicitly set at bind time. The TextInput is built per-instance (not a
    shared class attribute) so a per-user ``default`` can't leak across concurrent modals.
    """

    def __init__(self, cog: APCog, thread_id: int, default: str | None = None) -> None:
        super().__init__()
        self._cog = cog
        self._thread_id = thread_id
        self.slot: discord.ui.TextInput = discord.ui.TextInput(
            label="Archipelago slot (player) name",
            placeholder="An existing slot in the room; the bot connects as this player",
            style=discord.TextStyle.short,
            required=True,
            max_length=100,
            default=default or None,
        )
        self.add_item(self.slot)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self._cog._store_slot_name(interaction, self._thread_id, str(self.slot.value).strip())


class APGroup(app_commands.Group):
    # Commands anyone in the thread may run, by qualified name so a same-named subcommand in a
    # nested group can't inherit the exemption. `/ap connect` is a low-stakes retry signal: it can
    # only ask the bot to do what the next privileged command would make it do anyway, and it
    # cannot change a binding, read a secret, or touch the room.
    OPEN_COMMANDS = frozenset({"ap connect"})

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        command = interaction.command
        if command is not None and command.qualified_name in self.OPEN_COMMANDS:
            log_command(interaction)
            return True
        if _bot(interaction).is_privileged(interaction.user, interaction.guild_id):
            log_command(interaction)
            return True
        log_command(interaction, outcome="denied: not privileged")
        await interaction.response.send_message(
            "You don't have permission to use `/ap`.", ephemeral=True
        )
        return False


class APCog(commands.Cog):
    ap = APGroup(name="ap", description="Archipelago room administration")
    # Access control lives in a nested group so the top-level /ap stays under Discord's 25-subcommand
    # cap. It must be an APGroup (not a plain Group): discord.py runs the *immediate* parent's
    # interaction_check for nested commands and does not walk up to /ap, so the access group needs its
    # own is_privileged gate - the list subcommands (admins/roles/channels) rely on it. Mutating
    # subcommands additionally enforce admin via _require_guild_admin.
    access = APGroup(
        name="access",
        description="Manage who may use /ap and in which channels (admins only)",
        parent=ap,
    )
    # Lobby hashtag watch config, per guild. Also an APGroup so the `list` subcommand is gated to
    # privileged users (immediate-parent interaction_check); add/remove additionally require admin.
    watch = APGroup(
        name="watch",
        description="Watch ap-lobby hashtags to auto-track rooms (admins only)",
        parent=ap,
    )
    # Discord forum tag -> keyword mapping. A sibling subgroup rather than `/ap watch tags …`:
    # Discord allows only two levels (command -> subgroup -> subcommand), so no third level exists.
    tags = APGroup(
        name="tags",
        description="Map a forum channel's tags to words found in a room (admins only)",
        parent=ap,
    )

    def __init__(self, bot) -> None:
        self.bot = bot

    # ================= Binding commands =================

    @ap.command(name="lobby", description="Bind this thread to an ap-lobby.ionium.us room UUID.")
    @app_commands.describe(room_uuid="The lobby room's UUID (stable from signup day).")
    async def lobby(self, interaction: discord.Interaction, room_uuid: str) -> None:
        thread = await _require_thread(interaction)
        if thread is None:
            return
        binding = Binding(
            thread_id=thread.id,
            guild_id=interaction.guild_id or 0,
            source=Source.LOBBY,
            lobby_room_id=room_uuid.strip(),
            status=Status.PENDING,
        )
        await self._save_and_start(interaction, binding, note="Will connect once the room is hosted.")

    @ap.command(name="room", description="Bind this thread to an archipelago.gg room URL.")
    @app_commands.describe(url="An archipelago.gg/room/<key> link (https:// optional).")
    async def room(self, interaction: discord.Interaction, url: str) -> None:
        thread = await _require_thread(interaction)
        if thread is None:
            return
        normalized = normalize_room_url(url)
        if normalized is None:
            await interaction.response.send_message(
                "That doesn't look like a room URL. Paste the room link, e.g. "
                "`https://archipelago.gg/room/<key>` - the `https://` is optional.",
                ephemeral=True,
            )
            return
        url = normalized
        binding = Binding(
            thread_id=thread.id,
            guild_id=interaction.guild_id or 0,
            source=Source.URL,
            room_url=url,
            status=Status.PENDING,
        )
        await self._save_and_start(interaction, binding, note="Port is re-resolved on each connect.")

    @ap.command(name="bind", description="Manually bind this thread to a host:port (self-hosted).")
    @app_commands.describe(connect="host:port of the Archipelago server")
    async def bind(self, interaction: discord.Interaction, connect: str) -> None:
        thread = await _require_thread(interaction)
        if thread is None:
            return
        host, _, port_s = connect.strip().partition(":")
        if not host or not port_s.isdigit():
            await interaction.response.send_message(
                "Use `host:port`, e.g. `archipelago.gg:38281`.", ephemeral=True
            )
            return
        binding = Binding(
            thread_id=thread.id,
            guild_id=interaction.guild_id or 0,
            source=Source.MANUAL,
            host=host,
            port=int(port_s),
            status=Status.PENDING,
        )
        await self._save_and_start(interaction, binding, note=f"Bound to {host}:{port_s}.")

    @ap.command(name="password", description="Set the room's admin/connect passwords (private popup).")
    async def password(self, interaction: discord.Interaction) -> None:
        thread = await _require_thread(interaction)
        if thread is None:
            return
        binding = await self.bot.store.get(thread.id)
        if binding is None:
            await interaction.response.send_message(
                "This thread isn't bound yet. Use `/ap lobby`, `/ap room`, or `/ap bind` first.",
                ephemeral=True,
            )
            return
        # Collect the secret via a modal so it never appears in the channel.
        await interaction.response.send_modal(PasswordModal(self, thread.id))

    async def _store_passwords(
        self, interaction: discord.Interaction, thread_id: int, *, admin: str, connect: str
    ) -> None:
        # Blank field = leave that password unchanged.
        updated: list[str] = []
        if admin.strip():
            await self.bot.store.set_admin_password(thread_id, self.bot.secrets.encrypt(admin.strip()))
            updated.append("admin password")
        if connect.strip():
            await self.bot.store.set_connect_password(
                thread_id, self.bot.secrets.encrypt(connect.strip())
            )
            updated.append("connect password")
        # Log that passwords changed and which ones - never the values themselves. ("admin"/
        # "connect" rather than the full labels: bare `password` in a value trips the redactor.)
        changed = "+".join(kind for kind, label in (("admin", "admin password"),
                                                    ("connect", "connect password"))
                           if label in updated)
        log_command(
            interaction,
            command="/ap password (modal)",
            params={"thread": thread_id, "set": changed or "nothing"},
        )
        if not updated:
            await interaction.response.send_message(
                "No changes - both fields were blank.", ephemeral=True
            )
            return
        note = ""
        if admin.strip() and self.bot.supervisor.admin_error(thread_id) is not None:
            # Already in the room but without admin: log in on the open connection rather than
            # dropping it. The feed keeps flowing and nobody sees a reconnect.
            if await self.bot.supervisor.authenticate(thread_id, admin.strip()):
                note = " `!admin` commands now work - no reconnect needed."
            else:
                note = " The room still refuses that admin password."
        else:
            self.bot.supervisor.start(thread_id)  # (re)connect now that credentials changed
        await interaction.response.send_message(
            "Stored (encrypted): " + ", ".join(updated) + "." + note, ephemeral=True
        )

    @ap.command(name="slot", description="Set the Archipelago spectator slot the bot connects as.")
    async def slot(self, interaction: discord.Interaction) -> None:
        thread = await _require_thread(interaction)
        if thread is None:
            return
        binding = await self.bot.store.get(thread.id)
        if binding is None:
            await interaction.response.send_message(
                "This thread isn't bound yet. Use `/ap lobby`, `/ap room`, or `/ap bind` first.",
                ephemeral=True,
            )
            return
        default = binding.slot_name or await self._suggest_slot(binding, interaction.user.id)
        await interaction.response.send_modal(SlotModal(self, thread.id, default=default))

    async def _suggest_slot(self, binding: Binding, discord_user_id: int) -> str | None:
        """Best-effort slot suggestion for the modal default (lobby rooms only)."""
        if binding.source is Source.LOBBY and binding.lobby_room_id:
            try:
                room = await self.bot.lobby.get_room(binding.lobby_room_id)
                suggested = room.suggest_slot_name(prefer_discord_id=discord_user_id)
                if suggested:
                    return suggested
            except LobbyApiError:
                pass
        return self.bot.config.bot_slot_name or None

    async def _store_slot_name(
        self, interaction: discord.Interaction, thread_id: int, slot_name: str
    ) -> None:
        if not slot_name:
            await interaction.response.send_message("Slot name can't be empty.", ephemeral=True)
            return
        log_command(
            interaction,
            command="/ap slot (modal)",
            params={"thread": thread_id, "slot": slot_name},
        )
        await self.bot.store.set_slot_name(thread_id, slot_name)
        live = self.bot.supervisor.is_live(thread_id)
        # Answer before the restart: the interaction has a 3s window and rejoining takes a moment.
        await interaction.response.send_message(
            f"Spectator slot set to `{slot_name}`."
            + (" Rejoining the room as that slot." if live else ""),
            ephemeral=True,
        )
        # restart, not start: the slot is sent in the Connect handshake, so unlike the admin
        # password it cannot be changed on an open session - and start() no-ops while live, which
        # would leave the bot spectating as the slot it joined with.
        await self.bot.supervisor.restart(thread_id)

    @ap.command(name="feed", description="Set/adjust what room activity is relayed into this thread.")
    @app_commands.describe(
        preset="Quick preset (overrides the per-category toggles below)",
        chat="Relay chat",
        joins="Relay joins/leaves",
        progress="Relay goals/releases/collects",
        commands="Relay command/server output, including /countdown",
    )
    @app_commands.choices(
        preset=[app_commands.Choice(name=label, value=value)
                for value, label in feed.PRESET_CHOICES],
    )
    async def feed(
        self,
        interaction: discord.Interaction,
        preset: app_commands.Choice[str] | None = None,
        chat: bool | None = None,
        joins: bool | None = None,
        progress: bool | None = None,
        commands: bool | None = None,
    ) -> None:
        """No toggles for items or hints: they are unrelayable, not merely off - see ``feed``."""
        thread = await _require_thread(interaction)
        if thread is None:
            return
        binding = await self.bot.store.get(thread.id)
        if binding is None:
            await interaction.response.send_message(
                "This thread isn't bound yet. Use `/ap lobby`, `/ap room`, or `/ap bind` first.",
                ephemeral=True,
            )
            return

        toggles = {"chat": chat, "joins": joins, "progress": progress, "commands": commands}
        specified = {cat: on for cat, on in toggles.items() if on is not None}

        if preset is not None:
            new_mode = preset.value
        elif not specified:
            # Nothing to change - just report the current filter.
            await interaction.response.send_message(
                f"Current feed filter: **{feed.describe(binding.feed_mode)}**", ephemeral=True
            )
            return
        else:
            # Compose on top of the current filter (start from its expanded category set).
            cats = feed.expand(binding.feed_mode)
            for cat, on in specified.items():
                cats.add(cat) if on else cats.discard(cat)
            new_mode = feed.to_mode(cats)

        await self.bot.store.set_feed_mode(thread.id, new_mode)
        self.bot.supervisor.set_feed_mode(thread.id, new_mode)  # applies live if connected
        await interaction.response.send_message(
            f"Feed filter set to **{feed.describe(new_mode)}** for this thread.", ephemeral=True
        )

    @ap.command(name="status", description="Show this thread's room binding and connection state.")
    async def status(self, interaction: discord.Interaction) -> None:
        thread = await _require_thread(interaction)
        if thread is None:
            return
        binding = await self.bot.store.get(thread.id)
        if binding is None:
            await interaction.response.send_message("This thread is not bound.", ephemeral=True)
            return
        live = self.bot.supervisor.is_live(thread.id)
        admin_problem = self.bot.supervisor.admin_error(thread.id)
        target = binding.lobby_room_id or binding.room_url or (
            f"{binding.host}:{binding.port}" if binding.host else "?"
        )
        admin_pw = "yes" if binding.server_password_enc else "no"
        connect_pw = "yes" if binding.connect_password_enc else "no"
        await interaction.response.send_message(
            f"**Source:** {binding.source.value}\n"
            f"**Target:** {target}\n"
            f"**Spectator slot:** {f'`{binding.slot_name}`' if binding.slot_name else '- (set `/ap slot`)'}\n"
            f"**Last host:port:** {binding.host or '-'}:{binding.port or '-'}\n"
            f"**Admin password:** {admin_pw}   **Connect password:** {connect_pw}\n"
            f"**Feed relay:** {binding.feed_mode}\n"
            f"**State:** {'CLOSED' if binding.closed else ('LIVE' if live else binding.status.value)}"
            # Being in the room and being able to administer it are separate; LIVE alone would
            # imply the admin commands work.
            + (f"\n⚠️ **`!admin` unavailable:** {admin_problem}" if admin_problem else ""),
            ephemeral=True,
        )

    @ap.command(name="close", description="Close this room: disconnect and stop reconnecting (keeps the binding).")
    async def close(self, interaction: discord.Interaction) -> None:
        thread = await _require_thread(interaction)
        if thread is None:
            return
        binding = await self.bot.store.get(thread.id)
        if binding is None:
            await interaction.response.send_message("This thread is not bound.", ephemeral=True)
            return
        await self.bot.store.set_closed(thread.id, True)
        await self.bot.supervisor.stop(thread.id)  # disconnect + cancel tasks
        await interaction.response.send_message(
            "Room **closed** - disconnected and won't reconnect. Config is kept; `/ap open` to reopen.",
            ephemeral=True,
        )

    @ap.command(name="open", description="Reopen a closed room (it will reconnect on demand).")
    async def open(self, interaction: discord.Interaction) -> None:
        thread = await _require_thread(interaction)
        if thread is None:
            return
        binding = await self.bot.store.get(thread.id)
        if binding is None:
            await interaction.response.send_message("This thread is not bound.", ephemeral=True)
            return
        if not binding.closed:
            await interaction.response.send_message("This room isn't closed.", ephemeral=True)
            return
        await self.bot.store.set_closed(thread.id, False)
        await interaction.response.send_message(
            "Room **reopened** - it will connect on the next command.", ephemeral=True
        )

    @ap.command(name="connect", description="Ask the bot to (re)connect to this thread's room.")
    async def connect(self, interaction: discord.Interaction) -> None:
        """Deliberately open to anyone in the thread (see ``APGroup.OPEN_COMMANDS``).

        The bot never reconnects on its own after a drop, so without this the room stays dormant
        until someone privileged happens to run a command. Asking it to retry is harmless - it
        changes nothing and reveals nothing - so it needn't be a privilege.
        """
        thread = await _require_thread(interaction)
        if thread is None:
            return
        binding = await self.bot.store.get(thread.id)
        if binding is None:
            await interaction.response.send_message(
                "This thread isn't bound to a room.", ephemeral=True
            )
            return
        if binding.closed:
            await interaction.response.send_message(
                "This room is **closed**. Use `/ap open` to reopen it.", ephemeral=True
            )
            return
        if self.bot.supervisor.is_live(thread.id):
            await interaction.response.send_message("Already connected.", ephemeral=True)
            return
        await interaction.response.defer(thinking=True, ephemeral=True)
        if await self.bot.supervisor.connect_now(thread.id):
            # The thread has already seen the public "connected" message by now.
            problem = self.bot.supervisor.admin_error(thread.id)
            await interaction.followup.send(
                f"Connected, but `!admin` is unavailable: {problem}" if problem else "Connected.",
                ephemeral=True,
            )
        elif not binding.slot_name:
            await interaction.followup.send(
                "No spectator slot is set yet - someone needs to run `/ap slot` first.",
                ephemeral=True,
            )
        else:
            await interaction.followup.send(
                "Couldn't reach the room. If it isn't hosted yet I'll keep checking; "
                "otherwise try again once it's up.",
                ephemeral=True,
            )

    @ap.command(name="unbind", description="Disconnect and forget this thread's room binding.")
    async def unbind(self, interaction: discord.Interaction) -> None:
        thread = await _require_thread(interaction)
        if thread is None:
            return
        await self.bot.supervisor.stop(thread.id)
        existed = await self.bot.store.delete(thread.id)
        await interaction.response.send_message(
            "Unbound." if existed else "This thread wasn't bound.", ephemeral=True
        )

    async def _save_and_start(
        self, interaction: discord.Interaction, binding: Binding, *, note: str
    ) -> None:
        # One thread per lobby room per guild (DB enforces UNIQUE(guild_id, lobby_room_id)); catch a
        # collision here with a helpful message instead of letting the insert error out.
        if binding.lobby_room_id:
            other = await self.bot.store.get_by_lobby_room(
                binding.guild_id, binding.lobby_room_id
            )
            if other is not None and other.thread_id != binding.thread_id:
                await interaction.response.send_message(
                    f"That lobby room is already bound to <#{other.thread_id}>. "
                    "Unbind it there first (`/ap unbind`).",
                    ephemeral=True,
                )
                return
        # Preserve already-stored secrets/slot across a rebind of the same thread.
        existing = await self.bot.store.get(binding.thread_id)
        if existing and existing.server_password_enc and not binding.server_password_enc:
            binding.server_password_enc = existing.server_password_enc
        if existing and existing.connect_password_enc and not binding.connect_password_enc:
            binding.connect_password_enc = existing.connect_password_enc
        if existing and existing.slot_name and not binding.slot_name:
            binding.slot_name = existing.slot_name
        await self.bot.store.upsert(binding)
        needs = []
        if not binding.slot_name:
            needs.append("`/ap slot`")
        if not binding.server_password_enc:
            needs.append("`/ap password`")
        hint = f" Next: set {' and '.join(needs)}." if needs else ""
        # Answer first: the interaction has a 3s window and a restart tears down a live connection.
        await interaction.response.send_message(f"Bound. {note}{hint}", ephemeral=True)
        # restart, not start: the coordinates just changed, so an existing connection is stale.
        await self.bot.supervisor.restart(binding.thread_id)

    # ================= Access control (guild admins) =================

    async def _require_guild_admin(self, interaction: discord.Interaction) -> bool:
        if interaction.guild_id is None:
            await interaction.response.send_message("Run this in a server.", ephemeral=True)
            return False
        if self.bot.is_guild_admin(interaction.user, interaction.guild_id):
            return True
        log_command(interaction, outcome="denied: not a bot admin")
        await interaction.response.send_message(
            "Only a bot admin for this server (or a global super-admin) can do that.", ephemeral=True
        )
        return False

    @access.command(name="admin_add", description="Add a bot admin for this server (admins only).")
    @app_commands.describe(user="User to grant bot-admin (can manage roles and admins here)")
    async def admin_add(self, interaction: discord.Interaction, user: discord.User) -> None:
        if not await self._require_guild_admin(interaction):
            return
        await self.bot.add_guild_admin(interaction.guild_id, user.id)
        await interaction.response.send_message(
            f"Added {user.mention} as a bot admin for this server.", ephemeral=True
        )

    @access.command(
        name="admin_remove", description="Remove a bot admin for this server (admins only)."
    )
    @app_commands.describe(user="User to remove from this server's bot admins")
    async def admin_remove(self, interaction: discord.Interaction, user: discord.User) -> None:
        if not await self._require_guild_admin(interaction):
            return
        admins = self.bot.guild_admin_ids.get(interaction.guild_id, set())
        # Guard against locking the server out: don't remove the last admin unless a super-admin exists.
        if admins == {user.id} and not self.bot.config.super_admin_ids:
            await interaction.response.send_message(
                "That's the last bot admin and there are no super-admins - add another admin first "
                "so the server doesn't get locked out.",
                ephemeral=True,
            )
            return
        await self.bot.remove_guild_admin(interaction.guild_id, user.id)
        await interaction.response.send_message(
            f"Removed {user.mention} as a bot admin for this server.", ephemeral=True
        )

    @access.command(name="admins", description="List this server's bot admins.")
    async def admins(self, interaction: discord.Interaction) -> None:
        if interaction.guild_id is None:
            await interaction.response.send_message("Run this in a server.", ephemeral=True)
            return
        admin_ids = sorted(self.bot.guild_admin_ids.get(interaction.guild_id, set()))
        supers = sorted(self.bot.config.super_admin_ids)
        admins = ", ".join(f"<@{a}>" for a in admin_ids) or "(none)"
        await interaction.response.send_message(
            f"**Bot admins (this server):** {admins}\n"
            f"**Super-admins (global):** {', '.join(f'<@{s}>' for s in supers) or '(none)'}",
            ephemeral=True,
        )

    @access.command(
        name="grant", description="Grant a role permission to use /ap here (admins only)."
    )
    @app_commands.describe(role="Role whose members may use /ap commands in this server")
    async def grant(self, interaction: discord.Interaction, role: discord.Role) -> None:
        if not await self._require_guild_admin(interaction):
            return
        await self.bot.add_privileged_role(role.guild.id, role.id)
        await interaction.response.send_message(
            f"Granted `/ap` access to {role.mention} in this server.", ephemeral=True
        )

    @access.command(
        name="revoke", description="Revoke a role's /ap permission here (admins only)."
    )
    @app_commands.describe(role="Role to remove from this server's privileged list")
    async def revoke(self, interaction: discord.Interaction, role: discord.Role) -> None:
        if not await self._require_guild_admin(interaction):
            return
        await self.bot.remove_privileged_role(role.guild.id, role.id)
        await interaction.response.send_message(
            f"Revoked `/ap` access from {role.mention} in this server.", ephemeral=True
        )

    @access.command(name="roles", description="List roles allowed to use /ap in this server.")
    async def roles(self, interaction: discord.Interaction) -> None:
        if interaction.guild_id is None:
            await interaction.response.send_message("Run this in a server.", ephemeral=True)
            return
        ids = sorted(self.bot.privileged_role_ids.get(interaction.guild_id, set()))
        lines = [f"<@&{rid}>" for rid in ids] or ["(none - admins only)"]
        await interaction.response.send_message(
            "**Privileged roles (this server):**\n" + "\n".join(lines), ephemeral=True
        )

    @access.command(
        name="channel_add",
        description="Allow /ap in a channel's threads (forum or text) (admins only).",
    )
    @app_commands.describe(channel="Forum or text channel whose threads may use /ap")
    async def channel_add(
        self,
        interaction: discord.Interaction,
        channel: discord.ForumChannel | discord.TextChannel,
    ) -> None:
        if not await self._require_guild_admin(interaction):
            return
        await self.bot.add_allowed_channel(interaction.guild_id, channel.id)
        await interaction.response.send_message(
            f"`/ap` is now allowed in {channel.mention}. (Restricting to specific channels; "
            "run `/ap access channels` to see the list.)",
            ephemeral=True,
        )

    @access.command(
        name="channel_remove",
        description="Stop allowing /ap in a channel (admins only).",
    )
    @app_commands.describe(channel="Forum or text channel to remove from the /ap allowlist")
    async def channel_remove(
        self,
        interaction: discord.Interaction,
        channel: discord.ForumChannel | discord.TextChannel,
    ) -> None:
        if not await self._require_guild_admin(interaction):
            return
        await self.bot.remove_allowed_channel(interaction.guild_id, channel.id)
        remaining = self.bot.allowed_channel_ids.get(interaction.guild_id, set())
        note = (
            " The allowlist is now empty, so `/ap` works in **any** thread again."
            if not remaining
            else ""
        )
        # The mirror of the /ap watch add warning: this removal can strand watch rules that were
        # fine a moment ago. Computed after the removal, so it reflects the new allowlist.
        stranded = stranded_watch_rules(self.bot, interaction.guild_id)
        if stranded:
            listed = ", ".join(f"`#{r.hashtag}` -> <#{r.channel_id}>" for r in stranded)
            note += (
                f"\n\n⚠️ These watched hashtags now open threads where `/ap` is refused: {listed}. "
                "Re-allow the channel, or point the hashtag elsewhere with `/ap watch add`."
            )
        await interaction.response.send_message(
            f"`/ap` is no longer allowed in {channel.mention}.{note}", ephemeral=True
        )

    @access.command(name="channels", description="List channels where /ap is allowed.")
    async def channels(self, interaction: discord.Interaction) -> None:
        if interaction.guild_id is None:
            await interaction.response.send_message("Run this in a server.", ephemeral=True)
            return
        ids = sorted(self.bot.allowed_channel_ids.get(interaction.guild_id, set()))
        if not ids:
            await interaction.response.send_message(
                "**Allowed channels (this server):** (none set - `/ap` works in any thread). "
                "Add one with `/ap access channel_add` to restrict it.",
                ephemeral=True,
            )
            return
        lines = "\n".join(f"<#{cid}>" for cid in ids)
        await interaction.response.send_message(
            "**Allowed channels (this server):**\n" + lines, ephemeral=True
        )

    # ================= Lobby hashtag watch (guild admins) =================

    @watch.command(
        name="add",
        description="Watch a lobby hashtag and set which channel its rooms open in (admins only).",
    )
    @app_commands.describe(
        hashtag="Lobby hashtag to watch, e.g. #mclabsync (the # is optional)",
        channel="Forum or text channel where this hashtag's threads are opened",
        ping_role="Role to ping when one of this hashtag's threads opens (optional)",
    )
    async def watch_add(
        self,
        interaction: discord.Interaction,
        hashtag: str,
        channel: discord.ForumChannel | discord.TextChannel,
        ping_role: discord.Role | None = None,
    ) -> None:
        if not await self._require_guild_admin(interaction):
            return
        tag = normalize_hashtag(hashtag)
        if not tag:
            await interaction.response.send_message(
                "Give a hashtag, e.g. `#mclabsync`.", ephemeral=True
            )
            return
        await self.bot.set_watch_rule(
            interaction.guild_id,
            WatchRule(
                hashtag=tag,
                channel_id=channel.id,
                ping_role_id=ping_role.id if ping_role else None,
            ),
        )
        ping = f" Pings {ping_role.mention}." if ping_role else ""
        await interaction.response.send_message(
            f"Watching `#{tag}` -> {channel.mention}.{ping} "
            "Open lobby rooms with that hashtag are checked about once a minute."
            + _channel_allowlist_warning(self.bot, interaction.guild_id, channel),
            ephemeral=True,
        )

    @watch.command(name="remove", description="Stop watching a lobby hashtag (admins only).")
    @app_commands.describe(hashtag="Lobby hashtag to stop watching (the # is optional)")
    async def watch_remove(self, interaction: discord.Interaction, hashtag: str) -> None:
        if not await self._require_guild_admin(interaction):
            return
        tag = normalize_hashtag(hashtag)
        removed = await self.bot.remove_watch_rule(interaction.guild_id, tag)
        await interaction.response.send_message(
            f"No longer watching `#{tag}`." if removed else f"`#{tag}` wasn't being watched.",
            ephemeral=True,
        )

    @watch.command(
        name="ping",
        description="Set (or clear) the role pinged for one watched hashtag (admins only).",
    )
    @app_commands.describe(
        hashtag="Which watched hashtag to change",
        role="Role to ping for this hashtag; omit to stop pinging",
    )
    async def watch_ping(
        self, interaction: discord.Interaction, hashtag: str, role: discord.Role | None = None
    ) -> None:
        if not await self._require_guild_admin(interaction):
            return
        tag = normalize_hashtag(hashtag)
        updated = await self.bot.set_watch_ping(
            interaction.guild_id, tag, role.id if role else None
        )
        if not updated:
            await interaction.response.send_message(
                f"`#{tag}` isn't being watched - add it with `/ap watch add` first.",
                ephemeral=True,
            )
            return
        msg = (
            f"New `#{tag}` threads will ping {role.mention}."
            if role
            else f"New `#{tag}` threads won't ping a role."
        )
        await interaction.response.send_message(msg, ephemeral=True)

    @watch.command(
        name="announce",
        description="Announce new rooms (and ping) in one channel instead of the thread (admins).",
    )
    @app_commands.describe(
        channel="Announcement or text channel for new-room posts; omit to go back to in-thread pings"
    )
    async def watch_announce(
        self, interaction: discord.Interaction, channel: discord.TextChannel | None = None
    ) -> None:
        if not await self._require_guild_admin(interaction):
            return
        await self.bot.set_announce_channel(interaction.guild_id, channel.id if channel else None)
        await interaction.response.send_message(
            f"New tracked rooms will be announced in {channel.mention}, with the hashtag's role "
            "pinged there instead of in the thread."
            if channel
            else "New tracked rooms will be announced in their own thread, pinging there.",
            ephemeral=True,
        )

    @watch.command(
        name="date_prefix",
        description="Prefix auto-thread names with a [YYYY-MM-DD] date - on by default (admins).",
    )
    @app_commands.describe(enabled="On (the default): prefix thread names with [YYYY-MM-DD]")
    async def watch_date_prefix(self, interaction: discord.Interaction, enabled: bool) -> None:
        if not await self._require_guild_admin(interaction):
            return
        await self.bot.set_date_prefix(interaction.guild_id, enabled)
        await interaction.response.send_message(
            "New auto-thread names will start with **`[YYYY-MM-DD]`** - the date already written "
            "into the room's name if there is one, otherwise the room's UTC close date."
            if enabled
            else "Auto-thread names will use the lobby room's name as-is.",
            ephemeral=True,
        )

    @watch.command(name="list", description="Show this server's lobby-watch config.")
    async def watch_list(self, interaction: discord.Interaction) -> None:
        if interaction.guild_id is None:
            await interaction.response.send_message("Run this in a server.", ephemeral=True)
            return
        rules = self.bot.watch_rules.get(interaction.guild_id) or {}
        stranded = {r.hashtag for r in stranded_watch_rules(self.bot, interaction.guild_id)}
        if rules:
            lines = []
            for tag, rule in sorted(rules.items()):
                ping = f" - pings <@&{rule.ping_role_id}>" if rule.ping_role_id else ""
                mark = " ⚠️" if tag in stranded else ""
                lines.append(f"`#{tag}` -> <#{rule.channel_id}>{ping}{mark}")
            body = "\n".join(lines)
            status = "✅ **active** - polling for these hashtags."
        else:
            body = "(none - add one with `/ap watch add`)"
            status = "⏸️ **inactive** - no hashtags watched."
        # A one-shot warning at config time scrolls away; the mismatch is worth showing every time.
        footnote = (
            "\n⚠️ = threads open in a channel where `/ap` is refused "
            "(`/ap access channel_add` to fix)."
            if stranded
            else ""
        )
        prefix_on = self.bot.date_prefix_enabled(interaction.guild_id)
        announce_id = self.bot.announce_channels.get(interaction.guild_id)
        announce = (
            f"<#{announce_id}>" if announce_id else "(none - roles are pinged in the thread)"
        )
        await interaction.response.send_message(
            f"**Lobby watch (this server)**\n"
            f"{body}\n"
            f"Announcement channel: {announce}\n"
            f"Thread-name date prefix: {'on' if prefix_on else 'off'}\n"
            f"{status}{footnote}",
            ephemeral=True,
        )

    # ================= Forum tag keywords (guild admins) =================

    async def _forum_tag_choices(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Autocomplete a tag name from the channel already picked in this same command."""
        channel = _forum_channel_from(interaction, getattr(interaction.namespace, "channel", None))
        if channel is None:
            return []
        current = current.lower()
        return [
            app_commands.Choice(name=tag.name, value=tag.name)
            for tag in channel.available_tags
            if current in tag.name.lower()
        ][:25]

    @staticmethod
    def _find_forum_tag(channel: discord.ForumChannel, name: str) -> discord.ForumTag | None:
        wanted = name.strip().lower()
        return next((t for t in channel.available_tags if t.name.lower() == wanted), None)

    @tags.command(
        name="set",
        description="Map a forum tag to words that, found in a room, apply it (admins only).",
    )
    @app_commands.describe(
        channel="Forum channel the tag belongs to",
        tag="Name of the forum tag (as shown in the channel's tag list)",
        keywords="Words to look for, comma- or space-separated. Lead with # to require the hashtag.",
    )
    @app_commands.autocomplete(tag=_forum_tag_choices)
    async def tags_set(
        self,
        interaction: discord.Interaction,
        channel: discord.ForumChannel,
        tag: str,
        keywords: str,
    ) -> None:
        if not await self._require_guild_admin(interaction):
            return
        forum_tag = self._find_forum_tag(channel, tag)
        if forum_tag is None:
            available = ", ".join(f"`{t.name}`" for t in channel.available_tags) or "(none)"
            await interaction.response.send_message(
                f"{channel.mention} has no tag named `{tag}`. Available: {available}",
                ephemeral=True,
            )
            return
        words = parse_keywords(keywords)
        if not words:
            await interaction.response.send_message(
                "Give at least one keyword, or use `/ap tags clear` to remove the mapping.",
                ephemeral=True,
            )
            return
        await self.bot.set_forum_tag_keywords(channel.id, forum_tag.id, words)
        shown = ", ".join(f"`{w}`" for w in words)
        # Spell out which way each keyword reads, since the '#' is easy to add or drop by accident.
        hashed = [w for w in words if w.startswith("#")]
        bare = [w for w in words if not w.startswith("#")]
        how = []
        if bare:
            how.append("bare or hashtagged")
        if hashed:
            how.append("hashtag required for " + ", ".join(f"`{w}`" for w in hashed))
        await interaction.response.send_message(
            f"`{forum_tag.name}` in {channel.mention} will be applied to rooms mentioning "
            f"{shown} ({'; '.join(how)}) in the room's name or description.",
            ephemeral=True,
        )

    @tags.command(name="clear", description="Remove a forum tag's keyword mapping (admins only).")
    @app_commands.describe(channel="Forum channel the tag belongs to", tag="Name of the forum tag")
    @app_commands.autocomplete(tag=_forum_tag_choices)
    async def tags_clear(
        self, interaction: discord.Interaction, channel: discord.ForumChannel, tag: str
    ) -> None:
        if not await self._require_guild_admin(interaction):
            return
        forum_tag = self._find_forum_tag(channel, tag)
        if forum_tag is None:
            await interaction.response.send_message(
                f"{channel.mention} has no tag named `{tag}`.", ephemeral=True
            )
            return
        await self.bot.set_forum_tag_keywords(channel.id, forum_tag.id, ())
        await interaction.response.send_message(
            f"`{forum_tag.name}` in {channel.mention} is no longer applied automatically.",
            ephemeral=True,
        )

    @tags.command(name="list", description="Show a forum channel's tag/keyword mappings.")
    @app_commands.describe(channel="Forum channel to show")
    async def tags_list(
        self, interaction: discord.Interaction, channel: discord.ForumChannel
    ) -> None:
        mapping = self.bot.forum_tag_keywords.get(channel.id) or {}
        by_id = {t.id: t for t in channel.available_tags}
        lines = []
        for tag_id, words in sorted(mapping.items()):
            found = by_id.get(tag_id)
            label = f"`{found.name}`" if found else f"(deleted tag {tag_id})"
            lines.append(f"{label} <- " + ", ".join(f"`{w}`" for w in words))
        unmapped = [t.name for t in channel.available_tags if t.id not in mapping]
        body = "\n".join(lines) if lines else "(no mappings - set one with `/ap tags set`)"
        extra = "\nUnmapped tags: " + ", ".join(f"`{n}`" for n in unmapped) if unmapped else ""
        await interaction.response.send_message(
            f"**Forum tags in {channel.mention}**\n{body}{extra}", ephemeral=True
        )

    # ================= Admin action commands =================

    @ap.command(name="players", description="List players connected to the room.")
    async def players(self, interaction: discord.Interaction) -> None:
        await self._admin(interaction, "/players")

    @ap.command(name="room_status", description="Show the room's server status.")
    async def room_status(self, interaction: discord.Interaction) -> None:
        await self._admin(interaction, "/status")

    @ap.command(name="release", description="Release (send out) a player's remaining items.")
    @app_commands.describe(player="Slot/player name to release (omit for the current default).")
    async def release(self, interaction: discord.Interaction, player: str | None = None) -> None:
        await self._admin(interaction, f"/release {player}".strip())

    @ap.command(name="collect", description="Collect a player's items to them.")
    async def collect(self, interaction: discord.Interaction) -> None:
        await self._admin(interaction, "/collect")

    @ap.command(name="send", description="Send an item to a player.")
    @app_commands.describe(player="Slot/player name", item="Item name")
    async def send(self, interaction: discord.Interaction, player: str, item: str) -> None:
        await self._admin(interaction, f"/send {player} {item}")

    @ap.command(name="hint", description="Create a hint for a player's item.")
    @app_commands.describe(player="Slot/player name", item="Item name")
    async def hint(self, interaction: discord.Interaction, player: str, item: str) -> None:
        await self._admin(interaction, f"/hint {player} {item}")

    @ap.command(name="option", description="Change a live server option.")
    @app_commands.describe(name="Option name (e.g. release_mode)", value="New value")
    async def option(self, interaction: discord.Interaction, name: str, value: str) -> None:
        await self._admin(interaction, f"/option {name} {value}")

    @ap.command(name="say", description="Send a raw chat/command line to the room.")
    @app_commands.describe(text="Raw text (a leading / runs a console command via admin).")
    async def say(self, interaction: discord.Interaction, text: str) -> None:
        await self._admin(interaction, text)

    async def _admin(self, interaction: discord.Interaction, command: str) -> None:
        thread = await _require_thread(interaction)
        if thread is None:
            return
        binding = await self.bot.store.get(thread.id)
        if binding is not None and binding.closed:
            await interaction.response.send_message(
                "This room is **closed**. Use `/ap open` to reopen it.", ephemeral=True
            )
            return
        # The line actually sent to the room - the slash command above doesn't always show it
        # verbatim (e.g. /ap release → "/release Foo"), and this is the privileged action.
        log_command(
            interaction,
            command="!admin",
            params={"thread": thread.id, "line": audit.redact_secrets(command)},
        )
        await interaction.response.defer(thinking=True)
        try:
            result = await self.bot.supervisor.run_admin(thread.id, command)
        except NotLiveError:
            await interaction.followup.send(
                "Couldn't reach the room - it may be idle, down, or not created yet. "
                "Try again in a moment, or check `/ap status`.",
                ephemeral=True,
            )
            return
        except AdminAuthError as exc:
            # In the room, but not as an admin - a different problem, with a different fix.
            await interaction.followup.send(
                f"I'm connected to the room but can't run `!admin` commands: {exc}",
                ephemeral=True,
            )
            return
        except LobbyApiError as exc:
            await interaction.followup.send(f"Lobby API error: {exc}", ephemeral=True)
            return
        body = result.strip() or "(no output)"
        await interaction.followup.send(f"`{command}`\n```\n{body[:1800]}\n```")


async def setup(bot) -> None:
    await bot.add_cog(APCog(bot))
