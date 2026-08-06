"""Integration tests for the connection supervisor (require DATABASE_URL + a fake AP server)."""

import asyncio

import pytest
from cryptography.fernet import Fernet

from eventhorizon.archipelago.resolver import Resolver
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
