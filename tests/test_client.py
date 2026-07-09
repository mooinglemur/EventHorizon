"""Integration test for RoomClient against a fake Archipelago server (no database needed)."""

import asyncio
import contextlib
import json

import websockets

from eventhorizon.archipelago.client import RoomClient

from tests._helpers import fake_ap_server, free_port


async def test_connect_login_admin_and_two_passwords():
    port = free_port()
    async with fake_ap_server(port) as captured:
        client = RoomClient(host="localhost", port=port, connect_password="joinpw",
                            admin_password="adminpw", slot_name="Bot", uuid="u")
        await client.connect_and_login()
        assert client.logged_in
        # The two passwords must be used in their distinct places.
        assert captured["connect"]["password"] == "joinpw"
        assert captured["login"] == "!admin login adminpw"

        loop = asyncio.create_task(client.run_forever())
        out = await client.admin("/players")
        assert "Players (1): Zelda" in out
        await client.close()
        loop.cancel()
        try:
            await loop
        except asyncio.CancelledError:
            pass


async def test_feed_relay_on_idle_event():
    """An unsolicited PrintJSON after the login window is relayed via on_feed."""
    port = free_port()
    feed = []

    async def relay(event):
        feed.append(event.text)

    # Custom server that emits a feed event well after the ~1.5s login-capture window.
    async def handler(ws):
        try:
            await ws.send(json.dumps([{"cmd": "RoomInfo", "games": [], "tags": []}]))
            json.loads(await ws.recv())
            await ws.send(json.dumps([{"cmd": "Connected", "slot": 0, "players": []}]))
            async for raw in ws:
                pkt = json.loads(raw)[0]
                if pkt.get("cmd") == "Say" and pkt["text"].startswith("!admin login"):
                    await ws.send(json.dumps([{"cmd": "PrintJSON", "data": [{"text": "ok"}]}]))
                    asyncio.create_task(_later(ws))
        except Exception:
            pass

    async def _later(ws):
        await asyncio.sleep(1.6)
        with contextlib.suppress(Exception):
            await ws.send(json.dumps(
                [{"cmd": "PrintJSON", "data": [{"text": "Player1 found their Sword"}]}]))

    server = await websockets.serve(handler, "localhost", port)
    try:
        client = RoomClient(host="localhost", port=port, connect_password=None,
                            admin_password="pw", slot_name="Bot", uuid="u", on_feed=relay)
        await client.connect_and_login()
        loop = asyncio.create_task(client.run_forever())
        await asyncio.sleep(0.6)  # idle window: feed event (login+1.6s) lands here
        assert any("Sword" in t for t in feed), feed
        await client.close()
        loop.cancel()
        try:
            await loop
        except asyncio.CancelledError:
            pass
    finally:
        server.close()
        await server.wait_closed()
