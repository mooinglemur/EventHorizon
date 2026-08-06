"""Integration tests for the connection supervisor (require DATABASE_URL + a fake AP server)."""

import asyncio

import pytest
from cryptography.fernet import Fernet

from eventhorizon.archipelago.client import AdminAuthError
from eventhorizon.archipelago.resolver import NotYetLive, Resolver
from eventhorizon.archipelago.supervisor import NotLiveError, Supervisor
from eventhorizon.crypto import SecretBox
from eventhorizon.db import Binding, Source, Status
from tests._helpers import fake_ap_server, free_port


async def _wait(pred, timeout=6.0):
    loop = asyncio.get_event_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if pred():
            return True
        await asyncio.sleep(0.05)
    return False


async def _supervisor(store, said=None):
    """A supervisor wired to the real resolver. Pass ``said`` to capture status announcements."""
    box = SecretBox(Fernet.generate_key().decode())
    resolver = Resolver(lobby=None, secrets=box)

    async def _say(thread_id, text):
        if said is not None:
            said.append(text)

    sup = Supervisor(
        store=store, resolver=resolver, feed_sink=lambda tid, t: None, status_sink=_say
    )
    return sup, resolver, box


async def test_lazy_reconnect_reresolves_port(store):
    port_a, port_b = free_port(), free_port()
    sup, resolver, box = await _supervisor(store)
    await store.upsert(Binding(thread_id=1, guild_id=9, source=Source.MANUAL, slot_name="Bot",
                               host="localhost", port=port_a,
                               server_password_enc=box.encrypt("pw")))
    try:
        async with fake_ap_server(port_a):
            sup.start(1)
            assert await _wait(lambda: sup.is_live(1)), "should reach LIVE"
        # server_a is now closed -> we should notice the drop and go dormant, NOT auto-reconnect
        assert await _wait(lambda: not sup.is_live(1))
        assert (await store.get(1)).status is Status.DISCONNECTED
        await asyncio.sleep(1.0)
        assert not sup.is_live(1), "must stay dormant (no auto-reconnect)"
        # room re-hosts on a new port; an on-demand command re-resolves and reconnects
        async with fake_ap_server(port_b):
            await store.set_host_port(1, "localhost", port_b)
            out = await sup.run_admin(1, "/players")
            assert "Zelda" in out and sup.is_live(1)
    finally:
        await sup.shutdown()
        await resolver.close()


async def test_close_blocks_open_restores(store):
    port = free_port()
    sup, resolver, box = await _supervisor(store)
    await store.upsert(Binding(thread_id=1, guild_id=9, source=Source.MANUAL, slot_name="Bot",
                               host="localhost", port=port,
                               server_password_enc=box.encrypt("pw")))
    try:
        async with fake_ap_server(port):
            out = await sup.run_admin(1, "/players")
            assert "Zelda" in out and sup.is_live(1)

            # close -> disconnect + refuse to reconnect
            await store.set_closed(1, True)
            await sup.stop(1)
            with pytest.raises(NotLiveError):
                await sup.run_admin(1, "/players")
            assert not sup.is_live(1)

            # open -> reconnect on demand again
            await store.set_closed(1, False)
            out = await sup.run_admin(1, "/players")
            assert "Zelda" in out and sup.is_live(1)
    finally:
        await sup.shutdown()
        await resolver.close()


async def test_rehydrate_is_fully_lazy(store):
    sup, resolver, _box = await _supervisor(store)
    await store.upsert(Binding(thread_id=1, guild_id=9, source=Source.MANUAL, host="h", port=1,
                               slot_name="A", status=Status.LIVE))
    try:
        await sup.rehydrate()
        assert sup._conns == {}, "rehydrate must not open any connections"
        assert (await store.get(1)).status is Status.DISCONNECTED  # stale LIVE demoted
    finally:
        await sup.shutdown()
        await resolver.close()


# -- connection-state announcements ------------------------------------


async def _bound(store, port, box, thread_id=1):
    await store.upsert(Binding(thread_id=thread_id, guild_id=9, source=Source.MANUAL,
                               slot_name="Bot", host="localhost", port=port,
                               server_password_enc=box.encrypt("pw")))


