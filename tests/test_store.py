"""Integration tests for the PostgreSQL BindingStore (require DATABASE_URL)."""

from cryptography.fernet import Fernet

from eventhorizon.crypto import SecretBox
from eventhorizon.db import Binding, Source, Status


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
    await store.set_watched_hashtags(100, {"mclabsync"})
    await store.set_watched_hashtags(200, {"weekly", "async"})
    assert await store.get_privileged_role_ids(100) == {11, 22}
    assert await store.get_privileged_role_ids(200) == {33}
    assert await store.get_all_privileged_role_ids() == {100: {11, 22}, 200: {33}}
    assert await store.get_all_guild_admin_ids() == {100: {7}}
    # allowed channels are stored under their own prefix and don't leak into the other id-sets.
    assert await store.get_allowed_channel_ids(100) == {555}
    assert await store.get_all_allowed_channel_ids() == {100: {555}, 200: {666, 777}}
    assert await store.get_all_guild_admin_ids() == {100: {7}}
    # watched hashtags are string sets under their own prefix — separate from the id-sets above.
    assert await store.get_watched_hashtags(100) == {"mclabsync"}
    assert await store.get_all_watched_hashtags() == {100: {"mclabsync"}, 200: {"weekly", "async"}}
    assert await store.get_watched_hashtags(300) is None
