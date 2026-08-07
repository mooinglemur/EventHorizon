"""The watcher -> Discord thread path in bot.py, with a faked-out Discord channel and store.

Covers the wiring the pure helpers can't: which channel a room's thread lands in, the ping, the
forum tags applied at creation, and the binding written afterwards.
"""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from cryptography.fernet import Fernet

from eventhorizon.bot import EventHorizonBot
from eventhorizon.config import Config
from eventhorizon.db import Binding, Source, Status, WatchRule
from eventhorizon.lobby_api import LobbyOpenRoom
from eventhorizon.lobby_post import render_lobby_post
from eventhorizon.lobby_watcher import WatchEvent

GUILD = 55
FORUM = 900
ROOM = "uuid-a"


def _config(**kw):
    base = {
        "discord_token": "x",
        "super_admin_ids": frozenset(),
        "forum_channel_ids": frozenset(),
        "lobby_api_base": "https://ap-lobby.example",
        "lobby_api_key": None,
        "lobby_poll_seconds": 0,
        "fernet_key": Fernet.generate_key().decode(),
        "data_dir": ".",
        "database_url": "postgresql://u:p@localhost/db",
        "bot_slot_name": "EventHorizon",
        "log_level": "INFO",
    }
    base.update(kw)
    return Config(**base)


def _room(**kw):
    kw.setdefault("id", ROOM)
    kw.setdefault("name", "Big Sync")
    kw.setdefault("description", "a #mclabsync room")
    kw.setdefault("close_date", 1783832340)  # 2026-07-12 UTC
    kw.setdefault("locked", False)
    kw.setdefault("author_id", 42)
    kw.setdefault("hashtags", frozenset({"mclabsync"}))
    return LobbyOpenRoom(**kw)


def _event(room, *, kind="entered", matched=("mclabsync",)):
    return WatchEvent(
        guild_id=GUILD, kind=kind, room_id=room.id, room=room,
        matched=frozenset(matched), reason="new open room",
    )


ORGANIZER = 42


def _member(user_id=ORGANIZER):
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.mention = f"<@{user_id}>"
    return member


def _message(message_id=5678, thread=None):
    message = MagicMock(spec=discord.Message)
    message.id = message_id
    message.channel = thread or MagicMock()
    return message


def _thread(thread_id=1234, parent=None, applied=()):
    thread = MagicMock(spec=discord.Thread)
    thread.id = thread_id
    thread.parent = parent
    thread.applied_tags = list(applied)
    return thread


def _forum_channel(tags=(), member=None):
    """A stand-in that still satisfies ``isinstance(channel, discord.ForumChannel)``."""
    channel = MagicMock(spec=discord.ForumChannel)
    channel.id = FORUM
    channel.available_tags = list(tags)
    channel.guild = MagicMock()
    channel.guild.id = GUILD
    channel.guild.get_role.return_value = None
    # The room creator is in the guild unless a test says otherwise.
    channel.guild.get_member.return_value = _member() if member is None else member
    created = MagicMock()
    created.thread = _thread(parent=channel)
    created.message = _message(thread=created.thread)
    channel.create_thread = AsyncMock(return_value=created)
    return channel


def _forum_tag(tag_id, name):
    tag = MagicMock(spec=discord.ForumTag)
    tag.id = tag_id
    tag.name = name
    return tag


@pytest.fixture
async def bot():
    bot = EventHorizonBot(_config())
    bot.store = MagicMock()
    bot.store.get_by_lobby_room = AsyncMock(return_value=None)
    bot.store.upsert = AsyncMock()
    bot.store.set_managed_post = AsyncMock()
    bot.store.set_applied_tag_ids = AsyncMock()
    bot.store.set_room_up_post = AsyncMock()
    bot.store.set_announcement_message = AsyncMock()
    bot.store.set_managed_title = AsyncMock()
    # The real Supervisor is kept (its wiring is under test); only the connecting is stubbed.
    bot.supervisor.restart = AsyncMock()
    yield bot
    await bot.lobby.close()
    await bot.resolver.close()


ANNOUNCE = 777


def _text_channel(channel_id=ANNOUNCE):
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.mention = f"<#{channel_id}>"
    channel.send = AsyncMock(return_value=_message(4242))
    return channel


def _role(role_id=77):
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    role.mention = f"<@&{role_id}>"
    return role


async def _run(bot, channel, room=None, announce=None, **rule_kw):
    room = room or _room()
    bot.watch_rules = {GUILD: {"mclabsync": WatchRule("mclabsync", FORUM, **rule_kw)}}
    extra = {announce.id: announce} if announce is not None else {}
    if announce is not None:
        bot.announce_channels = {GUILD: announce.id}
    bot.get_channel = MagicMock(
        side_effect=lambda cid: extra.get(cid) or (
            channel if cid == channel.id else channel.create_thread.return_value.thread
        )
    )
    return await bot._open_or_adopt_lobby_thread(_event(room), room)


async def test_thread_opens_in_the_hashtags_channel(bot):
    channel = _forum_channel()
    await _run(bot, channel)

    channel.create_thread.assert_awaited_once()
    kwargs = channel.create_thread.await_args.kwargs
    assert kwargs["name"] == "[2026-07-12] Big Sync"
    assert "https://ap-lobby.example/room/uuid-a" in kwargs["content"]

    binding = bot.store.upsert.await_args.args[0]
    assert binding.thread_id == 1234 and binding.guild_id == GUILD
    assert binding.source is Source.LOBBY and binding.lobby_room_id == ROOM
    assert binding.auto_created and binding.managed_message_id == 5678
    assert binding.status is Status.PENDING and binding.close_at == 1783832340


async def test_a_room_with_no_matching_rule_opens_nothing(bot):
    channel = _forum_channel()
    bot.watch_rules = {GUILD: {"other": WatchRule("other", FORUM)}}
    bot.get_channel = MagicMock(return_value=channel)
    room = _room()
    await bot._open_or_adopt_lobby_thread(_event(room), room)
    channel.create_thread.assert_not_awaited()
    bot.store.upsert.assert_not_awaited()


