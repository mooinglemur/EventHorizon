"""Integration test for RoomClient against a fake Archipelago server (no database needed)."""

import asyncio
import contextlib
import json

import websockets

from eventhorizon.archipelago.client import AdminAuthError, RoomClient, RoomConnectError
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


# -- admin auth is optional --------------------------------------------


async def test_no_admin_password_still_joins_the_room():
    """The feed is worth having on its own; only !admin needs the password."""
    port = free_port()
    async with fake_ap_server(port) as captured:
        client = RoomClient(host="localhost", port=port, connect_password=None,
                            admin_password=None, slot_name="Bot", uuid="u")
        await client.connect_and_login()
        assert client.connected and not client.logged_in
        assert "no admin password" in client.admin_error
        assert captured["connect"]["name"] == "Bot"   # we really did join
        assert "login" not in captured, "must not send a login it hasn't got"
        await client.close()


async def test_a_rejected_admin_password_still_joins_the_room():
    port = free_port()
    async with fake_ap_server(port, login_reply="Password incorrect."):
        client = RoomClient(host="localhost", port=port, connect_password=None,
                            admin_password="wrong", slot_name="Bot", uuid="u")
        await client.connect_and_login()
        assert client.connected and not client.logged_in
        assert "rejected" in client.admin_error
        await client.close()


async def test_admin_without_a_login_says_why():
    port = free_port()
    async with fake_ap_server(port):
        client = RoomClient(host="localhost", port=port, connect_password=None,
                            admin_password=None, slot_name="Bot", uuid="u")
        await client.connect_and_login()
        try:
            await client.admin("/players")
        except AdminAuthError as exc:
            assert "no admin password" in str(exc)   # the reason, not a generic refusal
        else:
            raise AssertionError("admin must be refused without a login")
        await client.close()


async def test_a_successful_login_leaves_no_complaint():
    port = free_port()
    async with fake_ap_server(port):
        client = RoomClient(host="localhost", port=port, connect_password=None,
                            admin_password="adminpw", slot_name="Bot", uuid="u")
        await client.connect_and_login()
        assert client.connected and client.logged_in and client.admin_error is None
        await client.close()


async def test_a_late_password_logs_in_without_reconnecting():
    """`!admin login` is only a chat line, so the open session can be upgraded in place."""
    port = free_port()
    async with fake_ap_server(port) as captured:
        client = RoomClient(host="localhost", port=port, connect_password=None,
                            admin_password=None, slot_name="Bot", uuid="u")
        await client.connect_and_login()
        assert not client.logged_in
        loop = asyncio.create_task(client.run_forever())
        try:
            assert await client.login_admin("adminpw") is True
            assert client.logged_in and client.admin_error is None
            assert captured["login"] == "!admin login adminpw"
            # The same socket - and it still works for commands.
            assert "Zelda" in await client.admin("/players")
        finally:
            await client.close()
            loop.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await loop


async def test_a_late_password_that_is_wrong_is_reported():
    port = free_port()
    async with fake_ap_server(port, login_reply="Password incorrect."):
        client = RoomClient(host="localhost", port=port, connect_password=None,
                            admin_password=None, slot_name="Bot", uuid="u")
        await client.connect_and_login()
        loop = asyncio.create_task(client.run_forever())
        try:
            assert await client.login_admin("wrong") is False
            assert not client.logged_in and "rejected" in client.admin_error
        finally:
            await client.close()
            loop.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await loop


async def test_login_on_a_dead_connection_is_an_error():
    client = RoomClient(host="localhost", port=1, connect_password=None,
                        admin_password=None, slot_name="Bot", uuid="u")
    try:
        await client.login_admin("pw")
    except RoomConnectError:
        pass
    else:
        raise AssertionError("must not pretend to log in without a connection")
