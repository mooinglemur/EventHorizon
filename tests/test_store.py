"""Integration tests for the PostgreSQL BindingStore (require DATABASE_URL)."""

from cryptography.fernet import Fernet

from eventhorizon.crypto import SecretBox
from eventhorizon.db import Binding, Source, Status, WatchRule


async def test_crud_and_setters(store):
    box = SecretBox(Fernet.generate_key().decode())
    await store.upsert(Binding(thread_id=1, guild_id=9, source=Source.LOBBY,
                               lobby_room_id="uuid-x", slot_name="Zelda", feed_mode="no-filler"))
    got = await store.get(1)
    assert got.source is Source.LOBBY and got.slot_name == "Zelda"
    assert got.feed_mode == "no-filler" and got.closed is False and got.status is Status.PENDING

    await store.set_admin_password(1, box.encrypt("adminpw"))
    await store.set_connect_password(1, box.encrypt("joinpw"))
    await store.set_host_port(1, "h", 40000)
    await store.set_status(1, Status.LIVE)
    await store.set_feed_mode(1, "custom:chat,items|progression")
    await store.set_closed(1, True)
    await store.set_slot_name(1, "Link")

    got = await store.get(1)
    assert box.decrypt(got.server_password_enc) == "adminpw"
    assert box.decrypt(got.connect_password_enc) == "joinpw"
    assert (got.host, got.port) == ("h", 40000) and got.status is Status.LIVE
    assert got.feed_mode == "custom:chat,items|progression"
    assert got.closed is True and got.slot_name == "Link"


async def test_reset_live_status(store):
    await store.upsert(Binding(thread_id=1, guild_id=9, source=Source.MANUAL, status=Status.LIVE))
    await store.reset_live_status()
    assert (await store.get(1)).status is Status.DISCONNECTED


async def test_delete(store):
    await store.upsert(Binding(thread_id=1, guild_id=9, source=Source.MANUAL))
    assert {b.thread_id for b in await store.all()} == {1}
    assert await store.delete(1) is True
    assert await store.get(1) is None
    assert await store.delete(1) is False


async def test_per_guild_settings_isolation(store):
    assert await store.get_privileged_role_ids(100) is None
    await store.set_privileged_role_ids(100, {11, 22})
    await store.set_privileged_role_ids(200, {33})
    await store.set_guild_admin_ids(100, {7})
    await store.set_allowed_channel_ids(100, {555})
    await store.set_allowed_channel_ids(200, {666, 777})
    assert await store.get_privileged_role_ids(100) == {11, 22}
    assert await store.get_privileged_role_ids(200) == {33}
    assert await store.get_all_privileged_role_ids() == {100: {11, 22}, 200: {33}}
    assert await store.get_all_guild_admin_ids() == {100: {7}}
    # allowed channels are stored under their own prefix and don't leak into the other id-sets.
    assert await store.get_allowed_channel_ids(100) == {555}
    assert await store.get_all_allowed_channel_ids() == {100: {555}, 200: {666, 777}}
    assert await store.get_all_guild_admin_ids() == {100: {7}}


async def test_watch_rules_roundtrip(store):
    assert await store.get_all_watch_rules() == {}
    await store.set_watch_rules(100, {
        "sync": WatchRule(hashtag="sync", channel_id=555, ping_role_id=999),
        # two hashtags may share one channel; this one doesn't ping.
        "async": WatchRule(hashtag="async", channel_id=555),
    })
    await store.set_watch_rules(200, {"weekly": WatchRule(hashtag="weekly", channel_id=666)})
    rules = await store.get_all_watch_rules()
    assert rules[100]["sync"] == WatchRule("sync", 555, 999)
    assert rules[100]["async"] == WatchRule("async", 555, None)
    assert rules[200] == {"weekly": WatchRule("weekly", 666, None)}
    # Setting replaces the whole rule set, so a removal persists.
    await store.set_watch_rules(100, {"sync": WatchRule(hashtag="sync", channel_id=555)})
    assert set((await store.get_all_watch_rules())[100]) == {"sync"}


async def test_forum_tag_keywords_roundtrip(store):
    assert await store.get_all_forum_tag_keywords() == {}
    await store.set_forum_tag_keywords(555, {10: ("sync",), 11: ("async", "weekly async")})
    await store.set_forum_tag_keywords(666, {12: ("race",)})
    got = await store.get_all_forum_tag_keywords()
    assert got[555] == {10: ("sync",), 11: ("async", "weekly async")}
    assert got[666] == {12: ("race",)}
    # An empty keyword list drops the tag rather than storing a mapping that can never match.
    await store.set_forum_tag_keywords(555, {10: ("sync",), 11: ()})
    assert (await store.get_all_forum_tag_keywords())[555] == {10: ("sync",)}