async def test_overlapping_hashtags_use_the_alphabetically_first_channel(bot):
    first, second = _forum_channel(), _forum_channel()
    second.id = FORUM + 1
    bot.watch_rules = {GUILD: {
        "zulu": WatchRule("zulu", second.id),
        "alpha": WatchRule("alpha", FORUM),
    }}
    bot.get_channel = MagicMock(side_effect=lambda cid: first if cid == FORUM else second)
    room = _room(hashtags=frozenset({"zulu", "alpha"}))
    await bot._open_or_adopt_lobby_thread(_event(room, matched=("zulu", "alpha")), room)
    first.create_thread.assert_awaited_once()
    second.create_thread.assert_not_awaited()


async def test_existing_thread_is_refreshed_not_duplicated(bot):
    channel = _forum_channel()
    bot.store.get_by_lobby_room = AsyncMock(return_value=MagicMock(auto_created=False))
    await _run(bot, channel)
    channel.create_thread.assert_not_awaited()
    bot.store.upsert.assert_not_awaited()


async def test_ping_role_is_mentioned_and_allowed(bot):
    channel = _forum_channel()
    role = MagicMock(spec=discord.Role)
    role.id = 77
    role.mention = "<@&77>"
    channel.guild.get_role.return_value = role
    await _run(bot, channel, ping_role_id=77)

    kwargs = channel.create_thread.await_args.kwargs
    assert kwargs["content"].startswith("<@&77>\n")
    assert kwargs["allowed_mentions"].roles == [role]


async def test_forum_tags_are_applied_from_keywords(bot):
    sync, async_ = _forum_tag(10, "⌚ Sync"), _forum_tag(20, "📅 Async")
    channel = _forum_channel([sync, async_])
    bot.forum_tag_keywords = {FORUM: {10: ("sync",), 20: ("async",)}}
    # "Big Sync" matches `sync`; nothing here is an "async" on a word boundary.
    await _run(bot, channel)
    assert channel.create_thread.await_args.kwargs["applied_tags"] == [sync]


async def test_forum_tags_match_the_description_too(bot):
    race = _forum_tag(30, "🏁 Race")
    channel = _forum_channel([race])
    bot.forum_tag_keywords = {FORUM: {30: ("race",)}}
    await _run(bot, channel, room=_room(name="Big Sync", description="a #race night"))
    assert channel.create_thread.await_args.kwargs["applied_tags"] == [race]


async def test_tags_mapped_but_since_deleted_are_skipped(bot):
    channel = _forum_channel([])  # the mapped tag no longer exists on the channel
    bot.forum_tag_keywords = {FORUM: {10: ("sync",)}}
    await _run(bot, channel)
    assert channel.create_thread.await_args.kwargs["applied_tags"] == []


async def test_date_prefix_applies_to_the_thread_name_by_default(bot):
    # No guild config at all: the prefix is on, so the close date leads the thread name.
    channel = _forum_channel()
    await _run(bot, channel)
    assert channel.create_thread.await_args.kwargs["name"] == "[2026-07-12] Big Sync"


async def test_date_prefix_can_be_switched_off_per_guild(bot):
    channel = _forum_channel()
    bot.date_prefix_off_guilds = {GUILD}
    await _run(bot, channel)
    assert channel.create_thread.await_args.kwargs["name"] == "Big Sync"


async def test_another_guilds_opt_out_does_not_apply(bot):
    channel = _forum_channel()
    bot.date_prefix_off_guilds = {GUILD + 1}
    await _run(bot, channel)
    assert channel.create_thread.await_args.kwargs["name"] == "[2026-07-12] Big Sync"


async def test_missing_channel_opens_nothing(bot):
    bot.watch_rules = {GUILD: {"mclabsync": WatchRule("mclabsync", FORUM)}}
    bot.get_channel = MagicMock(return_value=None)
    bot._safe_fetch_channel = AsyncMock(return_value=None)
    room = _room()
    await bot._open_or_adopt_lobby_thread(_event(room), room)
    bot.store.upsert.assert_not_awaited()


async def test_organizer_is_mentioned_pinged_and_added(bot):
    channel = _forum_channel()
    member = channel.guild.get_member.return_value
    assert await _run(bot, channel) is True

    kwargs = channel.create_thread.await_args.kwargs
    assert f"<@{ORGANIZER}>" in kwargs["content"]
    assert kwargs["allowed_mentions"].users == [member]
    created = channel.create_thread.return_value
    created.thread.add_user.assert_awaited_once_with(member)
    assert bot.store.upsert.await_args.args[0].organizer_id == ORGANIZER


async def test_the_maintained_post_is_pinned(bot):
    channel = _forum_channel()
    await _run(bot, channel)
    channel.create_thread.return_value.message.pin.assert_awaited_once()


async def test_a_refused_pin_does_not_abort_the_thread(bot):
    channel = _forum_channel()
    created = channel.create_thread.return_value
    created.message.pin = AsyncMock(side_effect=discord.Forbidden(MagicMock(), "no pin"))
    assert await _run(bot, channel) is True
    bot.store.upsert.assert_awaited_once()


async def test_room_whose_creator_is_not_a_member_is_skipped_and_deferred(bot):
    channel = _forum_channel(member=False)
    channel.guild.get_member.return_value = None
    channel.guild.fetch_member = AsyncMock(side_effect=discord.NotFound(MagicMock(), "nope"))

    # Deferred (False), so the watcher offers the room again on the next poll.
    assert await _run(bot, channel) is False
    channel.create_thread.assert_not_awaited()
    bot.store.upsert.assert_not_awaited()


async def test_room_with_no_creator_recorded_is_skipped(bot):
    channel = _forum_channel()
    assert await _run(bot, channel, room=_room(author_id=None)) is False
    channel.create_thread.assert_not_awaited()


