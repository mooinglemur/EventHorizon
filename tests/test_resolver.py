import pytest

from eventhorizon.archipelago.resolver import (
    NotYetLive,
    _scrape_host_port,
    extract_room_key,
)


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
