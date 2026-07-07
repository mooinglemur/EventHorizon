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

from ..archipelago.resolver import extract_room_key
from ..archipelago.supervisor import NotLiveError
from ..db import Binding, Source, Status
from ..lobby_api import LobbyApiError

log = logging.getLogger(__name__)


def _bot(interaction: discord.Interaction):
    # The client is always our EventHorizonBot; typed loosely to avoid a circular import.
    return interaction.client


async def _require_thread(interaction: discord.Interaction) -> discord.Thread | None:
    channel = interaction.channel
    if isinstance(channel, discord.Thread):
        return channel
    await interaction.response.send_message(
        "Run this inside the room's forum thread.", ephemeral=True
    )
    return None


class PasswordModal(discord.ui.Modal, title="Set room server password"):
    """Private popup for entering the server/admin password.

    A modal is shown only to the invoking user; the entered value is submitted directly to the bot
    and never appears in the channel — the safe way to hand a secret to the bot on Discord.
    """

    password: discord.ui.TextInput = discord.ui.TextInput(
        label="Server (admin) password",
        placeholder="The room's server_password (used for !admin login)",
        style=discord.TextStyle.short,
        required=True,
        max_length=200,
    )

    def __init__(self, cog: "APCog", thread_id: int) -> None:
        super().__init__()
        self._cog = cog
        self._thread_id = thread_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self._cog._store_password(interaction, self._thread_id, str(self.password.value))


class SlotModal(discord.ui.Modal, title="Set spectator slot name"):
    """Popup for the Archipelago slot the bot connects as (required — no slotless spectators).

    Pre-filled with a suggested slot when we can derive one from the lobby, but always editable and
    confirmed here so it's explicitly set at bind time. The TextInput is built per-instance (not a
    shared class attribute) so a per-user ``default`` can't leak across concurrent modals.
    """

    def __init__(self, cog: "APCog", thread_id: int, default: str | None = None) -> None:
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
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if _bot(interaction).is_privileged(interaction.user, interaction.guild_id):
            return True
        await interaction.response.send_message(
            "You don't have permission to use `/ap`.", ephemeral=True
        )
        return False


