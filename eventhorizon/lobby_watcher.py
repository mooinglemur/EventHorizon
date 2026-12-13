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
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from .lobby_api import LobbyApiError, LobbyClient, LobbyOpenRoom

log = logging.getLogger(__name__)

# What a guild watches (guild_id -> set of normalized hashtags) and the callback we notify.
WatchedProvider = Callable[[], dict[int, set[str]]]
# Returning False from an ``entered`` handler *defers* that room: it is not recorded as matched, so
# the next poll emits ``entered`` again. That's how "the organizer isn't in the guild yet" retries.
EventSink = Callable[["WatchEvent"], Awaitable["bool | None"]]

# How far past its close date a room stays in the listing (``?closed_within=``). Generation - and
# so the archipelago.gg URL - happens after close, and a room may be regenerated shortly after, so
# the bot keeps watching for a day before letting go. The lobby clamps this server-side.
CLOSED_WINDOW_SECONDS = 24 * 60 * 60


def is_closed(room: LobbyOpenRoom, now: int) -> bool:
    """Whether a room's signup window has passed.

    Closure is a property of the room's own close date, not of it vanishing from the listing - the
    listing keeps recently-closed rooms for ``CLOSED_WINDOW_SECONDS``. Reading it this way keeps
    "closed" distinct from "deleted" and from "aged out of the window", which absence conflates.
    """
    return room.close_date is not None and room.close_date <= now


@dataclass(frozen=True)
class WatchEvent:
    """A room changed relative to a guild's watch on this poll.

    ``kind``:
      - ``"entered"`` - now matches ≥1 watched tag (new room, gained a tag, or newly watched).
      - ``"updated"`` - still matching, but something worth re-rendering changed (including the
        room crossing its close date).
      - ``"left"``    - no longer matches (lost a tag, aged out of the window, or unwatched).
    ``room`` is the current room data, or the last-known data if it vanished. ``matched`` is the
    watched tags involved. ``closed`` is the room's state *now*. ``reason`` explains it for logs.
    """

    guild_id: int
    kind: str  # "entered" | "updated" | "left"
    room_id: str
    room: LobbyOpenRoom | None
    matched: frozenset[str]
    reason: str
    closed: bool = False


def _fmt_tags(tags: frozenset[str]) -> str:
    return ", ".join(f"#{t}" for t in sorted(tags))


def _lifecycle_change(
    prev: LobbyOpenRoom, curr: LobbyOpenRoom, *, prev_now: int, now: int
) -> str | None:
    """Describe a change worth re-rendering the thread post (and re-checking tags) for.

    Covers content as well as lifecycle: a description edit can change which forum tags the room
    earns, and adding the archipelago.gg link is the signal to announce the room. Crossing the
    close date counts too - no *field* changes at that moment, only the clock, which is why both
    poll times are needed to spot the transition.
    """
    changes = []
    if is_closed(prev, prev_now) != is_closed(curr, now):
        changes.append("closed" if is_closed(curr, now) else "reopened")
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
    *,
    now: int = 0,
    prev_now: int | None = None,
) -> tuple[list[WatchEvent], dict[int, set[str]]]:
    """Compute per-guild ``entered``/``updated``/``left`` events for one poll.

    Pure: given the previous and current room maps (keyed by room UUID), each guild's watched tags,
    and the room ids each guild matched last poll, return the events plus the new per-guild
    matched-id sets to carry forward. Guilds with an empty watch set produce no events (and are
    dropped from the carried state).

    ``now`` and ``prev_now`` are the two poll times. Both are needed because a room closing changes
    no field - only the clock moves - so the transition is spotted by comparing ``is_closed``
    across the pair.
    """
    prev_now = now if prev_now is None else prev_now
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
                    closed=is_closed(room, now),
                )
            )

        for room_id in curr_ids & prev_ids:
            prev = prev_rooms.get(room_id)
            room = curr_rooms[room_id]
            change = (
                _lifecycle_change(prev, room, prev_now=prev_now, now=now) if prev else None
            )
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
                    closed=is_closed(room, now),
                )
            )

        for room_id in prev_ids - curr_ids:
            room = curr_rooms.get(room_id)
            prev = prev_rooms.get(room_id)
            prev_match = frozenset((prev.hashtags & watched) if prev else set())
            last_known = room or prev
            if room is None:
                # Gone from the listing: aged out of the closed window, or deleted outright.
                reason = "aged out or removed"
            else:
                lost = (prev.hashtags - room.hashtags) & watched if prev else set()
                reason = f"lost {_fmt_tags(frozenset(lost))}" if lost else "no longer watched"
            events.append(
                WatchEvent(
                    guild_id=guild_id,
                    kind="left",
                    room_id=room_id,
                    room=last_known,
                    matched=prev_match,
                    reason=reason,
                    closed=is_closed(last_known, now) if last_known else True,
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
        closed_window: int = CLOSED_WINDOW_SECONDS,
        clock: Callable[[], float] = time.time,
        after_poll: Callable[[], Awaitable[object]] | None = None,
    ) -> None:
        self._lobby = lobby
        # More lobby work on the same cadence (the guild checks); runs whether or not the room
        # poll succeeded, so one endpoint failing doesn't stall the other.
        self._after_poll = after_poll
        self._watched = watched_provider
        self._on_event = on_event
        self._interval = interval
        self._closed_window = closed_window
        self._clock = clock
        self._task: asyncio.Task | None = None
        # Carried state across polls.
        self._rooms: dict[str, LobbyOpenRoom] = {}
        self._matched: dict[int, set[str]] = {}
        self._polled_at: int | None = None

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
            if self._after_poll is not None:
                try:
                    await self._after_poll()
                except Exception:
                    log.exception("lobby watcher follow-up raised")
            await asyncio.sleep(self._interval)

    async def poll_once(self) -> list[WatchEvent]:
        """Fetch rooms, diff against the last poll, dispatch and return the events.

        Only runs the diff for guilds that watch at least one tag, so an all-empty config is a cheap
        fetch with no work. The carried room map is always refreshed so tag changes are seen. The
        fetch asks for recently-closed rooms too, which is what keeps a room visible long enough for
        its archipelago.gg URL to show up after generation.
        """
        now = int(self._clock())
        rooms_list = await self._lobby.list_open_rooms(closed_within=self._closed_window)
        curr_rooms = {room.id: room for room in rooms_list}
        watched = {gid: tags for gid, tags in self._watched().items() if tags}

        events, new_matched = diff_rooms(
            self._rooms, curr_rooms, watched, self._matched,
            now=now, prev_now=self._polled_at,
        )

        self._rooms = curr_rooms
        self._matched = new_matched
        self._polled_at = now

        for event in events:
            handled = await self._dispatch(event)
            if event.kind == "entered" and handled is False:
                # Deferred, not done: forget the match so the next poll offers it again.
                self._matched.get(event.guild_id, set()).discard(event.room_id)
        return events

    async def _dispatch(self, event: WatchEvent) -> bool | None:
        if self._on_event is None:
            return None
        try:
            return await self._on_event(event)
        except Exception:
            log.exception("lobby watcher event handler failed for room %s", event.room_id)
            return None