async def test_date_prefix_flag(store):
    # On by default, so what's carried is the opt-outs - a guild with no row at all is enabled.
    assert await store.get_date_prefix_off_guilds() == set()
    await store.set_date_prefix(100, True)
    await store.set_date_prefix(200, False)
    assert await store.get_date_prefix_off_guilds() == {200}
    await store.set_date_prefix(200, True)
    assert await store.get_date_prefix_off_guilds() == set()


async def test_auto_thread_linkage_and_reverse_lookup(store):
    await store.upsert(Binding(
        thread_id=1, guild_id=100, source=Source.LOBBY, lobby_room_id="uuid-a",
        auto_created=True, managed_message_id=888, close_at=1783832340,
    ))
    # same room UUID in a different guild is a distinct thread (per-guild uniqueness).
    await store.upsert(Binding(
        thread_id=2, guild_id=200, source=Source.LOBBY, lobby_room_id="uuid-a",
    ))
    got = await store.get_by_lobby_room(100, "uuid-a")
    assert got.thread_id == 1 and got.auto_created is True
    assert got.managed_message_id == 888 and got.close_at == 1783832340
    assert (await store.get_by_lobby_room(200, "uuid-a")).thread_id == 2
    assert await store.get_by_lobby_room(100, "uuid-missing") is None

    # lifecycle setter updates the maintained post + close time in place.
    await store.set_managed_post(1, message_id=888, close_at=1784000000)
    refreshed = await store.get_by_lobby_room(100, "uuid-a")
    assert refreshed.close_at == 1784000000 and refreshed.managed_message_id == 888


async def test_auto_thread_upkeep_fields(store):
    await store.upsert(Binding(
        thread_id=1, guild_id=100, source=Source.LOBBY, lobby_room_id="uuid-a",
        auto_created=True, managed_message_id=888, organizer_id=42,
        applied_tag_ids=(10, 30), ping_role_id=77,
    ))
    got = await store.get(1)
    assert got.organizer_id == 42 and got.ping_role_id == 77
    assert got.applied_tag_ids == (10, 30)  # BIGINT[] round-trips as a tuple
    assert got.room_up_message_id is None and got.room_url is None
    assert got.announcement_message_id is None

    await store.set_managed_title(1, "2026-07-12 Big Sync")
    assert (await store.get(1)).managed_title == "2026-07-12 Big Sync"

    await store.set_applied_tag_ids(1, (10,))
    assert (await store.get(1)).applied_tag_ids == (10,)

    url = "https://archipelago.gg/room/abc"
    await store.set_room_up_post(1, url, 999)
    got = await store.get(1)
    assert got.room_url == url and got.room_up_message_id == 999

    # A regenerated room replaces both together.
    await store.set_room_up_post(1, "https://archipelago.gg/room/def", 1001)
    got = await store.get(1)
    assert got.room_url.endswith("/def") and got.room_up_message_id == 1001

    await store.set_announcement_message(1, 4242)
    assert (await store.get(1)).announcement_message_id == 4242

    # An empty tag list persists as empty, not NULL-ish garbage.
    await store.set_applied_tag_ids(1, ())
    assert (await store.get(1)).applied_tag_ids == ()


async def test_announce_channel_setting(store):
    assert await store.get_all_announce_channels() == {}
    await store.set_announce_channel(100, 777)
    await store.set_announce_channel(200, 888)
    assert await store.get_all_announce_channels() == {100: 777, 200: 888}
    # Clearing drops the guild from the map rather than storing a bogus channel.
    await store.set_announce_channel(100, None)
    assert await store.get_all_announce_channels() == {200: 888}


async def test_reverse_lookup_finds_a_closed_rooms_thread(store):
    # Closed rooms keep arriving through the listing for a day, so the adopt path has to keep
    # resolving them to their existing thread rather than opening a second one.
    await store.upsert(Binding(
        thread_id=1, guild_id=100, source=Source.LOBBY, lobby_room_id="uuid-a",
        auto_created=True, managed_message_id=888, close_at=1_000_000,
    ))
    got = await store.get_by_lobby_room(100, "uuid-a")
    assert got is not None and got.thread_id == 1
