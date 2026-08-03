from eventhorizon.lobby_api import LobbyOpenRoom
from eventhorizon.lobby_watcher import LobbyWatcher, diff_rooms


def _room(room_id, *tags, name="R", close_date=None, locked=False):
    return LobbyOpenRoom(
        id=room_id,
        name=name,
        description=None,
        close_date=close_date,
        locked=locked,
        author_id=None,
        hashtags=frozenset(tags),
    )


def _by_id(*rooms):
    return {r.id: r for r in rooms}


def test_first_poll_emits_entered_for_current_matches():
    curr = _by_id(_room("a", "mclabsync"), _room("b", "other"))
    events, matched = diff_rooms({}, curr, {100: {"mclabsync"}}, {})
    assert matched == {100: {"a"}}
    assert len(events) == 1
    ev = events[0]
    assert (ev.guild_id, ev.kind, ev.room_id) == (100, "entered", "a")
    assert ev.matched == frozenset({"mclabsync"})
    assert ev.reason == "new open room"


def test_new_room_appearing_next_poll():
    prev = _by_id(_room("a", "mclabsync"))
    curr = _by_id(_room("a", "mclabsync"), _room("b", "mclabsync"))
    events, matched = diff_rooms(prev, curr, {100: {"mclabsync"}}, {100: {"a"}})
    assert matched == {100: {"a", "b"}}
    assert [(e.kind, e.room_id, e.reason) for e in events] == [("entered", "b", "new open room")]


def test_existing_room_gains_watched_tag():
    prev = _by_id(_room("a", "other"))
    curr = _by_id(_room("a", "other", "mclabsync"))
    events, matched = diff_rooms(prev, curr, {100: {"mclabsync"}}, {})
    assert matched == {100: {"a"}}
    assert [(e.kind, e.reason) for e in events] == [("entered", "gained #mclabsync")]


def test_room_loses_watched_tag():
    prev = _by_id(_room("a", "mclabsync", "other"))
    curr = _by_id(_room("a", "other"))
    events, matched = diff_rooms(prev, curr, {100: {"mclabsync"}}, {100: {"a"}})
    assert matched == {}  # no longer matching, drops from carried state
    assert [(e.kind, e.reason) for e in events] == [("left", "lost #mclabsync")]
    assert events[0].room is not None  # still open, carries current data


def test_room_closes_while_matching():
    prev = _by_id(_room("a", "mclabsync"))
    curr = {}  # room fell off the open list
    events, matched = diff_rooms(prev, curr, {100: {"mclabsync"}}, {100: {"a"}})
    assert matched == {}
    assert [(e.kind, e.reason) for e in events] == [("left", "room closed")]
    assert events[0].room is not None  # last-known data preserved


def test_guild_starts_watching_already_open_room():
    # Room was already open and unmatched last poll (guild watched nothing); now it watches the tag.
    rooms = _by_id(_room("a", "mclabsync"))
    events, matched = diff_rooms(rooms, rooms, {100: {"mclabsync"}}, {})
    assert matched == {100: {"a"}}
    assert [(e.kind, e.reason) for e in events] == [("entered", "now watched")]


def test_guild_unwatches_everything_emits_left():
    prev = _by_id(_room("a", "mclabsync"))
    # Guild removed all watched tags -> empty set is filtered out by the caller, so it's absent here.
    events, matched = diff_rooms(prev, prev, {}, {100: {"a"}})
    assert matched == {}
    assert [(e.kind, e.reason) for e in events] == [("left", "no longer watched")]


def test_closing_time_change_emits_updated():
    prev = _by_id(_room("a", "mclabsync", close_date=100))
    curr = _by_id(_room("a", "mclabsync", close_date=200))
    events, matched = diff_rooms(prev, curr, {100: {"mclabsync"}}, {100: {"a"}})
    assert matched == {100: {"a"}}  # still matching
    assert [(e.kind, e.reason) for e in events] == [("updated", "closing time")]


