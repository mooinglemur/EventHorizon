"""`/ap watch add` behaviour that isn't pure logic - notably the channel-allowlist mismatch warning.

The watcher opens threads wherever a rule points, independently of the `/ap` allowlist, so a rule
aimed outside a non-empty allowlist silently produces threads where every `/ap` command is refused.
The command warns at config time; these tests pin when it does and doesn't.
"""

from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from eventhorizon.cogs.ap import APCog
from eventhorizon.db import WatchRule

GUILD = 55
FORUM = 900


def _channel(channel_id=FORUM):
    channel = MagicMock(spec=discord.ForumChannel)
    channel.id = channel_id
    channel.mention = f"<#{channel_id}>"
    return channel


def _interaction():
    interaction = MagicMock()
    interaction.guild_id = GUILD
    interaction.user = MagicMock(id=1)
    interaction.response.send_message = AsyncMock()
    return interaction


@pytest.fixture
def cog():
    bot = MagicMock()
    bot.is_guild_admin.return_value = True
    bot.set_watch_rule = AsyncMock()
    bot.allowed_channel_ids = {}
    bot.announce_channels = {}
    bot.set_announce_channel = AsyncMock()
    # The real predicate, so the warning can't drift from the refusal it predicts.
    from eventhorizon.bot import EventHorizonBot

    bot.is_channel_allowed = lambda gid, cid: EventHorizonBot.is_channel_allowed(bot, gid, cid)
    return APCog(bot)


async def _add(cog, channel, hashtag="#mclabsync"):
    interaction = _interaction()
    await APCog.watch_add.callback(cog, interaction, hashtag, channel, None)
    return interaction.response.send_message.await_args.args[0]


async def test_warns_when_the_target_channel_is_outside_the_allowlist(cog):
    cog.bot.allowed_channel_ids = {GUILD: {123}}  # some other channel
    reply = await _add(cog, _channel())
    assert "isn't enabled in <#900>" in reply
    assert "/ap access channel_add" in reply
    # The rule is still created - this is a warning, not a refusal.
    cog.bot.set_watch_rule.assert_awaited_once()


async def test_no_warning_when_the_allowlist_is_empty(cog):
    # Empty allowlist means /ap works in any thread, so there is no mismatch to report.
    reply = await _add(cog, _channel())
    assert "⚠️" not in reply


async def test_no_warning_when_the_target_channel_is_allowed(cog):
    cog.bot.allowed_channel_ids = {GUILD: {FORUM, 123}}
    reply = await _add(cog, _channel())
    assert "⚠️" not in reply


async def test_the_rule_records_the_normalized_hashtag_and_channel(cog):
    await _add(cog, _channel(), hashtag="#MCLabSync")
    guild_id, rule = cog.bot.set_watch_rule.await_args.args
    assert guild_id == GUILD
    assert rule == WatchRule(hashtag="mclabsync", channel_id=FORUM, ping_role_id=None)


async def test_a_non_admin_cannot_add_a_rule(cog):
    cog.bot.is_guild_admin.return_value = False
    interaction = _interaction()
    await APCog.watch_add.callback(cog, interaction, "#tag", _channel(), None)
    cog.bot.set_watch_rule.assert_not_awaited()


# -- the mismatch surfaced elsewhere -----------------------------------


def _rules(*pairs):
    return {tag: WatchRule(hashtag=tag, channel_id=cid) for tag, cid in pairs}


async def _list(cog):
    interaction = _interaction()
    await APCog.watch_list.callback(cog, interaction)
    return interaction.response.send_message.await_args.args[0]


async def test_watch_list_marks_stranded_rules(cog):
    cog.bot.watch_rules = {GUILD: _rules(("sync", FORUM), ("async", 123))}
    cog.bot.allowed_channel_ids = {GUILD: {123}}
    cog.bot.date_prefix_off_guilds = set()
    reply = await _list(cog)
    assert "`#sync` -> <#900> ⚠️" in reply    # outside the allowlist
    assert "`#async` -> <#123>\n" in reply    # allowed, unmarked
    assert "⚠️ = threads open in a channel where `/ap` is refused" in reply


async def test_watch_list_has_no_marker_when_everything_is_reachable(cog):
    cog.bot.watch_rules = {GUILD: _rules(("sync", FORUM))}
    cog.bot.allowed_channel_ids = {}  # unrestricted
    cog.bot.date_prefix_off_guilds = set()
    assert "⚠️" not in await _list(cog)


async def _remove_channel(cog, channel):
    interaction = _interaction()
    await APCog.channel_remove.callback(cog, interaction, channel)
    return interaction.response.send_message.await_args.args[0]


async def test_removing_a_channel_warns_about_the_rules_it_strands(cog):
    cog.bot.watch_rules = {GUILD: _rules(("sync", FORUM))}
    cog.bot.allowed_channel_ids = {GUILD: {FORUM, 123}}

    async def remove(guild_id, channel_id):
        cog.bot.allowed_channel_ids[guild_id].discard(channel_id)

    cog.bot.remove_allowed_channel = AsyncMock(side_effect=remove)
    reply = await _remove_channel(cog, _channel())
    assert "now open threads where `/ap` is refused" in reply
    assert "`#sync` -> <#900>" in reply


async def test_removing_the_last_channel_strands_nothing(cog):
    # Emptying the allowlist restores "any thread", so every rule is reachable again.
    cog.bot.watch_rules = {GUILD: _rules(("sync", FORUM))}
    cog.bot.allowed_channel_ids = {GUILD: {FORUM}}

    async def remove(guild_id, channel_id):
        cog.bot.allowed_channel_ids[guild_id].discard(channel_id)

    cog.bot.remove_allowed_channel = AsyncMock(side_effect=remove)
    reply = await _remove_channel(cog, _channel())
    assert "works in **any** thread again" in reply
    assert "⚠️" not in reply


# -- announcement channel ----------------------------------------------


async def _announce(cog, channel):
    interaction = _interaction()
    await APCog.watch_announce.callback(cog, interaction, channel)
    return interaction.response.send_message.await_args.args[0]


async def test_setting_an_announcement_channel(cog):
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 777
    channel.mention = "<#777>"
    reply = await _announce(cog, channel)
    cog.bot.set_announce_channel.assert_awaited_once_with(GUILD, 777)
    assert "instead of in the thread" in reply


async def test_clearing_the_announcement_channel(cog):
    reply = await _announce(cog, None)
    cog.bot.set_announce_channel.assert_awaited_once_with(GUILD, None)
    assert "in their own thread" in reply


async def test_watch_list_shows_the_announcement_channel(cog):
    cog.bot.watch_rules = {GUILD: _rules(("sync", FORUM))}
    cog.bot.date_prefix_off_guilds = set()
    cog.bot.announce_channels = {GUILD: 777}
    assert "Announcement channel: <#777>" in await _list(cog)


async def test_watch_list_says_when_pings_stay_in_thread(cog):
    cog.bot.watch_rules = {GUILD: _rules(("sync", FORUM))}
    cog.bot.date_prefix_off_guilds = set()
    assert "pinged in the thread" in await _list(cog)
