import httpx
import pytest

from eventhorizon.lobby_api import (
    LobbyApiError,
    LobbyClient,
    LobbyRoom,
    LobbyYaml,
    normalize_hashtag,
)


def _room(**kw):
    kw.setdefault("id", "u")
    kw.setdefault("name", "R")
    kw.setdefault("server_info", None)
    return LobbyRoom(**kw)


def test_suggest_prefers_binder_then_author_then_first():
    room = _room(author_id=1000, yamls=[LobbyYaml("Link", 1000), LobbyYaml("Samus", 2000)])
    assert room.suggest_slot_name() == "Link"  # room author's submission
    assert room.suggest_slot_name(prefer_discord_id=2000) == "Samus"  # binder's own
    assert room.suggest_slot_name(prefer_discord_id=999) == "Link"  # fallback to author


def test_suggest_none_when_no_yamls():
    assert _room(author_id=None, yamls=[]).suggest_slot_name() is None


def test_normalize_hashtag():
    assert normalize_hashtag("#MCLabSync") == "mclabsync"
    assert normalize_hashtag("  weekly ") == "weekly"
    assert normalize_hashtag("##Double") == "double"
    assert normalize_hashtag("# ") == ""


def _client_with(handler) -> LobbyClient:
    """A LobbyClient whose HTTP layer is a MockTransport (no network, redirects not followed)."""
    client = LobbyClient("https://lobby.test", "key")
    client._http = httpx.AsyncClient(
        base_url="https://lobby.test", transport=httpx.MockTransport(handler)
    )
    return client


async def test_list_open_rooms_parses_and_normalizes():
    def handler(request):
        assert request.url.path == "/api/rooms"
        assert request.headers.get("X-Api-Key") in (None, "key")  # header set on real client
        return httpx.Response(
            200,
            json={
                "rooms": [
                    {
                        "id": "u1",
                        "name": "Big Sync",
                        "description": "join #MCLabSync",
                        "close_date": "2026-07-12T04:59:00",
                        "locked": False,
                        "author_id": 42,
                        "hashtags": ["MCLabSync"],
                    },
                    {"not": "a room"},  # skipped: no id
                ]
            },
        )

    client = _client_with(handler)
    rooms = await client.list_open_rooms()
    await client.close()
    assert len(rooms) == 1
    room = rooms[0]
    assert room.id == "u1" and room.author_id == 42 and room.locked is False
    assert room.hashtags == frozenset({"mclabsync"})  # re-normalized defensively
    # ISO string tolerated and coerced to epoch (2026-07-12T04:59:00 UTC).
    assert room.close_date == 1783832340


async def test_close_date_accepts_epoch_int_and_ignores_bad():
    from eventhorizon.lobby_api import _coerce_epoch

    assert _coerce_epoch(1783832340) == 1783832340
    assert _coerce_epoch("2026-07-12T04:59:00") == 1783832340
    assert _coerce_epoch(None) is None
    assert _coerce_epoch("not-a-date") is None
    assert _coerce_epoch(True) is None  # bool is not a timestamp


async def test_list_open_rooms_rejects_non_200():
    # A missing/bad key redirects to login (303) rather than returning JSON.
    client = _client_with(lambda request: httpx.Response(303, headers={"location": "/login"}))
    with pytest.raises(LobbyApiError):
        await client.list_open_rooms()
    await client.close()
