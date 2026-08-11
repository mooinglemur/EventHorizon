"""Integration test for RoomClient against a fake Archipelago server (no database needed)."""

import asyncio
import contextlib
import json

import websockets

from eventhorizon.archipelago.client import AdminAuthError, RoomClient, RoomConnectError
from eventhorizon.archipelago.datapackage import DataPackageStore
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


# -- room metadata and the data package --------------------------------

ROOM = {
    "checksums": {"OoT": "v1"},
    "players": [{"team": 0, "slot": 1, "name": "P1", "alias": "Zelda"},
                {"team": 0, "slot": 2, "name": "Link"}],
    "slot_info": {"1": {"game": "OoT"}, "2": {"game": "OoT"}},
    "data_package": {"OoT": {"item_name_to_id": {"Progressive Sword": 60022},
                             "location_name_to_id": {"Kokiri Chest": 67001}}},
}


def _client(port, store=None):
    return RoomClient(host="localhost", port=port, connect_password=None, admin_password=None,
                      slot_name="Bot", uuid="u", data_package=store)


async def test_the_handshake_learns_who_the_slots_are():
    port = free_port()
    async with fake_ap_server(port, **ROOM):
        client = _client(port)
        await client.connect_and_login()
        assert client.names.players == {1: "Zelda", 2: "Link"}
        assert client.names.slot_games == {1: "OoT", 2: "OoT"}
        await client.close()


async def test_the_data_package_is_fetched_and_resolves_a_feed_line():
    port = free_port()
    relayed = []

    async def relay(event):
        relayed.append(event.text)

    async with fake_ap_server(port, **ROOM) as captured:
        client = RoomClient(host="localhost", port=port, connect_password=None,
                            admin_password=None, slot_name="Bot", uuid="u", on_feed=relay)
        await client.connect_and_login()
        assert captured["data_package_requests"] == [["OoT"]]
        # A line that would otherwise read "1 sent 60022 to 2 (67001)".
        await client._dispatch({
            "cmd": "PrintJSON", "type": "Hint",
            "data": [{"type": "player_id", "text": "1"}, {"text": " sent "},
                     {"type": "item_id", "text": "60022", "player": 1}, {"text": " to "},
                     {"type": "player_id", "text": "2"}, {"text": " ("},
                     {"type": "location_id", "text": "67001", "player": 1}, {"text": ")"}],
        })
        assert relayed == ["Zelda sent Progressive Sword to Link (Kokiri Chest)"]
        await client.close()


async def test_a_cached_game_is_not_refetched():
    """The point of the shared store: fifty threads on one sync fetch each game once between them."""
    store = DataPackageStore()
    first, second = free_port(), free_port()
    async with fake_ap_server(first, **ROOM) as cap_a:
        client = _client(first, store)
        await client.connect_and_login()
        await client.close()
    assert cap_a["data_package_requests"] == [["OoT"]]

    async with fake_ap_server(second, **ROOM) as cap_b:
        client = _client(second, store)
        await client.connect_and_login()
        assert cap_b["data_package_requests"] == [], "already cached under that checksum"
        assert client.names.item_name(60022, 1) == "Progressive Sword"
        await client.close()


async def test_a_changed_checksum_is_refetched():
    store = DataPackageStore()
    first, second = free_port(), free_port()
    async with fake_ap_server(first, **ROOM):
        client = _client(first, store)
        await client.connect_and_login()
        await client.close()

    bumped = {**ROOM, "checksums": {"OoT": "v2"}}
    async with fake_ap_server(second, **bumped) as cap:
        client = _client(second, store)
        await client.connect_and_login()
        assert cap["data_package_requests"] == [["OoT"]], "a new checksum is a new game version"
        await client.close()


async def test_a_big_room_is_fetched_in_batches():
    """A 90-game room's single reply exceeded the frame limit live and the server closed on us."""
    port = free_port()
    games = [f"Game {i:02d}" for i in range(25)]
    checksums = {game: "v1" for game in games}
    package = {game: {"item_name_to_id": {f"Sword {i}": 100 + i}} for i, game in enumerate(games)}
    slot_info = {"1": {"game": games[0]}, "2": {"game": games[-1]}}

    async with fake_ap_server(port, checksums=checksums, data_package=package,
                              slot_info=slot_info) as captured:
        client = _client(port)
        await client.connect_and_login()
        requests = captured["data_package_requests"]
        assert [len(r) for r in requests] == [10, 10, 5]
        assert sorted(g for r in requests for g in r) == games, "every game asked for exactly once"
        # Every batch has to land, not just the one a single-request version would have got.
        assert client.names.item_name(100, 1) == "Sword 0"
        assert client.names.item_name(124, 2) == "Sword 24"
        await client.close()


async def test_losing_the_socket_mid_fetch_is_a_failed_connect():
    """Unlike a timeout, a hangup means there is no room left to report as connected."""
    port = free_port()
    async with fake_ap_server(port, checksums={"OoT": "v1"}, close_on_data_package=True):
        client = _client(port)
        try:
            await client.connect_and_login()
        except RoomConnectError as exc:
            assert "data package" in str(exc)
        else:
            raise AssertionError("a closed socket must not read as a connected room")
        assert not client.connected
        await client.close()


async def test_a_room_with_no_games_asks_for_nothing():
    port = free_port()
    async with fake_ap_server(port) as captured:
        client = _client(port)
        await client.connect_and_login()
        assert captured["data_package_requests"] == []
        await client.close()


async def test_the_room_is_joined_even_if_the_data_package_never_arrives():
    """Presentation, not function: raw ids beat refusing to follow the room at all."""
    port = free_port()
    # The server offers a game but returns nothing useful for it.
    async with fake_ap_server(port, checksums={"OoT": "v1"}, data_package={}):
        client = _client(port)
        await client.connect_and_login()
        assert client.connected
        assert client.names.item_name(60022, 1) is None
        await client.close()


async def test_admin_command_output_is_resolved_too():
    """Command replies carry the same id segments; capture shouldn't be the one path showing digits."""
    port = free_port()
    async with fake_ap_server(port, **ROOM):
        client = RoomClient(host="localhost", port=port, connect_password=None,
                            admin_password="adminpw", slot_name="Bot", uuid="u")
        await client.connect_and_login()
        loop = asyncio.create_task(client.run_forever())
        try:
            client._capture = []
            await client._dispatch({
                "cmd": "PrintJSON", "type": "AdminCommandResult",
                "data": [{"type": "item_id", "text": "60022", "player": 1},
                         {"text": " -> "}, {"type": "player_id", "text": "2"}],
            })
            assert client._capture == ["Progressive Sword -> Link"]
        finally:
            await client.close()
            loop.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await loop
