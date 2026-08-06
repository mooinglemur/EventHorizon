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


def test_extract_ap_room_url_is_host_qualified():
    from eventhorizon.lobby_api import extract_ap_room_url

    assert extract_ap_room_url("play here: https://archipelago.gg/room/aB3-x9 now") == (
        "https://archipelago.gg/room/aB3-x9"
    )
    assert extract_ap_room_url("http://www.archipelago.gg/room/k1") == (
        "http://www.archipelago.gg/room/k1"
    )
    # The lobby's own room pages are /room/<uuid> too - they must not be mistaken for the AP room.
    assert extract_ap_room_url("https://ap-lobby.ionium.us/room/a8a5a548-6184") is None
    assert extract_ap_room_url("no link here") is None
    assert extract_ap_room_url(None) is None


async def test_room_url_prefers_the_api_field_then_the_description():
    def handler(request):
        return httpx.Response(200, json={"rooms": [
            # The lobby's dedicated Room URL field, once it serializes it.
            {"id": "u1", "name": "A", "description": "https://archipelago.gg/room/from-desc",
             "close_date": 1, "locked": False, "author_id": 1, "hashtags": [],
             "room_url": "https://archipelago.gg/room/from-field"},
            # Until then, a link pasted into the description is used.
            {"id": "u2", "name": "B", "description": "up at https://archipelago.gg/room/pasted",
             "close_date": 1, "locked": False, "author_id": 1, "hashtags": []},
            # An empty field is not a URL.
            {"id": "u3", "name": "C", "description": "no link", "close_date": 1,
             "locked": False, "author_id": 1, "hashtags": [], "room_url": ""},
        ]})

    client = _client_with(handler)
    rooms = {r.id: r for r in await client.list_open_rooms()}
    await client.close()
    assert rooms["u1"].room_url == "https://archipelago.gg/room/from-field"
    assert rooms["u2"].room_url == "https://archipelago.gg/room/pasted"
    assert rooms["u3"].room_url is None


async def test_closed_within_is_sent_to_the_lobby():
    seen = {}

    def handler(request):
        seen["query"] = dict(request.url.params)
        return httpx.Response(200, json={"rooms": []})

    client = _client_with(handler)
    await client.list_open_rooms(closed_within=86400)
    assert seen["query"] == {"closed_within": "86400"}
    # Omitted entirely when zero, so the endpoint keeps its plain open-rooms meaning.
    await client.list_open_rooms()
    assert seen["query"] == {}
    await client.close()


async def test_get_room_returns_only_what_it_is_used_for():
    """Room *tracking* goes through the listing; this endpoint answers host/port and slots."""
    def handler(request):
        assert request.url.path == "/api/room/u1"
        return httpx.Response(200, json={
            "id": "u1", "name": "Big Sync", "author_id": 42,
            "server_info": {"host": "h", "port": 1},
            "yamls": [{"player_name": "Zelda", "owner_id": 42}],
        })

    client = _client_with(handler)
    room = await client.get_room("u1")
    await client.close()
    assert room.server_info.host == "h" and room.server_info.port == 1
    assert room.suggest_slot_name() == "Zelda"


async def test_get_room_carries_the_archipelago_url():
    """The only route to a host/port for an archipelago.gg room - the lobby hosts none itself."""
    url = "https://archipelago.gg/room/abc"
    def handler(request):
        return httpx.Response(200, json={"id": "u1", "name": "Big Sync", "room_url": url})

    client = _client_with(handler)
    room = await client.get_room("u1")
    await client.close()
    assert room.room_url == url
    assert room.server_info is None


async def test_get_room_without_a_url_reports_none_not_empty():
    # The lobby omits room_url entirely when unset, and serializes "" in some shapes; both mean
    # "no URL", and the resolver tests `if not room_url`.
    def handler(request):
        return httpx.Response(200, json={"id": "u1", "name": "Big Sync", "room_url": ""})

    client = _client_with(handler)
    room = await client.get_room("u1")
    await client.close()
    assert room.room_url is None