async def test_creator_missing_from_cache_is_fetched(bot):
    channel = _forum_channel()
    member = _member()
    channel.guild.get_member.return_value = None  # members intent off -> cache miss
    channel.guild.fetch_member = AsyncMock(return_value=member)
    assert await _run(bot, channel) is True
    channel.guild.fetch_member.assert_awaited_once_with(ORGANIZER)
    channel.create_thread.assert_awaited_once()


# -- archipelago.gg room announcement ----------------------------------


def _bound(**kw):
    kw.setdefault("thread_id", 1234)
    kw.setdefault("guild_id", GUILD)
    kw.setdefault("source", Source.LOBBY)
    kw.setdefault("lobby_room_id", ROOM)
    kw.setdefault("auto_created", True)
    kw.setdefault("managed_message_id", 5678)
    kw.setdefault("organizer_id", ORGANIZER)
    # Matches what _room() renders (date prefix on by default), so title upkeep is a no-op
    # unless a test says otherwise.
    kw.setdefault("managed_title", "[2026-07-12] Big Sync")
    return Binding(**kw)


async def _refresh(bot, binding, room, thread):
    bot.get_channel = MagicMock(return_value=thread)
    thread.fetch_message = AsyncMock(return_value=_message())
    await bot._refresh_lobby_thread(_event(room, kind="updated"), room, closed=False,
                                    binding=binding)


async def test_room_url_is_announced_and_folded_into_the_post(bot):
    thread = _thread()
    thread.send = AsyncMock(return_value=_message(999))
    url = "https://archipelago.gg/room/abc123"
    binding = _bound()
    await _refresh(bot, binding, _room(room_url=url), thread)

    thread.send.assert_awaited_once()
    assert url in thread.send.await_args.args[0]
    # The post carries it too - no second pinned message.
    edited = thread.fetch_message.return_value.edit.await_args.kwargs["content"]
    assert f"<{url}>" in edited
    bot.store.set_room_up_post.assert_awaited_once_with(1234, url, 999)


async def test_unchanged_room_url_is_not_re_announced(bot):
    thread = _thread()
    thread.send = AsyncMock(return_value=_message(999))
    url = "https://archipelago.gg/room/abc123"
    await _refresh(bot, _bound(room_url=url), _room(room_url=url), thread)
    thread.send.assert_not_awaited()


async def test_a_regenerated_room_replaces_the_old_announcement(bot):
    thread = _thread()
    old = _message(999)
    thread.fetch_message = AsyncMock(return_value=old)
    thread.send = AsyncMock(return_value=_message(1001))
    binding = _bound(room_url="https://archipelago.gg/room/old1", room_up_message_id=999)
    new_url = "https://archipelago.gg/room/new2"

    bot.get_channel = MagicMock(return_value=thread)
    await bot._refresh_lobby_thread(
        _event(_room(room_url=new_url), kind="updated"), _room(room_url=new_url),
        closed=False, binding=binding,
    )
    old.delete.assert_awaited_once()          # exactly one announcement survives
    assert new_url in thread.send.await_args.args[0]
    bot.store.set_room_up_post.assert_awaited_once_with(1234, new_url, 1001)
    # A new URL is where the host and port come from, so it is a changed binding: reconnect.
    bot.supervisor.restart.assert_awaited_once_with(1234)


async def test_an_unchanged_room_url_does_not_reconnect(bot):
    # Upkeep runs every poll for a day; only an actual change is a reason to touch the connection.
    url = "https://archipelago.gg/room/same"
    thread = _thread()
    thread.send = AsyncMock()
    thread.fetch_message = AsyncMock(return_value=_message())
    bot.get_channel = MagicMock(return_value=thread)
    await bot._refresh_lobby_thread(
        _event(_room(room_url=url), kind="updated"), _room(room_url=url),
        closed=False, binding=_bound(room_url=url, room_up_message_id=999),
    )
    bot.supervisor.restart.assert_not_awaited()


async def test_connection_state_messages_go_to_the_thread(bot):
    """The supervisor's status sink must be wired, or both edges are announced into the void."""
    assert bot.supervisor._status_sink is not None
    thread = _thread()
    thread.send = AsyncMock()
    bot.get_channel = MagicMock(return_value=thread)
    await bot.supervisor._status_sink(1234, "🔴 Disconnected from the room.")
    assert "Disconnected" in thread.send.await_args.args[0]


async def test_no_announcement_without_a_room_url(bot):
    thread = _thread()
    thread.send = AsyncMock()
    await _refresh(bot, _bound(), _room(), thread)
    thread.send.assert_not_awaited()


# -- thread title upkeep -----------------------------------------------


async def test_thread_is_renamed_when_the_room_name_changes(bot):
    thread = _thread()
    thread.name = "[2026-07-12] Big Sync"
    thread.send = AsyncMock()
    await _refresh(bot, _bound(), _room(name="Bigger Sync"), thread)
    thread.edit.assert_awaited_once_with(name="[2026-07-12] Bigger Sync")
    bot.store.set_managed_title.assert_awaited_once_with(1234, "[2026-07-12] Bigger Sync")


async def test_date_prefix_is_refreshed_when_the_close_date_moves(bot):
    """The prefix states the close date - if the room is extended it must not keep lying."""
    thread = _thread()
    thread.name = "[2026-07-12] Big Sync"
    thread.send = AsyncMock()
    binding = _bound(managed_title="[2026-07-12] Big Sync")
    await _refresh(bot, binding, _room(close_date=1784000000), thread)  # 2026-07-14
    thread.edit.assert_awaited_once_with(name="[2026-07-14] Big Sync")


async def test_an_unchanged_title_is_not_rewritten(bot):
    thread = _thread()
    thread.name = "[2026-07-12] Big Sync"
    thread.send = AsyncMock()
    await _refresh(bot, _bound(), _room(), thread)
    thread.edit.assert_not_awaited()