class APCog(commands.Cog):
    ap = APGroup(name="ap", description="Archipelago room administration")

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
    @app_commands.describe(url="An https://archipelago.gg/room/<key> link.")
    async def room(self, interaction: discord.Interaction, url: str) -> None:
        thread = await _require_thread(interaction)
        if thread is None:
            return
        url = url.strip()
        if extract_room_key(url) is None and "://" not in url:
            await interaction.response.send_message(
                "That doesn't look like a room URL.", ephemeral=True
            )
            return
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

    @ap.command(name="password", description="Set/replace the server (admin) password (private popup).")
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

    async def _store_password(
        self, interaction: discord.Interaction, thread_id: int, password: str
    ) -> None:
        await self.bot.store.set_password(thread_id, self.bot.secrets.encrypt(password))
        self.bot.supervisor.start(thread_id)  # (re)connect now that we have a password
        await interaction.response.send_message("Password stored (encrypted).", ephemeral=True)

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
        await self.bot.store.set_slot_name(thread_id, slot_name)
        self.bot.supervisor.start(thread_id)  # (re)connect now that we have a slot
        await interaction.response.send_message(
            f"Spectator slot set to `{slot_name}`.", ephemeral=True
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
        target = binding.lobby_room_id or binding.room_url or (
            f"{binding.host}:{binding.port}" if binding.host else "?"
        )
        has_pw = "yes" if binding.server_password_enc else "no"
        await interaction.response.send_message(
            f"**Source:** {binding.source.value}\n"
            f"**Target:** {target}\n"
            f"**Spectator slot:** {f'`{binding.slot_name}`' if binding.slot_name else '— (set `/ap slot`)'}\n"
            f"**Last host:port:** {binding.host or '—'}:{binding.port or '—'}\n"
            f"**Password set:** {has_pw}\n"
            f"**State:** {'LIVE' if live else binding.status.value}",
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
        # Preserve already-stored secrets/slot across a rebind of the same thread.
        existing = await self.bot.store.get(binding.thread_id)
        if existing and existing.server_password_enc and not binding.server_password_enc:
            binding.server_password_enc = existing.server_password_enc
        if existing and existing.slot_name and not binding.slot_name:
            binding.slot_name = existing.slot_name
        await self.bot.store.upsert(binding)
        self.bot.supervisor.start(binding.thread_id)
        needs = []
        if not binding.slot_name:
            needs.append("`/ap slot`")
        if not binding.server_password_enc:
            needs.append("`/ap password`")
        hint = f" Next: set {' and '.join(needs)}." if needs else ""
        await interaction.response.send_message(f"Bound. {note}{hint}", ephemeral=True)

    # ================= Access control (guild admins) =================

    async def _require_guild_admin(self, interaction: discord.Interaction) -> bool:
        if interaction.guild_id is None:
            await interaction.response.send_message("Run this in a server.", ephemeral=True)
            return False
        if self.bot.is_guild_admin(interaction.user, interaction.guild_id):
            return True
        await interaction.response.send_message(
            "Only a bot admin for this server (or a global super-admin) can do that.", ephemeral=True
        )
        return False

    @ap.command(name="admin_add", description="Add a bot admin for this server (admins only).")
    @app_commands.describe(user="User to grant bot-admin (can manage roles and admins here)")
    async def admin_add(self, interaction: discord.Interaction, user: discord.User) -> None:
        if not await self._require_guild_admin(interaction):
            return
        await self.bot.add_guild_admin(interaction.guild_id, user.id)
        await interaction.response.send_message(
            f"Added {user.mention} as a bot admin for this server.", ephemeral=True
        )

    @ap.command(name="admin_remove", description="Remove a bot admin for this server (admins only).")
    @app_commands.describe(user="User to remove from this server's bot admins")
    async def admin_remove(self, interaction: discord.Interaction, user: discord.User) -> None:
        if not await self._require_guild_admin(interaction):
            return
        admins = self.bot.guild_admin_ids.get(interaction.guild_id, set())
        # Guard against locking the server out: don't remove the last admin unless a super-admin exists.
        if admins == {user.id} and not self.bot.config.super_admin_ids:
            await interaction.response.send_message(
                "That's the last bot admin and there are no super-admins — add another admin first "
                "so the server doesn't get locked out.",
                ephemeral=True,
            )
            return
        await self.bot.remove_guild_admin(interaction.guild_id, user.id)
        await interaction.response.send_message(
            f"Removed {user.mention} as a bot admin for this server.", ephemeral=True
        )

    @ap.command(name="admins", description="List this server's bot admins.")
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

    @ap.command(name="grant", description="Grant a role permission to use /ap here (admins only).")
    @app_commands.describe(role="Role whose members may use /ap commands in this server")
    async def grant(self, interaction: discord.Interaction, role: discord.Role) -> None:
        if not await self._require_guild_admin(interaction):
            return
        await self.bot.add_privileged_role(role.guild.id, role.id)
        await interaction.response.send_message(
            f"Granted `/ap` access to {role.mention} in this server.", ephemeral=True
        )

    @ap.command(name="revoke", description="Revoke a role's /ap permission here (admins only).")
    @app_commands.describe(role="Role to remove from this server's privileged list")
    async def revoke(self, interaction: discord.Interaction, role: discord.Role) -> None:
        if not await self._require_guild_admin(interaction):
            return
        await self.bot.remove_privileged_role(role.guild.id, role.id)
        await interaction.response.send_message(
            f"Revoked `/ap` access from {role.mention} in this server.", ephemeral=True
        )

    @ap.command(name="roles", description="List roles allowed to use /ap in this server.")
    async def roles(self, interaction: discord.Interaction) -> None:
        if interaction.guild_id is None:
            await interaction.response.send_message("Run this in a server.", ephemeral=True)
            return
        ids = sorted(self.bot.privileged_role_ids.get(interaction.guild_id, set()))
        lines = [f"<@&{rid}>" for rid in ids] or ["(none — admins only)"]
        await interaction.response.send_message(
            "**Privileged roles (this server):**\n" + "\n".join(lines), ephemeral=True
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
        await interaction.response.defer(thinking=True)
        try:
            result = await self.bot.supervisor.run_admin(thread.id, command)
        except NotLiveError:
            await interaction.followup.send(
                "This room isn't connected yet. Check `/ap status`.", ephemeral=True
            )
            return
        except LobbyApiError as exc:
            await interaction.followup.send(f"Lobby API error: {exc}", ephemeral=True)
            return
        body = result.strip() or "(no output)"
        await interaction.followup.send(f"`{command}`\n```\n{body[:1800]}\n```")


async def setup(bot) -> None:
    await bot.add_cog(APCog(bot))
