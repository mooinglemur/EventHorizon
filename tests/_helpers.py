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
    port: int, *, players_reply: str = "Players (1): Zelda", login_reply: str = "ok"
):
    """Minimal MultiServer: greets, accepts any Connect, answers admin login/players.

    Yields a dict capturing what it received (``connect`` packet, ``login`` text). Pass
    ``login_reply="Password incorrect"`` for a room that refuses the admin password.
    """
    captured: dict = {}

    async def handler(ws):
        try:
            await ws.send(json.dumps([{"cmd": "RoomInfo", "games": [], "tags": []}]))
            captured["connect"] = json.loads(await ws.recv())[0]
            await ws.send(json.dumps([{"cmd": "Connected", "slot": 0, "players": []}]))
            async for raw in ws:
                pkt = json.loads(raw)[0]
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