async def test_a_hand_renamed_thread_is_left_alone(bot):
    thread = _thread()
    thread.name = "🔥 our big sync 🔥"  # someone renamed it
    thread.send = AsyncMock()
    binding = _bound()
    await _refresh(bot, binding, _room(name="Bigger Sync"), thread)
    thread.edit.assert_not_awaited()
    # managed_title keeps the bot's own last title, not theirs - see below for why.
    bot.store.set_managed_title.assert_not_awaited()
    assert binding.managed_title == "[2026-07-12] Big Sync"


async def test_a_hand_rename_survives_a_second_room_change(bot):
    """Regression: adopting the human's name made it equal to managed_title again, so the very
    next rename sailed past the guard and overwrote them. Their rename must be permanent."""
    thread = _thread()
    thread.name = "🔥 our big sync 🔥"
    thread.send = AsyncMock()
    binding = _bound()
    await _refresh(bot, binding, _room(name="Bigger Sync"), thread)
    await _refresh(bot, binding, _room(name="Biggest Sync"), thread)
    thread.edit.assert_not_awaited()


async def test_date_prefix_upkeep_is_per_guild(bot):
    thread = _thread()
    thread.name = "Big Sync"
    thread.send = AsyncMock()
    bot.date_prefix_off_guilds = {GUILD}  # this guild opted out; the rename carries no date
    await _refresh(bot, _bound(managed_title="Big Sync"), _room(name="Bigger Sync"), thread)
    thread.edit.assert_awaited_once_with(name="Bigger Sync")


# -- forum tag upkeep --------------------------------------------------


async def test_newly_earned_tag_is_added_on_update(bot):
    sync, race = _forum_tag(10, "Sync"), _forum_tag(30, "Race")
    parent = _forum_channel([sync, race])
    thread = _thread(parent=parent, applied=[sync])
    thread.send = AsyncMock()
    bot.forum_tag_keywords = {FORUM: {10: ("sync",), 30: ("race",)}}
    binding = _bound(applied_tag_ids=(10,))

    await _refresh(bot, binding, _room(name="Big Sync", description="now a #race too"), thread)
    assert thread.edit.await_args.kwargs["applied_tags"] == [sync, race]
    bot.store.set_applied_tag_ids.assert_awaited_once_with(1234, (10, 30))


async def test_tag_the_bot_added_is_removed_when_no_longer_earned(bot):
    race = _forum_tag(30, "Race")
    parent = _forum_channel([race])
    thread = _thread(parent=parent, applied=[race])
    thread.send = AsyncMock()
    bot.forum_tag_keywords = {FORUM: {30: ("race",)}}

    await _refresh(bot, _bound(applied_tag_ids=(30,)), _room(description="no longer"), thread)
    assert thread.edit.await_args.kwargs["applied_tags"] == []


async def test_a_humans_tag_is_left_alone(bot):
    sync, hand = _forum_tag(10, "Sync"), _forum_tag(99, "Featured")
    parent = _forum_channel([sync, hand])
    thread = _thread(parent=parent, applied=[hand])  # human added Featured, removed nothing
    thread.send = AsyncMock()
    bot.forum_tag_keywords = {FORUM: {10: ("sync",)}}

    await _refresh(bot, _bound(applied_tag_ids=()), _room(name="Big Sync"), thread)
    assert thread.edit.await_args.kwargs["applied_tags"] == [sync, hand]


async def test_a_tag_a_human_removed_is_not_re_added(bot):
    sync = _forum_tag(10, "Sync")
    parent = _forum_channel([sync])
    thread = _thread(parent=parent, applied=[])  # human stripped the bot's tag
    thread.send = AsyncMock()
    bot.forum_tag_keywords = {FORUM: {10: ("sync",)}}

    # The room still earns it, but the bot already claimed it - so it stays off.
    await _refresh(bot, _bound(applied_tag_ids=(10,)), _room(name="Big Sync"), thread)
    thread.edit.assert_not_awaited()


async def test_watch_config_survives_a_restart(bot, store):
    """The commands write through to Postgres and a fresh process reloads the same config."""
    bot.store = store
    await bot.set_watch_rule(GUILD, WatchRule("sync", FORUM, 77))
    await bot.set_watch_rule(GUILD, WatchRule("async", FORUM))
    await bot.set_forum_tag_keywords(FORUM, 10, ("sync", "weekly sync"))
    await bot.set_date_prefix(GUILD, False)  # the opt-out is the part that has to persist

    fresh = EventHorizonBot(_config())
    fresh.store = store
    try:
        await fresh._load_permissions()
        assert fresh.watch_rules == {
            GUILD: {"sync": WatchRule("sync", FORUM, 77), "async": WatchRule("async", FORUM, None)}
        }
        assert fresh.forum_tag_keywords == {FORUM: {10: ("sync", "weekly sync")}}
        assert fresh.date_prefix_off_guilds == {GUILD}
        assert fresh.date_prefix_enabled(GUILD) is False
        assert fresh.date_prefix_enabled(GUILD + 1) is True  # never configured -> on
        # Both hashtags are polled for; each carries its own destination.
        assert fresh._active_watched_hashtags() == {GUILD: {"sync", "async"}}
    finally:
        await fresh.lobby.close()
        await fresh.resolver.close()


async def test_a_failed_thread_create_writes_no_binding(bot):
    channel = _forum_channel()
    channel.create_thread = AsyncMock(side_effect=discord.HTTPException(MagicMock(), "nope"))
    await _run(bot, channel)
    bot.store.upsert.assert_not_awaited()


# -- announcement channel + ping routing -------------------------------


