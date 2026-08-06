"""`/ap connect` - the one command anyone in the thread may run, plus what triggers a reconnect.

The bot never reconnects on its own after a drop, so a room stays dormant until something asks.
These pin *who* may ask and *what else* asks on their behalf.
"""

from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from eventhorizon.cogs.ap import APCog, APGroup
from eventhorizon.db import Binding, Source

GUILD = 55
THREAD = 1234


def _thread():
    thread = MagicMock(spec=discord.Thread)
    thread.id = THREAD
    thread.parent_id = 900
    return thread


def _interaction(privileged=True):
    interaction = MagicMock()
    interaction.guild_id = GUILD
    interaction.user = MagicMock(id=7, name="someone")
    interaction.channel = _thread()
    interaction.channel_id = THREAD
    interaction.response.send_message = AsyncMock()
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()
    interaction.client.is_privileged.return_value = privileged
    interaction.client.is_channel_allowed.return_value = True
    return interaction


@pytest.fixture
def cog():
    bot = MagicMock()
    bot.is_channel_allowed.return_value = True
    bot.store.get = AsyncMock(return_value=Binding(
        thread_id=THREAD, guild_id=GUILD, source=Source.MANUAL, slot_name="Bot",
    ))
    bot.supervisor.is_live.return_value = False
    bot.supervisor.connect_now = AsyncMock(return_value=True)
    return APCog(bot)


async def _connect(cog, interaction=None):
    interaction = interaction or _interaction()
    await APCog.connect.callback(cog, interaction)
    return interaction


# -- who may run it ----------------------------------------------------


async def test_anyone_in_the_thread_may_run_connect():
    # The gate that refuses every other /ap command must let this one through.
    interaction = _interaction(privileged=False)
    interaction.command = MagicMock(qualified_name="ap connect")
    assert await APGroup.interaction_check(APGroup(name="ap", description="x"), interaction) is True
    interaction.response.send_message.assert_not_awaited()  # not refused


async def test_every_other_command_is_still_gated():
    interaction = _interaction(privileged=False)
    interaction.command = MagicMock(qualified_name="ap release")
    assert await APGroup.interaction_check(APGroup(name="ap", description="x"), interaction) is False
    assert "permission" in interaction.response.send_message.await_args.args[0]


async def test_a_nested_command_cannot_inherit_the_exemption():
    # Matched on the qualified name, so a subgroup's own `connect` would not be open.
    interaction = _interaction(privileged=False)
    interaction.command = MagicMock(qualified_name="ap watch connect")
    assert await APGroup.interaction_check(APGroup(name="ap", description="x"), interaction) is False


async def test_a_privileged_user_still_passes_when_no_command_is_resolved():
    interaction = _interaction(privileged=True)
    interaction.command = None
    assert await APGroup.interaction_check(APGroup(name="ap", description="x"), interaction) is True


# -- what it does ------------------------------------------------------


async def test_connect_asks_the_supervisor_and_reports_success(cog):
    interaction = await _connect(cog)
    cog.bot.supervisor.connect_now.assert_awaited_once_with(THREAD)
    assert "Connected" in interaction.followup.send.await_args.args[0]


async def test_connect_reports_a_failure_without_pretending(cog):
    cog.bot.supervisor.connect_now = AsyncMock(return_value=False)
    interaction = await _connect(cog)
    assert "Couldn't reach the room" in interaction.followup.send.await_args.args[0]


async def test_connect_points_at_the_missing_slot(cog):
    cog.bot.supervisor.connect_now = AsyncMock(return_value=False)
    cog.bot.store.get = AsyncMock(return_value=Binding(
        thread_id=THREAD, guild_id=GUILD, source=Source.MANUAL,  # no slot_name
    ))
    interaction = await _connect(cog)
    assert "/ap slot" in interaction.followup.send.await_args.args[0]


async def test_connect_on_an_unbound_thread_says_so(cog):
    cog.bot.store.get = AsyncMock(return_value=None)
    interaction = await _connect(cog)
    assert "isn't bound" in interaction.response.send_message.await_args.args[0]
    cog.bot.supervisor.connect_now.assert_not_awaited()


async def test_connect_refuses_a_closed_room(cog):
    # /ap close means "stop connecting"; an open retry signal must not override that.
    cog.bot.store.get = AsyncMock(return_value=Binding(
        thread_id=THREAD, guild_id=GUILD, source=Source.MANUAL, closed=True,
    ))
    interaction = await _connect(cog)
    assert "closed" in interaction.response.send_message.await_args.args[0]
    cog.bot.supervisor.connect_now.assert_not_awaited()


async def test_connect_is_a_no_op_when_already_live(cog):
    cog.bot.supervisor.is_live.return_value = True
    interaction = await _connect(cog)
    assert "Already connected" in interaction.response.send_message.await_args.args[0]
    cog.bot.supervisor.connect_now.assert_not_awaited()


async def test_connect_is_refused_where_ap_is_switched_off(cog):
    cog.bot.is_channel_allowed.return_value = False
    interaction = _interaction()
    interaction.client.is_channel_allowed.return_value = False
    await APCog.connect.callback(cog, interaction)
    cog.bot.supervisor.connect_now.assert_not_awaited()


