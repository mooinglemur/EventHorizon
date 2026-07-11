from eventhorizon.bot import render_lobby_post
from eventhorizon.lobby_api import LobbyOpenRoom


def _room(**kw):
    kw.setdefault("id", "u")
    kw.setdefault("name", "Big Sync")
    kw.setdefault("description", None)
    kw.setdefault("close_date", 1783832340)
    kw.setdefault("locked", False)
    kw.setdefault("author_id", None)
    kw.setdefault("hashtags", frozenset({"mclabsync"}))
    return LobbyOpenRoom(**kw)


def test_open_post_uses_discord_timestamp():
    body = render_lobby_post(_room(), closed=False)
    assert "Big Sync" in body
    assert "`#mclabsync`" in body
    assert "<t:1783832340:R>" in body and "<t:1783832340:F>" in body
    assert "Closes" in body and "closed" not in body.lower()


def test_closed_post():
    body = render_lobby_post(_room(), closed=True)
    assert "closed" in body.lower()
    assert "Closed <t:1783832340:R>" in body


def test_no_close_date_omits_time():
    body = render_lobby_post(_room(close_date=None), closed=False)
    assert "<t:" not in body


def test_locked_note_only_when_open():
    assert "Submissions locked" in render_lobby_post(_room(locked=True), closed=False)
    assert "Submissions locked" not in render_lobby_post(_room(locked=True), closed=True)