async def test_ping_moves_to_the_announcement_channel(bot):
    channel, announce = _forum_channel(), _text_channel()
    role = _role()
    channel.guild.get_role.return_value = role
    assert await _run(bot, channel, announce=announce, ping_role_id=77) is True

    # The thread post carries no role mention - the ping happened in the announcement channel.
    content = channel.create_thread.await_args.kwargs["content"]
    assert "<@&77>" not in content
    announce.send.assert_awaited_once()
    body = announce.send.await_args.args[0]
    assert body == (
        "[2026-07-12] [Big Sync](<https://discord.com/channels/55/1234>) "
        "closes <t:1783832340:R> organized by <@42> - <@&77>"
    )
    # The role is notified; the organizer is rendered but not pinged - the thread post pings them.
    allowed = announce.send.await_args.kwargs["allowed_mentions"]
    assert allowed.roles == [role] and not allowed.users

    binding = bot.store.upsert.await_args.args[0]
    assert binding.ping_role_id is None          # nothing to re-render in the thread
    assert binding.announcement_message_id == 4242


async def test_without_an_announcement_channel_the_thread_keeps_the_ping(bot):
    channel = _forum_channel()
    channel.guild.get_role.return_value = _role()
    await _run(bot, channel, ping_role_id=77)
    assert "<@&77>" in channel.create_thread.await_args.kwargs["content"]
    binding = bot.store.upsert.await_args.args[0]
    assert binding.ping_role_id == 77            # persisted so edits can re-render it
    assert binding.announcement_message_id is None


async def test_an_unusable_announcement_channel_falls_back_to_the_thread(bot):
    channel = _forum_channel()
    channel.guild.get_role.return_value = _role()
    bot.announce_channels = {GUILD: 999}         # points at nothing resolvable
    await _run(bot, channel, ping_role_id=77)
    # The notification still goes out, in the thread, rather than being silently dropped.
    assert "<@&77>" in channel.create_thread.await_args.kwargs["content"]
    assert bot.store.upsert.await_args.args[0].ping_role_id == 77


async def test_the_thread_ping_survives_a_post_edit(bot):
    """Regression: the maintained post is re-rendered on every room change."""
    thread = _thread()
    thread.name = "Big Sync"
    thread.send = AsyncMock()
    binding = _bound(ping_role_id=77)
    await _refresh(bot, binding, _room(name="Bigger Sync"), thread)
    edited = thread.fetch_message.return_value.edit.await_args.kwargs["content"]
    assert edited.startswith("<@&77>\n")
    # ...but editing must never re-notify.
    assert thread.fetch_message.return_value.edit.await_args.kwargs["allowed_mentions"].roles is False


async def test_the_announcement_is_edited_when_the_room_changes(bot):
    announce = _text_channel()
    existing = _message(4242)
    existing.content = "stale"
    announce.fetch_message = AsyncMock(return_value=existing)
    bot.announce_channels = {GUILD: ANNOUNCE}
    bot.watch_rules = {GUILD: {"mclabsync": WatchRule("mclabsync", FORUM, 77)}}

    thread = _thread()
    thread.name = "Big Sync"
    thread.send = AsyncMock()
    bot.get_channel = MagicMock(side_effect=lambda cid: announce if cid == ANNOUNCE else thread)
    thread.fetch_message = AsyncMock(return_value=_message())
    binding = _bound(announcement_message_id=4242)
    await bot._refresh_lobby_thread(
        _event(_room(name="Bigger Sync"), kind="updated"), _room(name="Bigger Sync"),
        closed=False, binding=binding,
    )
    existing.edit.assert_awaited_once()
    body = existing.edit.await_args.kwargs["content"]
    # The entry follows the *thread title*, date prefix and all - the date outside the link.
    assert body.startswith("[2026-07-12] [Bigger Sync](<https://discord.com/channels/55/1234>)")
    assert "<@&77>" in body                       # the mention is kept on the edit
    announce.send.assert_not_awaited()            # edited in place, never re-posted


async def test_an_unchanged_announcement_is_not_edited(bot):
    announce = _text_channel()
    existing = _message(4242)
    existing.content = (
        "[2026-07-12] [Big Sync](<https://discord.com/channels/55/1234>) "
        "closes <t:1783832340:R> organized by <@42> - <@&77>"
    )
    announce.fetch_message = AsyncMock(return_value=existing)
    bot.announce_channels = {GUILD: ANNOUNCE}
    bot.watch_rules = {GUILD: {"mclabsync": WatchRule("mclabsync", FORUM, 77)}}

    thread = _thread()
    thread.name = "Big Sync"
    thread.send = AsyncMock()
    bot.get_channel = MagicMock(side_effect=lambda cid: announce if cid == ANNOUNCE else thread)
    thread.fetch_message = AsyncMock(return_value=_message())
    await bot._refresh_lobby_thread(
        _event(_room(), kind="updated"), _room(), closed=False,
        binding=_bound(announcement_message_id=4242),
    )
    existing.edit.assert_not_awaited()


async def _announcement_after_refresh(bot, *, closed, room=None, thread_name=None):
    """Refresh a room that has an announcement, and hand back what the entry was edited to."""
    announce = _text_channel()
    existing = _message(4242)
    existing.content = "stale"
    announce.fetch_message = AsyncMock(return_value=existing)
    bot.announce_channels = {GUILD: ANNOUNCE}
    bot.watch_rules = {GUILD: {"mclabsync": WatchRule("mclabsync", FORUM, 77)}}
    thread = _thread()
    thread.name = thread_name or "[2026-07-12] Big Sync"
    thread.send = AsyncMock()
    thread.fetch_message = AsyncMock(return_value=_message())
    bot.get_channel = MagicMock(side_effect=lambda cid: announce if cid == ANNOUNCE else thread)
    room = room or _room()
    await bot._refresh_lobby_thread(
        _event(room, kind="updated"), room, closed=closed,
        binding=_bound(announcement_message_id=4242),
    )
    return existing.edit.await_args.kwargs["content"]


async def test_a_closed_rooms_announcement_says_closed(bot):
    body = await _announcement_after_refresh(bot, closed=True)
    assert "closed <t:1783832340:R>" in body
    assert "closes" not in body


