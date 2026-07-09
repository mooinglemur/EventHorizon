from eventhorizon.lobby_api import LobbyRoom, LobbyYaml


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
