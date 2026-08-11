"""Shared test helpers: an ephemeral port and a fake Archipelago MultiServer."""

from __future__ import annotations

import contextlib
import json
import logging
import socket

import websockets

logging.getLogger("websockets").setLevel(logging.CRITICAL)


def free_port() -> int:
    s = socket.socket()
    s.bind(("localhost", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@contextlib.asynccontextmanager
async def fake_ap_server(
    port: int,
    *,
    players_reply: str = "Players (1): Zelda",
    login_reply: str = "ok",
    checksums: dict | None = None,
    players: list | None = None,
    slot_info: dict | None = None,
    data_package: dict | None = None,
    close_on_data_package: bool = False,
):
    """Minimal MultiServer: greets, accepts any Connect, answers admin login/players.

    Yields a dict capturing what it received (``connect`` packet, ``login`` text, and the list of
    ``data_package_requests`` - the games asked for, so a test can prove a cached game wasn't
    refetched). Pass ``login_reply="Password incorrect"`` for a room that refuses the admin
    password, and ``checksums``/``players``/``slot_info``/``data_package`` to give the room some
    games and people. ``close_on_data_package`` hangs up on the first GetDataPackage, the way a
    server does when its reply is too big for a frame.
    """
    captured: dict = {"data_package_requests": []}
    room_info = {"cmd": "RoomInfo", "games": [], "tags": []}
    if checksums:
        room_info["datapackage_checksums"] = checksums
    connected = {"cmd": "Connected", "slot": 0, "players": players or []}
    if slot_info:
        connected["slot_info"] = slot_info

    async def handler(ws):
        try:
            await ws.send(json.dumps([room_info]))
            captured["connect"] = json.loads(await ws.recv())[0]
            await ws.send(json.dumps([connected]))
            async for raw in ws:
                pkt = json.loads(raw)[0]
                if pkt.get("cmd") == "GetDataPackage":
                    wanted = pkt.get("games") or []
                    captured["data_package_requests"].append(list(wanted))
                    if close_on_data_package:
                        # What a real server's transport does with an over-size reply: code 1009,
                        # and the connection is gone rather than the request merely failing.
                        await ws.close(code=1009, reason="message too big")
                        return
                    games = {g: (data_package or {}).get(g, {}) for g in wanted}
                    await ws.send(json.dumps([{"cmd": "DataPackage", "data": {"games": games}}]))
                    continue
                if pkt.get("cmd") != "Say":
                    continue
                text = pkt["text"]
                if text.startswith("!admin login"):
                    captured["login"] = text
                    await ws.send(
                        json.dumps([{"cmd": "PrintJSON", "data": [{"text": login_reply}]}])
                    )
                elif text == "!admin /players":
                    await ws.send(json.dumps(
                        [{"cmd": "PrintJSON", "data": [{"text": players_reply}]}]))
        except Exception:
            pass

    server = await websockets.serve(handler, "localhost", port)
    try:
        yield captured
    finally:
        server.close()
        await server.wait_closed()