async def test_a_reopened_rooms_announcement_says_closes_again(bot):
    # Rooms come back: the lobby reopens one by pushing the close date out. The entry must follow
    # rather than stay stuck on "closed", exactly as the thread post does.
    reopened = _room(close_date=1784000000)
    body = await _announcement_after_refresh(bot, closed=False, room=reopened)
    assert "closes <t:1784000000:R>" in body
    assert "closed" not in body


async def test_the_announcement_credits_the_organizer(bot):
    body = await _announcement_after_refresh(bot, closed=False)
    # ...ahead of the role, which stays last so the ping reads as the trailing tag.
    assert body.endswith(f"organized by <@{ORGANIZER}> - <@&77>")


async def test_a_hand_renamed_thread_does_not_freeze_the_announcement(bot):
    # A hand-renamed thread is left alone and managed_title stops moving with it. The announcement
    # is the bot's own message, though, so it keeps stating the current room.
    body = await _announcement_after_refresh(
        bot, closed=False, room=_room(name="Bigger Sync"), thread_name="🔥 our big sync 🔥",
    )
    assert body.startswith("[2026-07-12] [Bigger Sync](<https://discord.com/channels/55/1234>)")


async def test_a_room_that_was_never_announced_is_not_chased(bot):
    announce = _text_channel()
    bot.announce_channels = {GUILD: ANNOUNCE}
    thread = _thread()
    thread.name = "Big Sync"
    thread.send = AsyncMock()
    bot.get_channel = MagicMock(side_effect=lambda cid: announce if cid == ANNOUNCE else thread)
    thread.fetch_message = AsyncMock(return_value=_message())
    await bot._refresh_lobby_thread(
        _event(_room(), kind="updated"), _room(), closed=False, binding=_bound(),
    )
    announce.fetch_message.assert_not_called()



async def test_the_client_never_pings_everyone_by_default(bot):
    """discord.py's per-message default is the unsafe one: an AllowedMentions built without
    `everyone=` leaves a *truthy* sentinel, so @everyone in untrusted text would notify."""
    assert bot.allowed_mentions.to_dict() == {"parse": []}
    # And the thread post's own opt-in doesn't reopen it.
    channel = _forum_channel()
    channel.guild.get_role.return_value = _role()
    await _run(bot, channel, ping_role_id=77)
    allowed = channel.create_thread.await_args.kwargs["allowed_mentions"]
    assert allowed.everyone is False
    assert "everyone" not in allowed.to_dict()["parse"]


async def test_a_hostile_room_name_reaches_discord_defused(bot):
    channel = _forum_channel()
    await _run(bot, channel, room=_room(name="@everyone free stuff"))
    content = channel.create_thread.await_args.kwargs["content"]
    assert "@everyone" not in content
    # The thread's *name* is plain text to Discord, so it is passed through unescaped.
    assert channel.create_thread.await_args.kwargs["name"] == "[2026-07-12] @everyone free stuff"


async def test_relayed_room_chat_cannot_ping(bot):
    thread = _thread()
    thread.send = AsyncMock()
    bot.get_channel = MagicMock(return_value=thread)
    await bot._relay_to_thread(1234, "player says @everyone hi")
    assert "@everyone" not in thread.send.await_args.args[0]


# -- a room that has closed keeps being maintained -----------------------
#
# Closed rooms stay in the listing for a day (?closed_within=), so they arrive as ordinary events
# with `closed=True` rather than through a separate polling path.


async def _closed_refresh(bot, binding, room, thread):
    bot.get_channel = MagicMock(return_value=thread)
    await bot._refresh_lobby_thread(
        _event(room, kind="updated"), room, closed=True, binding=binding
    )


async def test_no_new_thread_for_a_room_that_is_already_closed(bot):
    # Closed rooms are in the listing so existing threads keep being maintained - but opening a
    # fresh one would announce a room whose signups are already over.
    channel = _forum_channel()
    room = _room()
    bot.watch_rules = {GUILD: {"mclabsync": WatchRule("mclabsync", FORUM)}}
    bot.get_channel = MagicMock(return_value=channel)
    event = WatchEvent(
        guild_id=GUILD, kind="entered", room_id=room.id, room=room,
        matched=frozenset({"mclabsync"}), reason="new room", closed=True,
    )
    assert await bot._open_or_adopt_lobby_thread(event, room) is True
    channel.create_thread.assert_not_awaited()
    bot.store.upsert.assert_not_awaited()


async def test_an_existing_thread_is_still_maintained_once_closed(bot):
    # ...but one the bot already opened is adopted and refreshed, not skipped.
    channel = _forum_channel()
    thread = _thread()
    thread.name = "Big Sync"
    thread.send = AsyncMock()
    thread.fetch_message = AsyncMock(return_value=_message())
    bot.store.get_by_lobby_room = AsyncMock(return_value=_bound())
    bot.get_channel = MagicMock(return_value=thread)
    room = _room(room_url="https://archipelago.gg/room/abc")
    event = WatchEvent(
        guild_id=GUILD, kind="entered", room_id=room.id, room=room,
        matched=frozenset({"mclabsync"}), reason="restart reconcile", closed=True,
    )
    await bot._open_or_adopt_lobby_thread(event, room)
    channel.create_thread.assert_not_awaited()
    thread.send.assert_awaited_once()          # the room URL still gets announced


async def test_a_closed_rooms_url_is_announced_when_it_appears(bot):
    """The lobby closes a room before generation runs, so the URL arrives after close."""
    url = "https://archipelago.gg/room/abc"
    binding = _bound()
    thread = _thread()
    thread.name = "Big Sync"
    thread.send = AsyncMock(return_value=_message(999))
    thread.fetch_message = AsyncMock(return_value=_message())

    await _closed_refresh(bot, binding, _room(room_url=url), thread)

    assert url in thread.send.await_args.args[0]          # announced in the thread
    bot.store.set_room_up_post.assert_awaited_once_with(1234, url, 999)
    # ...and folded into the maintained post, which reads as closed.
    edited = thread.fetch_message.return_value.edit.await_args.kwargs["content"]
    assert f"<{url}>" in edited and "closed" in edited.lower()
    # Hashtags come from the listing, computed by the lobby - not re-derived here.
    assert "`#mclabsync`" in edited