async def test_both_edges_are_announced_once_each(store):
    port = free_port()
    said = []
    sup, resolver, box = await _supervisor(store, said)
    await _bound(store, port, box)
    try:
        async with fake_ap_server(port):
            sup.start(1)
            assert await _wait(lambda: sup.is_live(1))
        assert await _wait(lambda: len(said) == 2)
        assert said[0].startswith("🟢") and f"localhost:{port}" in said[0]
        assert said[1].startswith("🔴") and "/ap connect" in said[1]
    finally:
        await sup.shutdown()
        await resolver.close()


async def test_a_failed_retry_while_dormant_says_nothing_more(store):
    # The room is simply down. Retrying must not add a message per attempt.
    port = free_port()
    said = []
    sup, resolver, box = await _supervisor(store, said)
    await _bound(store, port, box)
    try:
        async with fake_ap_server(port):
            sup.start(1)
            assert await _wait(lambda: sup.is_live(1))
        assert await _wait(lambda: len(said) == 2)
        for _ in range(3):
            assert not await sup.connect_now(1)
        assert len(said) == 2, f"extra messages: {said[2:]}"
    finally:
        await sup.shutdown()
        await resolver.close()


async def test_a_reconnect_announces_again(store):
    port = free_port()
    said = []
    sup, resolver, box = await _supervisor(store, said)
    await _bound(store, port, box)
    try:
        async with fake_ap_server(port):
            sup.start(1)
            assert await _wait(lambda: sup.is_live(1))
        assert await _wait(lambda: len(said) == 2)
        async with fake_ap_server(port):
            assert await sup.connect_now(1)
        assert len(said) == 3 and said[2].startswith("🟢")
    finally:
        await sup.shutdown()
        await resolver.close()


async def test_our_own_teardown_is_not_announced(store):
    # /ap close and bot shutdown are not "the room dropped us" - the thread shouldn't be told.
    port = free_port()
    said = []
    sup, resolver, box = await _supervisor(store, said)
    await _bound(store, port, box)
    try:
        async with fake_ap_server(port):
            sup.start(1)
            # Wait on the message, not on is_live: the client is attached a moment before the
            # announcement is awaited, so the two are not simultaneous.
            assert await _wait(lambda: len(said) == 1)
            assert said[0].startswith("🟢")
            await sup.stop(1)
            await asyncio.sleep(0.2)
            assert len(said) == 1, f"teardown announced: {said[1:]}"
    finally:
        await sup.shutdown()
        await resolver.close()


async def test_connect_now_reports_failure_and_keeps_polling_while_pending(store):
    sup, resolver, _box = await _supervisor(store)
    # No slot name -> bring-up parks the binding in PENDING rather than failing outright.
    await store.upsert(Binding(thread_id=1, guild_id=9, source=Source.MANUAL,
                               host="localhost", port=free_port()))
    try:
        assert await sup.connect_now(1) is False
        assert (await store.get(1)).status is Status.PENDING
        conn = sup._conns.get(1)
        assert conn is not None and conn.bringup_task is not None, "should keep watching"
    finally:
        await sup.shutdown()
        await resolver.close()


async def test_restart_replaces_a_live_connection(store):
    # A rebind changes the coordinates, so an existing connection is stale even though it looks fine.
    port_a, port_b = free_port(), free_port()
    sup, resolver, box = await _supervisor(store)
    await _bound(store, port_a, box)
    try:
        async with fake_ap_server(port_a), fake_ap_server(port_b) as captured_b:
            sup.start(1)
            assert await _wait(lambda: sup.is_live(1))
            await store.set_host_port(1, "localhost", port_b)
            await sup.restart(1)
            assert await _wait(lambda: sup.is_live(1))
            assert await _wait(lambda: "connect" in captured_b), "must be on the new server"
        # start() alone would have left it on the old one.
        assert (await store.get(1)).port == port_b
    finally:
        await sup.shutdown()
        await resolver.close()


# -- admin auth is optional --------------------------------------------