def test_locked_change_emits_updated():
    prev = _by_id(_room("a", "mclabsync", locked=False))
    curr = _by_id(_room("a", "mclabsync", locked=True))
    events, _ = diff_rooms(prev, curr, {100: {"mclabsync"}}, {100: {"a"}})
    assert [(e.kind, e.reason) for e in events] == [("updated", "locked")]


def test_no_lifecycle_change_no_updated():
    room = _room("a", "mclabsync", close_date=100)
    events, _ = diff_rooms(_by_id(room), _by_id(room), {100: {"mclabsync"}}, {100: {"a"}})
    assert events == []


def test_no_watchers_no_events():
    curr = _by_id(_room("a", "mclabsync"))
    events, matched = diff_rooms({}, curr, {}, {})
    assert events == [] and matched == {}


def test_per_guild_isolation():
    curr = _by_id(_room("a", "red"), _room("b", "blue"))
    events, matched = diff_rooms({}, curr, {100: {"red"}, 200: {"blue"}}, {})
    assert matched == {100: {"a"}, 200: {"b"}}
    assert {(e.guild_id, e.room_id) for e in events} == {(100, "a"), (200, "b")}


class _FakeLobby:
    def __init__(self, rooms):
        self._rooms = rooms
        self.calls = 0

    async def list_open_rooms(self):
        self.calls += 1
        return self._rooms


async def test_poll_once_dispatches_and_carries_state():
    lobby = _FakeLobby([_room("a", "mclabsync")])
    seen = []

    async def collect(ev):
        seen.append(ev)

    watcher = LobbyWatcher(
        lobby=lobby,
        watched_provider=lambda: {100: {"mclabsync"}},
        on_event=collect,
        interval=0,
    )
    events = await watcher.poll_once()
    assert [e.kind for e in events] == ["entered"]
    assert [e.kind for e in seen] == ["entered"]
    # Second poll with the same rooms yields no new events (state carried).
    assert await watcher.poll_once() == []


async def test_a_deferred_entered_is_offered_again_next_poll():
    """A handler returning False (e.g. the room's creator isn't in the guild) must not consume
    the event - otherwise the room is never retried once they join."""
    lobby = _FakeLobby([_room("a", "mclabsync")])
    accept = False

    async def handler(ev):
        return accept

    watcher = LobbyWatcher(
        lobby=lobby,
        watched_provider=lambda: {100: {"mclabsync"}},
        on_event=handler,
        interval=0,
    )
    assert [e.kind for e in await watcher.poll_once()] == ["entered"]
    assert [e.kind for e in await watcher.poll_once()] == ["entered"]  # still offered
    accept = True
    assert [e.kind for e in await watcher.poll_once()] == ["entered"]  # taken this time
    assert await watcher.poll_once() == []                             # and now consumed


async def test_a_handled_entered_is_consumed():
    lobby = _FakeLobby([_room("a", "mclabsync")])

    async def handler(ev):
        return None  # handlers that don't opt in are treated as done

    watcher = LobbyWatcher(
        lobby=lobby, watched_provider=lambda: {100: {"mclabsync"}}, on_event=handler, interval=0
    )
    assert len(await watcher.poll_once()) == 1
    assert await watcher.poll_once() == []


def test_content_edits_emit_updated():
    # A description edit can change which forum tags a room earns, and adding the ap.gg link is
    # the signal to announce the room - both must reach the handler.
    prev = _by_id(_room("a", "mclabsync", name="Old"))
    for curr in (
        _by_id(_room("a", "mclabsync", name="New")),
        _by_id(LobbyOpenRoom(id="a", name="Old", description="now with #race",
                             close_date=None, locked=False, author_id=None,
                             hashtags=frozenset({"mclabsync"}))),
        _by_id(LobbyOpenRoom(id="a", name="Old", description=None, close_date=None,
                             locked=False, author_id=None, hashtags=frozenset({"mclabsync"}),
                             room_url="https://archipelago.gg/room/abc")),
    ):
        events, _ = diff_rooms(prev, curr, {100: {"mclabsync"}}, {100: {"a"}})
        assert [e.kind for e in events] == ["updated"], curr
