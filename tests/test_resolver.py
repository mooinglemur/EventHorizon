from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from cryptography.fernet import Fernet

from eventhorizon.archipelago.resolver import (
    NotYetLive,
    ResolveError,
    Resolver,
    _scrape_host_port,
    extract_room_key,
    normalize_room_url,
)
from eventhorizon.crypto import SecretBox
from eventhorizon.db import Binding, Source
from eventhorizon.lobby_api import LobbyApiError, LobbyRoom, ServerInfo

PAGE = "connect at archipelago.gg:38281 now"
AP_URL = "https://archipelago.gg/room/abc"


def test_scrape_explicit_hostport():
    assert _scrape_host_port(
        "connect at archipelago.gg:38281 now", "https://archipelago.gg/room/x"
    ) == ("archipelago.gg", 38281)


def test_scrape_labelled_port_uses_url_host():
    host, port = _scrape_host_port("Server is on port 51234.", "https://archipelago.gg/room/abc")
    assert (host, port) == ("archipelago.gg", 51234)


def test_scrape_no_port_yet_raises():
    with pytest.raises(NotYetLive):
        _scrape_host_port("<html>signup open, no server yet</html>",
                          "https://archipelago.gg/room/x")


def test_extract_room_key():
    assert extract_room_key("https://archipelago.gg/room/AbC-123") == "AbC-123"
    assert extract_room_key("https://example.com/nope") is None


def test_a_link_pasted_the_way_a_browser_shows_it_gets_its_scheme_back():
    assert normalize_room_url("archipelago.gg/room/abc") == "https://archipelago.gg/room/abc"
    assert normalize_room_url("  www.archipelago.gg/room/abc  ") == (
        "https://www.archipelago.gg/room/abc"
    )
    assert normalize_room_url("<https://archipelago.gg/room/abc>") == (
        "https://archipelago.gg/room/abc"
    )
    assert normalize_room_url("myhost.example:8080/room/abc") == (
        "https://myhost.example:8080/room/abc"
    )


def test_an_existing_scheme_is_left_alone():
    assert normalize_room_url("http://archipelago.gg/room/abc") == "http://archipelago.gg/room/abc"
    assert normalize_room_url(AP_URL) == AP_URL


def test_what_is_not_a_room_link_is_still_refused():
    # The point of the path requirement: adding a scheme must not turn any old word into a URL.
    assert normalize_room_url("please bind the room") is None
    assert normalize_room_url("archipelago.gg") is None
    assert normalize_room_url("") is None
    # Scraping is an HTTP GET, so a websocket target could never have worked.
    assert normalize_room_url("ws://archipelago.gg:38281") is None


async def test_a_url_stored_without_its_scheme_still_resolves():
    """Bindings saved before the scheme was filled in shouldn't need re-binding by hand."""
    resolver = _resolver()
    resolved = await resolver.resolve(
        _binding(source=Source.URL, lobby_room_id=None, room_url="archipelago.gg/room/abc")
    )
    assert (resolved.host, resolved.port) == ("archipelago.gg", 38281)
    assert resolver.fetched == ["https://archipelago.gg/room/abc"]


# -- resolving a binding ----------------------------------------------


def _resolver(room=None, *, api_error=False, page=PAGE):
    """A Resolver with the lobby and the page fetch faked out.

    ``fetched`` on the returned resolver records every URL the scrape actually asked for, so a test
    can assert the page was *not* fetched when the lobby already answered.
    """
    lobby = MagicMock()
    lobby.get_room = AsyncMock(
        side_effect=LobbyApiError("boom") if api_error else None, return_value=room
    )
    resolver = Resolver(lobby, SecretBox(Fernet.generate_key().decode()))
    resolver.fetched = []

    async def _get(url):
        resolver.fetched.append(url)
        return httpx.Response(200, text=page, request=httpx.Request("GET", url))

    resolver._http = MagicMock(get=AsyncMock(side_effect=_get), aclose=AsyncMock())
    return resolver


def _lobby_room(**kw):
    kw.setdefault("id", "uuid-a")
    kw.setdefault("name", "Big Sync")
    kw.setdefault("server_info", None)
    return LobbyRoom(**kw)


def _binding(**kw):
    kw.setdefault("thread_id", 1)
    kw.setdefault("guild_id", 9)
    kw.setdefault("source", Source.LOBBY)
    kw.setdefault("lobby_room_id", "uuid-a")
    return Binding(**kw)


async def test_lobby_server_info_wins_without_fetching_the_page():
    # An ionium-hosted room answers from the lobby; there is no archipelago.gg page to read.
    resolver = _resolver(_lobby_room(server_info=ServerInfo(host="ionium.us", port=38281)))
    resolved = await resolver.resolve(_binding(room_url=AP_URL))
    assert (resolved.host, resolved.port) == ("ionium.us", 38281)
    assert resolver.fetched == []


async def test_lobby_falls_back_to_the_stored_room_url():
    # The normal case: an archipelago.gg room, whose URL the watcher stored on the binding.
    resolver = _resolver(_lobby_room())
    resolved = await resolver.resolve(_binding(room_url=AP_URL))
    assert (resolved.host, resolved.port) == ("archipelago.gg", 38281)
    assert resolver.fetched == [AP_URL]


async def test_lobby_uses_the_endpoints_room_url_when_the_binding_has_none():
    # `/ap lobby <uuid>` by hand: nothing stored the URL, so it comes from the room endpoint.
    resolver = _resolver(_lobby_room(room_url=AP_URL))
    resolved = await resolver.resolve(_binding())
    assert (resolved.host, resolved.port) == ("archipelago.gg", 38281)
    assert resolver.fetched == [AP_URL]


async def test_lobby_with_no_url_anywhere_stays_pending():
    # Signup is open and the room hasn't been generated - not an error, just not yet.
    resolver = _resolver(_lobby_room())
    with pytest.raises(NotYetLive):
        await resolver.resolve(_binding())
    assert resolver.fetched == []


async def test_lobby_room_url_present_but_page_has_no_port_yet_stays_pending():
    resolver = _resolver(_lobby_room(), page="<html>signup open, no server yet</html>")
    with pytest.raises(NotYetLive):
        await resolver.resolve(_binding(room_url=AP_URL))


async def test_a_lobby_api_failure_is_a_hard_error():
    # Distinct from NotYetLive: the binding may be fine, but we couldn't ask.
    resolver = _resolver(api_error=True)
    with pytest.raises(ResolveError):
        await resolver.resolve(_binding())


async def test_a_url_binding_scrapes_its_own_url():
    resolver = _resolver()
    resolved = await resolver.resolve(_binding(source=Source.URL, room_url=AP_URL))
    assert (resolved.host, resolved.port) == ("archipelago.gg", 38281)
    assert resolver.fetched == [AP_URL]


async def test_passwords_come_along_decrypted():
    box = SecretBox(Fernet.generate_key().decode())
    resolver = Resolver(MagicMock(), box)
    resolved = await resolver.resolve(_binding(
        source=Source.MANUAL, host="h", port=1,
        server_password_enc=box.encrypt("adminpw"), connect_password_enc=box.encrypt("joinpw"),
    ))
    assert resolved.admin_password == "adminpw" and resolved.connect_password == "joinpw"