async def test_a_room_without_an_admin_password_still_goes_live(store):
    # Regression: this used to abort the whole bring-up, so the feed relay never started either.
    port = free_port()
    said = []
    sup, resolver, _box = await _supervisor(store, said)
    await store.upsert(Binding(thread_id=1, guild_id=9, source=Source.MANUAL, slot_name="Bot",
                               host="localhost", port=port))  # no server_password_enc
    try:
        async with fake_ap_server(port):
            sup.start(1)
            assert await _wait(lambda: sup.is_live(1)), "must join the room anyway"
            assert (await store.get(1)).status is Status.LIVE
            # ...and the thread is told, rather than finding out at the first admin command.
            assert await _wait(lambda: len(said) == 1)
            assert "no admin password" in said[0]
            assert sup.admin_error(1) is not None
    finally:
        await sup.shutdown()
        await resolver.close()


async def test_admin_without_a_password_is_a_distinct_failure(store):
    # NotLiveError means "couldn't reach the room" and would send someone chasing the wrong thing.
    port = free_port()
    sup, resolver, _box = await _supervisor(store)
    await store.upsert(Binding(thread_id=1, guild_id=9, source=Source.MANUAL, slot_name="Bot",
                               host="localhost", port=port))
    try:
        async with fake_ap_server(port):
            sup.start(1)
            assert await _wait(lambda: sup.is_live(1))
            with pytest.raises(AdminAuthError):
                await sup.run_admin(1, "/players")
    finally:
        await sup.shutdown()
        await resolver.close()


async def test_a_working_admin_login_reports_no_problem(store):
    port = free_port()
    said = []
    sup, resolver, box = await _supervisor(store, said)
    await _bound(store, port, box)
    try:
        async with fake_ap_server(port):
            sup.start(1)
            assert await _wait(lambda: sup.is_live(1))
            assert await _wait(lambda: len(said) == 1)
            assert "unavailable" not in said[0]
            assert sup.admin_error(1) is None
    finally:
        await sup.shutdown()
        await resolver.close()


async def test_a_late_admin_password_upgrades_without_dropping_the_room(store):
    port = free_port()
    said = []
    sup, resolver, _box = await _supervisor(store, said)
    await store.upsert(Binding(thread_id=1, guild_id=9, source=Source.MANUAL, slot_name="Bot",
                               host="localhost", port=port))  # joined without admin
    try:
        async with fake_ap_server(port):
            sup.start(1)
            assert await _wait(lambda: sup.is_live(1))
            assert await _wait(lambda: len(said) == 1)
            client = sup._conns[1].client

            assert await sup.authenticate(1, "adminpw") is True
            assert sup.admin_error(1) is None
            assert sup._conns[1].client is client, "must be the same session, not a reconnect"
            assert sup.is_live(1), "the feed never stopped"
            # ...and the admin path works now, without anyone reconnecting.
            assert "Zelda" in await sup.run_admin(1, "/players")
            assert said[-1].startswith("🔑")
    finally:
        await sup.shutdown()
        await resolver.close()


async def test_authenticating_an_already_authenticated_thread_is_a_no_op(store):
    port = free_port()
    said = []
    sup, resolver, box = await _supervisor(store, said)
    await _bound(store, port, box)
    try:
        async with fake_ap_server(port):
            sup.start(1)
            # The connect message, not is_live: the client is attached just before it is sent.
            assert await _wait(lambda: len(said) == 1)
            assert await sup.authenticate(1, "adminpw") is True
            assert len(said) == 1, "nothing new to announce"
    finally:
        await sup.shutdown()
        await resolver.close()


async def test_authenticating_a_dormant_thread_brings_it_up_instead(store):
    # The caller shouldn't have to know which state the thread was in.
    port = free_port()
    sup, resolver, _box = await _supervisor(store)
    await store.upsert(Binding(thread_id=1, guild_id=9, source=Source.MANUAL, slot_name="Bot",
                               host="localhost", port=port))
    try:
        assert await sup.authenticate(1, "adminpw") is False   # wasn't connected
        conn = sup._conns.get(1)
        assert conn is not None and conn.bringup_task is not None
    finally:
        await sup.shutdown()
        await resolver.close()


