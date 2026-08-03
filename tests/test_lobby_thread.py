"""The watcher -> Discord thread path in bot.py, with a faked-out Discord channel and store.

Covers the wiring the pure helpers can't: which channel a room's thread lands in, the ping, the
forum tags applied at creation, and the binding written afterwards.
"""

from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from cryptography.fernet import Fernet

from eventhorizon.bot import EventHorizonBot
from eventhorizon.config import Config
from eventhorizon.db import Binding, Source, Status, WatchRule
from eventhorizon.lobby_api import LobbyOpenRoom
from eventhorizon.lobby_watcher import WatchEvent

GUILD = 55
FORUM = 900
ROOM = "uuid-a"


def _config(**kw):
    base = dict(
        discord_token="x",
        super_admin_ids=frozenset(),
        forum_channel_ids=frozenset(),
        lobby_api_base="https://ap-lobby.example",
        lobby_api_key=None,
        lobby_poll_seconds=0,
        fernet_key=Fernet.generate_key().decode(),
        data_dir=".",
        database_url="postgresql://u:p@localhost/db",
        bot_slot_name="EventHorizon",
        log_level="INFO",
    )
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
    bot.store.set_announcement = AsyncMock()
    bot.store.set_managed_title = AsyncMock()
    yield bot
    await bot.lobby.close()
    await bot.resolver.close()


async def _run(bot, channel, room=None, **rule_kw):
    room = room or _room()
    bot.watch_rules = {GUILD: {"mclabsync": WatchRule("mclabsync", FORUM, **rule_kw)}}
    bot.get_channel = MagicMock(
        side_effect=lambda cid: channel if cid == channel.id else channel.create_thread.return_value.thread
    )
    return await bot._open_or_adopt_lobby_thread(_event(room), room)


async def test_thread_opens_in_the_hashtags_channel(bot):
    channel = _forum_channel()
    await _run(bot, channel)

    channel.create_thread.assert_awaited_once()
    kwargs = channel.create_thread.await_args.kwargs
    assert kwargs["name"] == "Big Sync"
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


async def test_date_prefix_applies_to_the_thread_name(bot):
    channel = _forum_channel()
    bot.date_prefix_guilds = {GUILD}
    await _run(bot, channel)
    assert channel.create_thread.await_args.kwargs["name"] == "2026-07-12 Big Sync"


async def test_date_prefix_is_per_guild(bot):
    channel = _forum_channel()
    bot.date_prefix_guilds = {GUILD + 1}
    await _run(bot, channel)
    assert channel.create_thread.await_args.kwargs["name"] == "Big Sync"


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
    # Matches what _room() renders, so title upkeep is a no-op unless a test says otherwise.
    kw.setdefault("managed_title", "Big Sync")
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
    bot.store.set_announcement.assert_awaited_once_with(1234, url, 999)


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
    binding = _bound(room_url="https://archipelago.gg/room/old1", announce_message_id=999)
    new_url = "https://archipelago.gg/room/new2"

    bot.get_channel = MagicMock(return_value=thread)
    await bot._refresh_lobby_thread(
        _event(_room(room_url=new_url), kind="updated"), _room(room_url=new_url),
        closed=False, binding=binding,
    )
    old.delete.assert_awaited_once()          # exactly one announcement survives
    assert new_url in thread.send.await_args.args[0]
    bot.store.set_announcement.assert_awaited_once_with(1234, new_url, 1001)


async def test_no_announcement_without_a_room_url(bot):
    thread = _thread()
    thread.send = AsyncMock()
    await _refresh(bot, _bound(), _room(), thread)
    thread.send.assert_not_awaited()


# -- thread title upkeep -----------------------------------------------


async def test_thread_is_renamed_when_the_room_name_changes(bot):
    thread = _thread()
    thread.name = "Big Sync"
    thread.send = AsyncMock()
    await _refresh(bot, _bound(), _room(name="Bigger Sync"), thread)
    thread.edit.assert_awaited_once_with(name="Bigger Sync")
    bot.store.set_managed_title.assert_awaited_once_with(1234, "Bigger Sync")


async def test_date_prefix_is_refreshed_when_the_close_date_moves(bot):
    """The prefix states the close date - if the room is extended it must not keep lying."""
    thread = _thread()
    thread.name = "2026-07-12 Big Sync"
    thread.send = AsyncMock()
    bot.date_prefix_guilds = {GUILD}
    binding = _bound(managed_title="2026-07-12 Big Sync")
    await _refresh(bot, binding, _room(close_date=1784000000), thread)  # 2026-07-14
    thread.edit.assert_awaited_once_with(name="2026-07-14 Big Sync")


async def test_an_unchanged_title_is_not_rewritten(bot):
    thread = _thread()
    thread.name = "Big Sync"
    thread.send = AsyncMock()
    await _refresh(bot, _bound(), _room(), thread)
    thread.edit.assert_not_awaited()


async def test_a_hand_renamed_thread_is_left_alone(bot):
    thread = _thread()
    thread.name = "🔥 our big sync 🔥"  # someone renamed it
    thread.send = AsyncMock()
    await _refresh(bot, _bound(), _room(name="Bigger Sync"), thread)
    thread.edit.assert_not_awaited()
    # And the bot adopts their name, so it stops trying on every later edit.
    bot.store.set_managed_title.assert_awaited_once_with(1234, "🔥 our big sync 🔥")


async def test_date_prefix_upkeep_is_per_guild(bot):
    thread = _thread()
    thread.name = "Big Sync"
    thread.send = AsyncMock()
    bot.date_prefix_guilds = {GUILD + 1}  # a different guild has it on
    await _refresh(bot, _bound(), _room(name="Bigger Sync"), thread)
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
    await bot.set_date_prefix(GUILD, True)

    fresh = EventHorizonBot(_config())
    fresh.store = store
    try:
        await fresh._load_permissions()
        assert fresh.watch_rules == {
            GUILD: {"sync": WatchRule("sync", FORUM, 77), "async": WatchRule("async", FORUM, None)}
        }
        assert fresh.forum_tag_keywords == {FORUM: {10: ("sync", "weekly sync")}}
        assert fresh.date_prefix_guilds == {GUILD}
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