async def test_a_closed_room_without_a_url_yet_is_left_alone(bot):
    binding = _bound()
    thread = _thread()
    thread.name = "Big Sync"
    thread.send = AsyncMock()
    thread.fetch_message = AsyncMock(return_value=_message())

    await _closed_refresh(bot, binding, _room(), thread)
    thread.send.assert_not_awaited()
    bot.store.set_room_up_post.assert_not_awaited()


async def test_closing_a_room_keeps_its_close_time(bot):
    """Regression: nulling close_at on close hid the room from the room-URL follow-up sweep,
    which by definition only ever looks at rooms that have already closed."""
    thread = _thread()
    thread.name = "Big Sync"
    thread.send = AsyncMock()
    thread.fetch_message = AsyncMock(return_value=_message())
    bot.get_channel = MagicMock(return_value=thread)
    room = _room()
    await bot._refresh_lobby_thread(
        _event(room, kind="left"), room, closed=True, binding=_bound(),
    )
    assert bot.store.set_managed_post.await_args.args[2] == 1783832340


async def test_a_regenerated_room_url_is_picked_up_after_close(bot):
    """A room can be regenerated after it closes, onto a new URL."""
    old_url = "https://archipelago.gg/room/old1"
    new_url = "https://archipelago.gg/room/new2"
    binding = _bound(room_url=old_url, room_up_message_id=999)

    thread = _thread()
    thread.name = "Big Sync"
    old_announcement = _message(999)
    thread.fetch_message = AsyncMock(return_value=old_announcement)
    thread.send = AsyncMock(return_value=_message(1001))

    await _closed_refresh(bot, binding, _room(room_url=new_url), thread)

    old_announcement.delete.assert_awaited_once()      # exactly one announcement survives
    assert new_url in thread.send.await_args.args[0]
    bot.store.set_room_up_post.assert_awaited_once_with(1234, new_url, 1001)


async def test_an_unchanged_closed_room_touches_nothing(bot):
    # Refreshed every poll for a day, so it must be silent when nothing has changed.
    url = "https://archipelago.gg/room/abc"
    room = _room(room_url=url)
    binding = _bound(room_url=url)
    thread = _thread()
    thread.name = "[2026-07-12] Big Sync"
    thread.send = AsyncMock()
    existing = _message()
    existing.content = render_lobby_post(
        room, closed=True, lobby_base_url="https://ap-lobby.example",
        organizer_id=ORGANIZER, ping_role_id=None,
    )
    thread.fetch_message = AsyncMock(return_value=existing)

    await _closed_refresh(bot, binding, room, thread)
    thread.send.assert_not_awaited()
    existing.edit.assert_not_awaited()      # identical content is not re-sent
    thread.edit.assert_not_awaited()
    bot.store.set_room_up_post.assert_not_awaited()


# -- withdrawing the room URL -------------------------------------------


async def test_removing_the_url_deletes_the_announcement(bot):
    url = "https://archipelago.gg/room/abc"
    binding = _bound(room_url=url, room_up_message_id=999)
    thread = _thread()
    old = _message(999)
    thread.fetch_message = AsyncMock(return_value=old)
    thread.send = AsyncMock()
    bot.get_channel = MagicMock(return_value=thread)

    await bot._sync_room_up_post(binding, _room(room_url=None))

    old.delete.assert_awaited_once()
    thread.send.assert_not_awaited()                       # nothing replaces it
    bot.store.set_room_up_post.assert_awaited_once_with(1234, None, None)
    assert binding.room_url is None and binding.room_up_message_id is None


async def test_re_adding_the_same_url_after_a_clear_announces_again(bot):
    # The point of clearing the stored URL: a re-add must not compare equal and do nothing.
    url = "https://archipelago.gg/room/abc"
    binding = _bound(room_url=None, room_up_message_id=None)
    thread = _thread()
    thread.send = AsyncMock(return_value=_message(1001))
    bot.get_channel = MagicMock(return_value=thread)

    await bot._sync_room_up_post(binding, _room(room_url=url))
    assert url in thread.send.await_args.args[0]
    bot.store.set_room_up_post.assert_awaited_once_with(1234, url, 1001)


async def test_a_room_that_never_had_a_url_is_untouched(bot):
    thread = _thread()
    thread.send = AsyncMock()
    thread.fetch_message = AsyncMock()
    bot.get_channel = MagicMock(return_value=thread)

    await bot._sync_room_up_post(_bound(), _room(room_url=None))
    thread.send.assert_not_awaited()
    thread.fetch_message.assert_not_awaited()
    bot.store.set_room_up_post.assert_not_awaited()


async def test_a_room_renamed_after_close_renames_the_thread(bot):
    binding = _bound()                       # managed_title == "[2026-07-12] Big Sync"
    thread = _thread()
    thread.name = "[2026-07-12] Big Sync"
    thread.send = AsyncMock()
    thread.fetch_message = AsyncMock(return_value=_message())

    await _closed_refresh(bot, binding, _room(name="Renamed Sync"), thread)

    thread.edit.assert_awaited_once_with(name="[2026-07-12] Renamed Sync")
    bot.store.set_managed_title.assert_awaited_once_with(1234, "[2026-07-12] Renamed Sync")
    # The post shows the name too, so it follows.
    edited = thread.fetch_message.return_value.edit.await_args.kwargs["content"]
    assert "Renamed Sync" in edited


async def test_a_rename_after_close_respects_a_hand_renamed_thread(bot):
    binding = _bound()
    thread = _thread()
    thread.name = "🔥 ours 🔥"                # someone took ownership of the name
    thread.send = AsyncMock()
    thread.fetch_message = AsyncMock(return_value=_message())

    await _closed_refresh(bot, binding, _room(name="Renamed Sync"), thread)
    thread.edit.assert_not_awaited()