async def test_a_wrong_late_password_leaves_the_room_joined(store):
    port = free_port()
    sup, resolver, _box = await _supervisor(store)
    await store.upsert(Binding(thread_id=1, guild_id=9, source=Source.MANUAL, slot_name="Bot",
                               host="localhost", port=port))
    try:
        async with fake_ap_server(port, login_reply="Password incorrect."):
            sup.start(1)
            assert await _wait(lambda: sup.is_live(1))
            assert await sup.authenticate(1, "nope") is False
            assert sup.is_live(1), "a bad password must not cost us the room"
            assert "rejected" in sup.admin_error(1)
    finally:
        await sup.shutdown()
        await resolver.close()


async def test_every_room_shares_one_data_package_store(store):
    """Games repeat across a guild's rooms; fetching each one per thread defeats the cache."""
    sup, resolver, _box = await _supervisor(store)
    try:
        assert sup._data_package is not None
        clients = []
        for thread_id, port in ((1, free_port()), (2, free_port())):
            await store.upsert(Binding(thread_id=thread_id, guild_id=9, source=Source.MANUAL,
                                       slot_name="Bot", host="localhost", port=port))
            async with fake_ap_server(port):
                sup.start(thread_id)
                assert await _wait(lambda t=thread_id: sup.is_live(t))
                clients.append(sup._conns[thread_id].client)
        assert clients[0]._data_package is clients[1]._data_package is sup._data_package
    finally:
        await sup.shutdown()
        await resolver.close()


async def test_an_unconfigured_thread_does_not_poll_forever(store):
    """An auto-created thread nobody has run /ap slot on must cost nothing.

    The watcher starts a bring-up as soon as the room URL appears, and without a slot that can never
    succeed - so retrying once a minute for the life of the room is pure waste.
    """
    sup, resolver, _box = await _supervisor(store)
    await store.upsert(Binding(thread_id=1, guild_id=9, source=Source.MANUAL,
                               host="localhost", port=free_port()))  # no slot_name
    try:
        sup.start(1)
        task = sup._conns[1].bringup_task
        assert await _wait(lambda: task.done()), "must give up, not sit in the pending poll"
        assert (await store.get(1)).status is Status.PENDING   # honest about why
        assert not sup.is_live(1)
    finally:
        await sup.shutdown()
        await resolver.close()


class _NotHostedYet:
    """A resolver for a room that exists but has no server yet - the signup-phase state."""

    async def resolve(self, binding):
        raise NotYetLive("not hosted yet")

    async def close(self):
        pass


async def test_a_configured_thread_keeps_watching_for_its_room(store):
    # The counterpart: a room mid-signup *will* come up on its own, so this one does keep polling.
    sup = Supervisor(store=store, resolver=_NotHostedYet(), feed_sink=lambda tid, t: None)
    await store.upsert(Binding(thread_id=1, guild_id=9, source=Source.LOBBY, slot_name="Bot",
                               lobby_room_id="uuid-a"))
    try:
        sup.start(1)
        await asyncio.sleep(0.5)
        assert (await store.get(1)).status is Status.PENDING
        assert not sup._conns[1].bringup_task.done(), "should still be waiting for the room"
    finally:
        await sup.shutdown()


async def test_an_unconfigured_thread_does_not_poll_even_when_the_room_is_coming(store):
    # Same "not hosted yet" state, but with no slot: nothing to wait *for*.
    sup = Supervisor(store=store, resolver=_NotHostedYet(), feed_sink=lambda tid, t: None)
    await store.upsert(Binding(thread_id=1, guild_id=9, source=Source.LOBBY,
                               lobby_room_id="uuid-a"))
    try:
        sup.start(1)
        assert await _wait(lambda: sup._conns[1].bringup_task.done())
    finally:
        await sup.shutdown()


async def test_setting_the_slot_is_what_starts_it(store):
    # Stopping early loses nothing: the action that makes the thread connectable starts it again.
    port = free_port()
    sup, resolver, _box = await _supervisor(store)
    await store.upsert(Binding(thread_id=1, guild_id=9, source=Source.MANUAL,
                               host="localhost", port=port))
    try:
        async with fake_ap_server(port):
            sup.start(1)
            assert await _wait(lambda: sup._conns[1].bringup_task.done())
            assert not sup.is_live(1)
            await store.set_slot_name(1, "Bot")   # what /ap slot does, then it restarts
            await sup.restart(1)
            assert await _wait(lambda: sup.is_live(1))
    finally:
        await sup.shutdown()
        await resolver.close()
