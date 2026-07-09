"""Smoke test for the PostgreSQL BindingStore + supervisor, against a REAL Postgres.

Run against a throwaway/test database (it writes rows, then cleans up its own test ids):

    DATABASE_URL=postgresql://eventhorizon:pw@localhost:5432/eventhorizon \
        python scripts/verify_pg.py

Covers: store CRUD + every setter, per-guild settings isolation, reset_live_status, and the
lazy-reconnect + close/open flows driven through the supervisor against a fake Archipelago server.
"""

import asyncio
import json
import logging
import os

import websockets
from cryptography.fernet import Fernet

from eventhorizon.crypto import SecretBox
from eventhorizon.db import Binding, BindingStore, Source, Status
from eventhorizon.archipelago.resolver import Resolver
from eventhorizon.archipelago.supervisor import Supervisor

logging.getLogger("websockets").setLevel(logging.CRITICAL)

# High, unlikely-to-collide test ids (fit in BIGINT).
T1 = 9_000_000_000_000_000_001
T2 = 9_000_000_000_000_000_002
G = 9_000_000_000_000_000_009
PORT_A, PORT_B = 28811, 28812


async def _cleanup(store: BindingStore) -> None:
    await store.delete(T1)
    await store.delete(T2)
    await store._db.execute("DELETE FROM settings WHERE key LIKE $1", "%" + str(G))


async def test_store(store: BindingStore) -> None:
    await _cleanup(store)
    box = SecretBox(Fernet.generate_key().decode())
    b = Binding(thread_id=T1, guild_id=G, source=Source.LOBBY, lobby_room_id="uuid-x",
                slot_name="Zelda", feed_mode="no-filler")
    await store.upsert(b)
    got = await store.get(T1)
    assert got is not None and got.source is Source.LOBBY and got.slot_name == "Zelda"
    assert got.feed_mode == "no-filler" and got.closed is False and got.status is Status.PENDING

    await store.set_admin_password(T1, box.encrypt("adminpw"))
    await store.set_connect_password(T1, box.encrypt("joinpw"))
    await store.set_host_port(T1, "h", 40000)
    await store.set_status(T1, Status.LIVE)
    await store.set_feed_mode(T1, "custom:chat,items|progression")
    await store.set_closed(T1, True)
    await store.set_slot_name(T1, "Link")
    got = await store.get(T1)
    assert box.decrypt(got.server_password_enc) == "adminpw"
    assert box.decrypt(got.connect_password_enc) == "joinpw"
    assert (got.host, got.port) == ("h", 40000) and got.status is Status.LIVE
    assert got.feed_mode == "custom:chat,items|progression"
    assert got.closed is True and got.slot_name == "Link"

    # reset_live_status demotes LIVE → DISCONNECTED
    await store.reset_live_status()
    assert (await store.get(T1)).status is Status.DISCONNECTED

    # upsert overwrites, list contains it, delete removes
    ids = {b.thread_id for b in await store.all()}
    assert T1 in ids
    assert await store.delete(T1) is True
    assert await store.get(T1) is None
    assert await store.delete(T1) is False
    print("store CRUD + setters OK")


async def test_settings(store: BindingStore) -> None:
    await _cleanup(store)
    assert await store.get_privileged_role_ids(G) is None
    await store.set_privileged_role_ids(G, {11, 22})
    await store.set_guild_admin_ids(G, {7})
    assert await store.get_privileged_role_ids(G) == {11, 22}
    assert await store.get_guild_admin_ids(G) == {7}
    assert G in await store.get_all_privileged_role_ids()
    assert (await store.get_all_guild_admin_ids())[G] == {7}
    await _cleanup(store)
    print("per-guild settings OK")


async def _fake_ap(ws):
    try:
        await ws.send(json.dumps([{"cmd": "RoomInfo", "games": [], "tags": []}]))
        json.loads(await ws.recv())
        await ws.send(json.dumps([{"cmd": "Connected", "slot": 0, "players": []}]))
        async for raw in ws:
            p = json.loads(raw)[0]
            if p.get("cmd") != "Say":
                continue
            t = p["text"]
            if t.startswith("!admin login"):
                await ws.send(json.dumps([{"cmd": "PrintJSON", "data": [{"text": "ok"}]}]))
            elif t == "!admin /players":
                await ws.send(json.dumps([{"cmd": "PrintJSON",
                                           "data": [{"text": "Players (1): Zelda"}]}]))
    except Exception:
        pass


async def _wait(pred, to=6.0):
    loop = asyncio.get_event_loop()
    end = loop.time() + to
    while loop.time() < end:
        if pred():
            return True
        await asyncio.sleep(0.05)
    return False


async def test_supervisor(store: BindingStore) -> None:
    await _cleanup(store)
    box = SecretBox(Fernet.generate_key().decode())
    await store.upsert(Binding(thread_id=T2, guild_id=G, source=Source.MANUAL, slot_name="Bot",
                               host="localhost", port=PORT_A,
                               server_password_enc=box.encrypt("pw")))
    resolver = Resolver(lobby=None, secrets=box)
    sup = Supervisor(store=store, resolver=resolver, feed_sink=lambda tid, t: None)

    server_a = await websockets.serve(_fake_ap, "localhost", PORT_A)
    sup.start(T2)
    assert await _wait(lambda: sup.is_live(T2)), "should reach LIVE"
    # server drop -> dormant, no auto-reconnect
    server_a.close()
    await server_a.wait_closed()
    assert await _wait(lambda: not sup.is_live(T2))
    await asyncio.sleep(1.0)
    assert not sup.is_live(T2), "must stay dormant"
    # on-demand reconnect re-resolves the (new) port
    server_b = await websockets.serve(_fake_ap, "localhost", PORT_B)
    await store.set_host_port(T2, "localhost", PORT_B)
    out = await sup.run_admin(T2, "/players")
    assert "Zelda" in out and sup.is_live(T2)
    # close -> disconnect + refuse reconnect; open -> reconnect again
    await store.set_closed(T2, True)
    await sup.stop(T2)
    try:
        await sup.run_admin(T2, "/players")
        raise AssertionError("closed room should refuse admin")
    except Exception as e:
        assert type(e).__name__ == "NotLiveError"
    assert not sup.is_live(T2)
    await store.set_closed(T2, False)
    out = await sup.run_admin(T2, "/players")
    assert "Zelda" in out and sup.is_live(T2)

    await sup.shutdown()
    server_b.close()
    await server_b.wait_closed()
    await resolver.close()
    await _cleanup(store)
    print("supervisor lazy-reconnect + close/open OK")


async def main() -> None:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        raise SystemExit("set DATABASE_URL to a (test) Postgres, e.g. postgresql://u:p@host/db")
    store = BindingStore(dsn)
    await store.connect(retries=3, delay=1.0)
    try:
        await test_store(store)
        await test_settings(store)
        await test_supervisor(store)
    finally:
        await store.close()
    print("\nALL POSTGRES VERIFICATIONS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