async def test_removing_the_url_after_close_also_updates_the_post(bot):
    url = "https://archipelago.gg/room/abc"
    binding = _bound(room_url=url, room_up_message_id=999)
    thread = _thread()
    thread.name = "Big Sync"
    thread.fetch_message = AsyncMock(return_value=_message(999))
    thread.send = AsyncMock()

    await _closed_refresh(bot, binding, _room(), thread)

    bot.store.set_room_up_post.assert_awaited_once_with(1234, None, None)
    # The maintained post drops its Room line too, so post and announcement agree.
    edited = thread.fetch_message.return_value.edit.await_args.kwargs["content"]
    assert "🎮 Room:" not in edited


# -- what gets logged --------------------------------------------------


async def test_opening_a_thread_logs_the_tags_it_applied(bot, caplog):
    sync = _forum_tag(10, "Sync")
    channel = _forum_channel([sync])
    bot.forum_tag_keywords = {FORUM: {10: ("sync",)}}
    with caplog.at_level(logging.INFO, logger="eventhorizon.bot"):
        await _run(bot, channel)
    opened = [r.getMessage() for r in caplog.records if "opened thread" in r.getMessage()]
    assert len(opened) == 1 and "Sync" in opened[0]


async def test_a_refresh_that_changes_no_tags_says_nothing_about_tags(bot, caplog):
    """The reported bug: on restart every room re-enters, and merely *recomputing* tags logged as
    though the bot were retagging. Only a real change should say anything."""
    sync = _forum_tag(10, "Sync")
    parent = _forum_channel([sync])
    thread = _thread(parent=parent, applied=[sync])
    thread.name = "[2026-07-12] Big Sync"
    thread.send = AsyncMock()
    thread.fetch_message = AsyncMock(return_value=_message())
    bot.forum_tag_keywords = {FORUM: {10: ("sync",)}}
    bot.get_channel = MagicMock(return_value=thread)

    with caplog.at_level(logging.INFO, logger="eventhorizon.bot"):
        await bot._refresh_lobby_thread(
            _event(_room(), kind="updated"), _room(), closed=False,
            binding=_bound(applied_tag_ids=(10,)),
        )
    thread.edit.assert_not_awaited()                       # nothing actually applied...
    assert not [r for r in caplog.records if "tag" in r.getMessage().lower()]   # ...and nothing said


async def test_an_actual_retag_is_logged(bot, caplog):
    sync, race = _forum_tag(10, "Sync"), _forum_tag(30, "Race")
    parent = _forum_channel([sync, race])
    thread = _thread(parent=parent, applied=[sync])
    thread.name = "[2026-07-12] Big Sync"
    thread.send = AsyncMock()
    thread.fetch_message = AsyncMock(return_value=_message())
    bot.forum_tag_keywords = {FORUM: {10: ("sync",), 30: ("race",)}}
    bot.get_channel = MagicMock(return_value=thread)

    with caplog.at_level(logging.INFO, logger="eventhorizon.bot"):
        await bot._refresh_lobby_thread(
            _event(_room(description="a #mclabsync race"), kind="updated"),
            _room(description="a #mclabsync race"), closed=False,
            binding=_bound(applied_tag_ids=(10,)),
        )
    thread.edit.assert_awaited_once()
    assert [r for r in caplog.records if "tags +" in r.getMessage()]


async def test_an_actual_post_edit_is_logged(bot, caplog):
    """Every upkeep step logs what it changes; this one is the most frequent."""
    thread = _thread()
    thread.send = AsyncMock()
    stale = _message()
    stale.content = "stale"
    thread.fetch_message = AsyncMock(return_value=stale)
    bot.get_channel = MagicMock(return_value=thread)

    with caplog.at_level(logging.INFO, logger="eventhorizon.bot"):
        assert await bot._edit_managed_post(_bound(), "fresh body") is True
    stale.edit.assert_awaited_once()
    assert [r for r in caplog.records if "updated the post" in r.getMessage()]


async def test_an_unchanged_post_is_neither_edited_nor_logged(bot, caplog):
    # A closed room is refreshed every poll for a day - it must be silent when nothing changed.
    thread = _thread()
    same = _message()
    same.content = "identical body"
    thread.fetch_message = AsyncMock(return_value=same)
    bot.get_channel = MagicMock(return_value=thread)

    with caplog.at_level(logging.INFO, logger="eventhorizon.bot"):
        assert await bot._edit_managed_post(_bound(), "identical body") is True
    same.edit.assert_not_awaited()
    assert not caplog.records


# -- the watcher waits for the gateway cache ---------------------------


async def test_the_watcher_does_not_poll_before_the_cache_is_ready(bot):
    """setup_hook runs before READY. Polling cold means every channel/role lookup misses - and a
    room entering on that first poll loses its announcement channel to a None lookup."""
    ready = asyncio.Event()
    bot.wait_until_ready = ready.wait
    bot.lobby_watcher.start = MagicMock()
    bot.config = _config(lobby_api_key="k", lobby_poll_seconds=20)

    bot._start_lobby_watcher()
    await asyncio.sleep(0)
    bot.lobby_watcher.start.assert_not_called()   # still waiting on READY

    ready.set()
    await asyncio.sleep(0)
    bot.lobby_watcher.start.assert_called_once()


async def test_a_disabled_watcher_starts_nothing(bot):
    bot.lobby_watcher.start = MagicMock()
    bot.config = _config(lobby_api_key="k", lobby_poll_seconds=0)
    bot._start_lobby_watcher()
    assert bot._watcher_start_task is None
    bot.lobby_watcher.start.assert_not_called()


async def test_no_api_key_starts_nothing(bot):
    bot.lobby_watcher.start = MagicMock()
    bot.config = _config(lobby_api_key=None, lobby_poll_seconds=20)
    bot._start_lobby_watcher()
    assert bot._watcher_start_task is None
    bot.lobby_watcher.start.assert_not_called()
