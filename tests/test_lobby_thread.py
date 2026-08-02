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
from eventhorizon.db import Source, Status, WatchRule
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


def _forum_channel(tags=()):
    """A stand-in that still satisfies ``isinstance(channel, discord.ForumChannel)``."""
    channel = MagicMock(spec=discord.ForumChannel)
    channel.id = FORUM
    channel.available_tags = list(tags)
    channel.guild = MagicMock()
    channel.guild.id = GUILD
    channel.guild.get_role.return_value = None
    created = MagicMock()
    created.thread.id = 1234
    created.message.id = 5678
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
    yield bot
    await bot.lobby.close()
    await bot.resolver.close()


async def _run(bot, channel, room=None, **rule_kw):
    room = room or _room()
    bot.watch_rules = {GUILD: {"mclabsync": WatchRule("mclabsync", FORUM, **rule_kw)}}
    bot.get_channel = MagicMock(return_value=channel)
    await bot._open_or_adopt_lobby_thread(_event(room), room)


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
