"""Polls the ionium lobby for open rooms and detects, per guild, which rooms start or stop
matching that guild's watched hashtags.

This is the discovery half of Phase 2: it turns the lobby's open-room listing into a stream of
per-guild ``WatchEvent``s (``entered`` / ``updated`` / ``left``) and hands them to a callback, which
in ``bot.py`` creates and maintains the forum thread. The watcher only deals in hashtags - which
channel a given hashtag routes to is the caller's business (see ``WatchRule``).

Design notes:
- The unit that matters is a *room crossing a guild's watch threshold*: it now matches at least one
  of that guild's watched tags, or it no longer does. That single signal cleanly covers "new open
  room with the tag", "existing room that gained the tag", "room that lost the tag", "room closed",
  and "guild just (un)watched a tag" - because state is keyed on the match, not the cause.
- The diff is a pure function (``diff_rooms``) so it is unit-testable without any network or asyncio.
- State is in-memory only. On (re)start the previous-match sets are empty, so the first poll emits
  ``entered`` for every currently-matching room - an intentional reconcile so downstream can catch up
  on rooms that opened while the bot was down. Downstream must therefore be idempotent (dedupe on the
  room UUID / an existing binding).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from .lobby_api import LobbyApiError, LobbyClient, LobbyOpenRoom

log = logging.getLogger(__name__)

# What a guild watches (guild_id -> set of normalized hashtags) and the callback we notify.
WatchedProvider = Callable[[], dict[int, set[str]]]
# Returning False from an ``entered`` handler *defers* that room: it is not recorded as matched, so
# the next poll emits ``entered`` again. That's how "the organizer isn't in the guild yet" retries.
EventSink = Callable[["WatchEvent"], Awaitable["bool | None"]]


@dataclass(frozen=True)
class WatchEvent:
    """A room changed relative to a guild's watch on this poll.

    ``kind``:
      - ``"entered"`` - now matches ≥1 watched tag (new room, gained a tag, or newly watched).
      - ``"updated"`` - still matching, but a lifecycle field changed (close time or locked state).
      - ``"left"``    - no longer matches (lost a tag, room closed, or guild stopped watching).
    ``room`` is the current room data, or the last-known data if it closed/vanished. ``matched`` is
    the watched tags involved. ``reason`` is a short human explanation for logging.
    """

    guild_id: int
    kind: str  # "entered" | "updated" | "left"
    room_id: str
    room: LobbyOpenRoom | None
    matched: frozenset[str]
    reason: str


def _fmt_tags(tags: frozenset[str]) -> str:
    return ", ".join(f"#{t}" for t in sorted(tags))


def _lifecycle_change(prev: LobbyOpenRoom, curr: LobbyOpenRoom) -> str | None:
    """Describe a change worth re-rendering the thread post (and re-checking tags) for.

    Covers content as well as lifecycle: a description edit can change which forum tags the room
    earns, and adding the archipelago.gg link is the signal to announce the room.
    """
    changes = []
    if prev.close_date != curr.close_date:
        changes.append("closing time")
    if prev.locked != curr.locked:
        changes.append("locked" if curr.locked else "unlocked")
    if prev.name != curr.name:
        changes.append("name")
    if prev.description != curr.description:
        changes.append("description")
    if prev.hashtags != curr.hashtags:
        changes.append("hashtags")
    if prev.room_url != curr.room_url:
        changes.append("room url")
    return ", ".join(changes) if changes else None


def diff_rooms(
    prev_rooms: dict[str, LobbyOpenRoom],
    curr_rooms: dict[str, LobbyOpenRoom],
    watched_by_guild: dict[int, set[str]],
    prev_matched: dict[int, set[str]],
) -> tuple[list[WatchEvent], dict[int, set[str]]]:
    """Compute per-guild ``entered``/``left`` events for one poll.

    Pure: given the previous and current open-room maps (keyed by room UUID), each guild's watched
    tags, and the room ids each guild matched last poll, return the events plus the new per-guild
    matched-id sets to carry forward. Guilds with an empty watch set produce no events (and are
    dropped from the carried state).
    """
    events: list[WatchEvent] = []
    new_matched: dict[int, set[str]] = {}

    for guild_id in set(watched_by_guild) | set(prev_matched):
        watched = watched_by_guild.get(guild_id) or set()
        prev_ids = prev_matched.get(guild_id, set())

        curr_ids = {
            room_id
            for room_id, room in curr_rooms.items()
            if room.hashtags & watched
        }
        if curr_ids:
            new_matched[guild_id] = curr_ids

        for room_id in curr_ids - prev_ids:
            room = curr_rooms[room_id]
            prev = prev_rooms.get(room_id)
            if prev is None:
                reason = "new open room"
            else:
                gained = (room.hashtags - prev.hashtags) & watched
                reason = f"gained {_fmt_tags(gained)}" if gained else "now watched"
            events.append(
                WatchEvent(
                    guild_id=guild_id,
                    kind="entered",
                    room_id=room_id,
                    room=room,
                    matched=frozenset(room.hashtags & watched),
                    reason=reason,
                )
            )

        for room_id in curr_ids & prev_ids:
            prev = prev_rooms.get(room_id)
            room = curr_rooms[room_id]
            change = _lifecycle_change(prev, room) if prev else None
            if change is None:
                continue
            events.append(
                WatchEvent(
                    guild_id=guild_id,
                    kind="updated",
                    room_id=room_id,
                    room=room,
                    matched=frozenset(room.hashtags & watched),
                    reason=change,
                )
            )

        for room_id in prev_ids - curr_ids:
            room = curr_rooms.get(room_id)
            prev = prev_rooms.get(room_id)
            prev_match = frozenset((prev.hashtags & watched) if prev else set())
            if room is None:
                reason = "room closed"
            else:
                lost = (prev.hashtags - room.hashtags) & watched if prev else set()
                reason = f"lost {_fmt_tags(frozenset(lost))}" if lost else "no longer watched"
            events.append(
                WatchEvent(
                    guild_id=guild_id,
                    kind="left",
                    room_id=room_id,
                    room=room or prev,
                    matched=prev_match,
                    reason=reason,
                )
            )

    return events, new_matched


class LobbyWatcher:
    """Background task: poll ``list_open_rooms`` every ``interval`` seconds and dispatch events."""

    def __init__(
        self,
        *,
        lobby: LobbyClient,
        watched_provider: WatchedProvider,
        on_event: EventSink | None = None,
        interval: float = 60.0,
    ) -> None:
        self._lobby = lobby
        self._watched = watched_provider
        self._on_event = on_event
        self._interval = interval
        self._task: asyncio.Task | None = None
        # Carried state across polls.
        self._rooms: dict[str, LobbyOpenRoom] = {}
        self._matched: dict[int, set[str]] = {}

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._run(), name="ap-lobby-watcher")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None

    async def _run(self) -> None:
        log.info("lobby watcher started (every %.0fs)", self._interval)
        while True:
            try:
                await self.poll_once()
            except LobbyApiError as exc:
                log.warning("lobby watcher poll failed: %s", exc)
            except Exception:  # never let the loop die on an unexpected error
                log.exception("lobby watcher poll raised")
            await asyncio.sleep(self._interval)

    async def poll_once(self) -> list[WatchEvent]:
        """Fetch open rooms, diff against the last poll, dispatch and return the events.

        Only runs the diff for guilds that watch at least one tag, so an all-empty config is a cheap
        fetch with no work. The carried room map is always refreshed so tag changes are seen.
        """
        rooms_list = await self._lobby.list_open_rooms()
        curr_rooms = {room.id: room for room in rooms_list}
        watched = {gid: tags for gid, tags in self._watched().items() if tags}

        events, new_matched = diff_rooms(self._rooms, curr_rooms, watched, self._matched)

        self._rooms = curr_rooms
        self._matched = new_matched

        for event in events:
            handled = await self._dispatch(event)
            if event.kind == "entered" and handled is False:
                # Deferred, not done: forget the match so the next poll offers it again.
                self._matched.get(event.guild_id, set()).discard(event.room_id)
        return events

    async def _dispatch(self, event: WatchEvent) -> "bool | None":
        if self._on_event is None:
            return None
        try:
            return await self._on_event(event)
        except Exception:
            log.exception("lobby watcher event handler failed for room %s", event.room_id)
            return None