# -- a rebind reconnects -----------------------------------------------


async def test_rebinding_restarts_rather_than_starting(cog):
    """`start()` no-ops while live, which would leave the thread on the room it was bound to."""
    cog.bot.store.get = AsyncMock(return_value=None)
    cog.bot.store.get_by_lobby_room = AsyncMock(return_value=None)
    cog.bot.store.upsert = AsyncMock()
    cog.bot.supervisor.restart = AsyncMock()
    interaction = _interaction()
    binding = Binding(thread_id=THREAD, guild_id=GUILD, source=Source.MANUAL, host="h", port=1)
    await cog._save_and_start(interaction, binding, note="Bound.")
    cog.bot.supervisor.restart.assert_awaited_once_with(THREAD)
    cog.bot.supervisor.start.assert_not_called()


# -- admin auth is optional, and said so ------------------------------


async def test_connect_reports_a_room_it_joined_but_cannot_administer(cog):
    cog.bot.supervisor.admin_error.return_value = "no admin password is set for this room"
    interaction = await _connect(cog)
    reply = interaction.followup.send.await_args.args[0]
    assert "Connected" in reply and "no admin password" in reply


async def test_connect_says_nothing_extra_when_admin_works(cog):
    cog.bot.supervisor.admin_error.return_value = None
    interaction = await _connect(cog)
    assert interaction.followup.send.await_args.args[0] == "Connected."


# -- a password set after we joined -----------------------------------


@pytest.fixture
def pw_cog(cog):
    cog.bot.secrets.encrypt = MagicMock(return_value="enc")
    cog.bot.store.set_admin_password = AsyncMock()
    cog.bot.store.set_connect_password = AsyncMock()
    cog.bot.supervisor.authenticate = AsyncMock(return_value=True)
    return cog


async def _set_passwords(cog, admin="adminpw", connect=""):
    interaction = _interaction()
    await cog._store_passwords(interaction, THREAD, admin=admin, connect=connect)
    return interaction.response.send_message.await_args.args[0]


async def test_a_late_admin_password_authenticates_in_place(pw_cog):
    pw_cog.bot.supervisor.admin_error.return_value = "no admin password is set for this room"
    reply = await _set_passwords(pw_cog)
    pw_cog.bot.supervisor.authenticate.assert_awaited_once_with(THREAD, "adminpw")
    pw_cog.bot.supervisor.start.assert_not_called()   # no reconnect
    assert "no reconnect needed" in reply


async def test_a_late_password_the_room_rejects_says_so(pw_cog):
    pw_cog.bot.supervisor.admin_error.return_value = "no admin password is set for this room"
    pw_cog.bot.supervisor.authenticate = AsyncMock(return_value=False)
    assert "still refuses" in await _set_passwords(pw_cog)


async def test_a_password_set_while_disconnected_just_starts(pw_cog):
    pw_cog.bot.supervisor.admin_error.return_value = None    # nothing connected
    await _set_passwords(pw_cog)
    pw_cog.bot.supervisor.authenticate.assert_not_awaited()
    pw_cog.bot.supervisor.start.assert_called_once_with(THREAD)


async def test_a_connect_password_alone_does_not_try_to_authenticate(pw_cog):
    # The connect password is used when joining; it can't be applied to an open session.
    pw_cog.bot.supervisor.admin_error.return_value = "no admin password is set for this room"
    await _set_passwords(pw_cog, admin="", connect="joinpw")
    pw_cog.bot.supervisor.authenticate.assert_not_awaited()
    pw_cog.bot.supervisor.start.assert_called_once_with(THREAD)


# -- a slot change rejoins --------------------------------------------


async def _set_slot(cog, slot="Zelda"):
    interaction = _interaction()
    await cog._store_slot_name(interaction, THREAD, slot)
    return interaction.response.send_message.await_args.args[0]


async def test_a_slot_change_rejoins_the_room(cog):
    """The slot rides in the Connect handshake, so it can only change by rejoining."""
    cog.bot.store.set_slot_name = AsyncMock()
    cog.bot.supervisor.restart = AsyncMock()
    cog.bot.supervisor.is_live.return_value = True
    reply = await _set_slot(cog)
    cog.bot.supervisor.restart.assert_awaited_once_with(THREAD)
    cog.bot.supervisor.start.assert_not_called()   # would no-op while live
    assert "Rejoining" in reply


async def test_setting_the_first_slot_still_brings_a_dormant_thread_up(cog):
    cog.bot.store.set_slot_name = AsyncMock()
    cog.bot.supervisor.restart = AsyncMock()
    cog.bot.supervisor.is_live.return_value = False
    reply = await _set_slot(cog)
    cog.bot.supervisor.restart.assert_awaited_once_with(THREAD)
    assert "Rejoining" not in reply   # nothing to rejoin; don't imply a disruption


async def test_an_empty_slot_changes_nothing(cog):
    cog.bot.store.set_slot_name = AsyncMock()
    cog.bot.supervisor.restart = AsyncMock()
    await _set_slot(cog, slot="")
    cog.bot.store.set_slot_name.assert_not_awaited()
    cog.bot.supervisor.restart.assert_not_awaited()
