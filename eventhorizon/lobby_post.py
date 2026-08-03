"""Pure decisions about a watcher auto-thread: where it goes, what it's called, what it says.

Kept out of ``bot.py`` so the interesting parts - which watch rule wins, which Discord forum tags a
room earns, how the thread is titled, what the maintained post shows - are unit-testable without a
Discord client.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone

from .db import WatchRule
from .lobby_api import LobbyOpenRoom, room_page_url

# A leading ISO date on a room name, so the date prefix is never doubled up.
_LEADING_ISO_DATE = re.compile(r"^\s*\d{4}-\d{2}-\d{2}\b")

DISCORD_THREAD_NAME_LIMIT = 100
# Discord allows at most 5 tags applied to a forum thread.
MAX_APPLIED_TAGS = 5


def select_watch_rule(
    rules: Mapping[str, WatchRule], matched: Iterable[str]
) -> tuple[WatchRule | None, list[str]]:
    """Pick the destination for a room, plus every rule it matched (for logging ambiguity).

    A room may carry several watched hashtags pointing at different channels, but it gets at most
    one thread per guild (UNIQUE(guild_id, lobby_room_id)), so the alphabetically-first matching
    hashtag wins - deterministic across polls and restarts rather than dependent on set ordering.
    """
    candidates = sorted(tag for tag in matched if tag in rules)
    if not candidates:
        return None, []
    return rules[candidates[0]], candidates


def normalize_keyword(word: str) -> str:
    """Canonical keyword form: trimmed, no leading '#', lowercased (matching is case-insensitive)."""
    return word.strip().lstrip("#").strip().lower()


def parse_keywords(raw: str) -> tuple[str, ...]:
    """Split an admin's keyword input into keywords, preserving order and dropping duplicates.

    Comma-separated when a comma is present (so a keyword may contain spaces: ``weekly sync, sync``);
    whitespace-separated otherwise (``sync async``), which is the common case.
    """
    parts = raw.split(",") if "," in raw else raw.split()
    out: list[str] = []
    for part in parts:
        word = normalize_keyword(part)
        if word and word not in out:
            out.append(word)
    return tuple(out)


def _keyword_pattern(keyword: str) -> re.Pattern[str]:
    # Word-boundary match that also accepts a hashtag form: `sync` matches "sync" and "#sync" but
    # never the "sync" inside "async". The lookbehind blocks a match mid-word and mid-hashtag.
    return re.compile(rf"(?<![\w#])#?{re.escape(keyword)}(?!\w)", re.IGNORECASE)


def keyword_matches(text: str | None, keywords: Iterable[str]) -> bool:
    """True if any keyword occurs in ``text`` on a word boundary (bare or hashtagged)."""
    if not text:
        return False
    return any(_keyword_pattern(kw).search(text) for kw in keywords if kw)


def match_forum_tags(
    keywords_by_tag: Mapping[int, tuple[str, ...]], room: LobbyOpenRoom
) -> list[int]:
    """Forum tag ids a room earns, from keywords found in its name or description.

    Deterministic order (tag id) and capped at Discord's 5-tags-per-thread limit.
    """
    haystacks = (room.name, room.description)
    matched = [
        tag_id
        for tag_id, keywords in sorted(keywords_by_tag.items())
        if any(keyword_matches(text, keywords) for text in haystacks)
    ]
    return matched[:MAX_APPLIED_TAGS]


def reconcile_tags(
    bot_applied: Iterable[int], desired: Iterable[int], current: Iterable[int]
) -> tuple[list[int], list[int], list[int]]:
    """Work out a thread's new tag set without fighting whoever curates the channel.

    The bot only ever touches tags it put there itself:

    - **add** what the room newly earns (``desired`` minus what the bot already claimed). A tag a
      human stripped is still claimed, so it is never re-added - their removal sticks.
    - **remove** what the bot applied before and the room no longer earns. Removing is a set
      difference against ``current``, so a tag a human already took off is a no-op.
    - Everything a human added is in ``current`` and untouched.

    Returns ``(final_tags, added, removed)``; ``final_tags`` is sorted for a stable comparison.
    """
    bot_applied, desired, current = set(bot_applied), set(desired), set(current)
    added = desired - bot_applied
    removed = bot_applied - desired
    final = (current | added) - removed
    return sorted(final), sorted(added), sorted(removed & current)


def utc_date(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%d")


def render_thread_title(room: LobbyOpenRoom, *, date_prefix: bool) -> str:
    """The thread name for a tracked room - set once at creation, then owned by the creator.

    With the guild's date prefix on, the room's **UTC close date** is prepended unless the room name
    already starts with an ISO date (so a room the organizer already dated isn't double-dated). A
    room with no close date gets no prefix - there'd be nothing to state.
    """
    name = (room.name or "Archipelago lobby room").strip()
    if date_prefix and room.close_date and not _LEADING_ISO_DATE.match(name):
        name = f"{utc_date(room.close_date)} {name}"
    return name[:DISCORD_THREAD_NAME_LIMIT]


def render_lobby_post(
    room: LobbyOpenRoom,
    *,
    closed: bool,
    lobby_base_url: str,
    organizer_id: int | None = None,
) -> str:
    """The bot's maintained top-of-thread post for a tracked lobby room.

    Closing time uses Discord's ``<t:unix:…>`` timestamp markup so each viewer sees it localized -
    which is exactly why the lobby API hands us ``close_date`` as an epoch integer. Links are
    wrapped in ``<…>`` so they stay copyable without Discord attaching a preview embed under every
    tracked thread. The archipelago.gg line appears only once the room actually exists, and the
    post is re-edited to carry it (there is no second pinned message).
    """
    name = room.name or "Archipelago lobby room"
    lines = [f"🔒 **{name}** - this lobby has **closed**." if closed else f"📋 **{name}**"]
    if organizer_id:
        lines.append(f"Organizer: <@{organizer_id}>")
    lines.append(f"🔗 <{room_page_url(lobby_base_url, room.id)}>")
    if room.room_url:
        lines.append(f"🎲 Room: <{room.room_url}>")
    if room.hashtags:
        lines.append("Tags: " + " ".join(f"`#{t}`" for t in sorted(room.hashtags)))
    if room.close_date:
        when = f"<t:{room.close_date}:R> - <t:{room.close_date}:F>"
        lines.append(f"Closed {when}." if closed else f"Closes {when}.")
    if room.locked and not closed:
        lines.append("🔒 Submissions locked.")
    return "\n".join(lines)


def render_room_announcement(room: LobbyOpenRoom, organizer_id: int | None = None) -> str:
    """The one-off "the room is up" message, posted separately so it lands in people's feeds.

    Re-posted (old one deleted) if the URL changes, e.g. after a regeneration.
    """
    who = f" <@{organizer_id}>" if organizer_id else ""
    return f"🎲 **The Archipelago room is up!**{who}\n{room.room_url}"
