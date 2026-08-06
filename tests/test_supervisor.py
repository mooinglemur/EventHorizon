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


async def _supervisor(store):
    box = SecretBox(Fernet.generate_key().decode())
    resolver = Resolver(lobby=None, secrets=box)
    sup = Supervisor(store=store, resolver=resolver, feed_sink=lambda tid, t: None)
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
