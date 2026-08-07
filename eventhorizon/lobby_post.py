"""Pure decisions about a watcher auto-thread: where it goes, what it's called, what it says.

Kept out of ``bot.py`` so the interesting parts - which watch rule wins, which Discord forum tags a
room earns, how the thread is titled, what the maintained post shows - are unit-testable without a
Discord client.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime, timedelta

from discord.utils import escape_mentions

from .db import WatchRule
from .lobby_api import LobbyOpenRoom, room_page_url

# Date forms an organiser may have written into a room name, loosest last. Any of them may be
# wrapped in square brackets; the conditional `(?(1)\])` keeps the pair balanced, so a stray `[`
# doesn't count. The `\w` guards stop a date being carved out of a longer run of digits or letters.
_ISO_STRICT = re.compile(r"(?<!\w)(\[)?(\d{4})([-/.])(\d{2})\3(\d{2})(?(1)\])(?!\w)")
_ISO_LOOSE = re.compile(r"(?<!\w)(\[)?(\d{4})([-/.])(\d{1,2})\3(\d{1,2})(?(1)\])(?!\w)")
_DAY_MONTH = re.compile(r"(?<!\w)(\[)?(\d{1,2})([-/.])(\d{1,2})(?:\3(\d{4}|\d{2}))?(?(1)\])(?!\w)")
# What an organiser tends to put between a leading date and the name proper.
_LEADING_SEPARATORS = re.compile(r"^[\s\-–—:|.,/]+")
# A bare `9-8` is a guess: `Seed 9-8` and `best of 3-1` read exactly like one. Only believe it if it
# lands near the room's close.
DAY_MONTH_TOLERANCE = timedelta(days=2)

DISCORD_THREAD_NAME_LIMIT = 100
# Discord's message-content cap, counted in *characters* rather than bytes - so a description full
# of emoji costs no more than its length. Over it the API rejects the send outright.
DISCORD_MESSAGE_LIMIT = 2000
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


def parse_keywords(raw: str) -> tuple[str, ...]:
    """Split an admin's keyword input into keywords, preserving order and dropping duplicates.

    Comma-separated when a comma is present (so a keyword may contain spaces: ``weekly sync, sync``);
    whitespace-separated otherwise (``sync async``), which is the common case.

    Kept **as typed** apart from trimming: a leading ``#`` is meaningful (see ``_keyword_pattern``)
    and case is the admin's to choose, since matching ignores it either way. Duplicates are dropped
    case-insensitively - two spellings of one keyword would match identically - but ``#sync`` and
    ``sync`` are different keywords and both survive. A keyword of nothing but ``#`` is dropped: it
    would fire on any stray hash.
    """
    parts = raw.split(",") if "," in raw else raw.split()
    out: list[str] = []
    seen: set[str] = set()
    for part in parts:
        word = part.strip()
        if not word.lstrip("#").strip() or word.lower() in seen:
            continue
        seen.add(word.lower())
        out.append(word)
    return tuple(out)


def _keyword_pattern(keyword: str) -> re.Pattern[str]:
    """Word-boundary matcher for one keyword; the admin's leading ``#`` decides how strict it is.

    - ``#ioniumsync`` matches only the hashtag: the ``#`` was asked for, so it is required.
    - ``medium`` matches both ``medium`` and ``#medium`` - the hash is optional when not requested.

    Either way the match is case-insensitive and can't land mid-word or mid-hashtag, so ``sync``
    never matches the "sync" inside "async" or "#async".
    """
    hash_prefix = "" if keyword.startswith("#") else "#?"
    return re.compile(rf"(?<![\w#]){hash_prefix}{re.escape(keyword)}(?!\w)", re.IGNORECASE)


def keyword_matches(text: str | None, keywords: Iterable[str]) -> bool:
    """True if any keyword occurs in ``text`` on a word boundary (see ``_keyword_pattern``)."""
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


def utc_date(epoch: int | None) -> date | None:
    return datetime.fromtimestamp(epoch, tz=UTC).date() if epoch else None


def _valid_date(year: int, month: int, day: int) -> date | None:
    """The date, or None if those numbers aren't one (`2026-13-45`, `2026-02-30`)."""
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _iso_date(match: re.Match[str]) -> date | None:
    return _valid_date(int(match[2]), int(match[4]), int(match[5]))


def _first_iso_date(pattern: re.Pattern[str], name: str) -> date | None:
    """The leftmost match of ``pattern`` that is a real date. A match that isn't one is not a hit."""
    return next((d for m in pattern.finditer(name) if (d := _iso_date(m))), None)


def _day_month_date(match: re.Match[str], close: date) -> date | None:
    """Read a `9-8` / `9-8-26` / `9-8-2026` pair, or None if it can't plausibly be a date.

    Both readings are tried - day-first and month-first - and the one landing nearest the room's
    close wins. With no year written, the years either side of the close are candidates too, so a
    December room named `1-2` resolves into January rather than back-dating. Two readings of one
    pair are a month or more apart, so the tolerance means at most one of them can ever qualify.
    """
    a, b, written_year = int(match[2]), int(match[4]), match[5]
    if written_year is None:
        years = (close.year - 1, close.year, close.year + 1)
    else:
        years = (int(written_year) if len(written_year) == 4 else 2000 + int(written_year),)
    candidates = [
        found
        for year in years
        for day, month in ((a, b), (b, a))
        if (found := _valid_date(year, month, day))
    ]
    if not candidates:
        return None
    best = min(candidates, key=lambda found: abs(found - close))
    return best if abs(best - close) <= DAY_MONTH_TOLERANCE else None


def _title_date(name: str, close: date | None) -> tuple[date | None, str]:
    """Pick the date to prefix, and hand back the name with a leading date taken out of it.

    Each step is tried in turn and the first one yielding a *valid* date wins:

    1. a well-formed date at the very start - that one is the bot's to own, so it moves out of the
       name and into the prefix, along with its brackets and any separator trailing it;
    2. the same form written further in - the organiser's own text, left exactly where it is;
    3. the same forms with the leading zeros left off (``2026-8-9``);
    4. a bare day/month pair, read whichever way lands nearest the close (see ``_day_month_date``);
    5. failing all that, the room's UTC close date says it.
    """
    leading = _ISO_STRICT.match(name)
    if leading and (found := _iso_date(leading)):
        return found, _LEADING_SEPARATORS.sub("", name[leading.end():])
    for pattern in (_ISO_STRICT, _ISO_LOOSE):
        if found := _first_iso_date(pattern, name):
            return found, name
    if close:
        for match in _DAY_MONTH.finditer(name):
            if found := _day_month_date(match, close):
                return found, name
    return close, name


def title_parts(room: LobbyOpenRoom, *, date_prefix: bool) -> tuple[str | None, str]:
    """A thread title's two halves: its ``YYYY-MM-DD`` date (or None) and the name that follows.

    Kept separable because the announcement has to render them apart - see ``render_announcement``,
    where the date must sit *outside* the masked link.

    With the guild's date prefix on (the default), which date this is comes from ``_title_date``:
    whatever the organiser already wrote into the room name if they wrote one, else the room's UTC
    close date. Only a well-formed date at the *start* of the name is taken out of it - one written
    mid-name is theirs and stays put. None of this touches the room name in the post body.
    """
    name = (room.name or "Archipelago lobby room").strip()
    if not date_prefix:
        return None, name
    found, name = _title_date(name, utc_date(room.close_date))
    return (found.isoformat() if found else None), name


def render_thread_title(room: LobbyOpenRoom, *, date_prefix: bool) -> str:
    """The thread name for a tracked room - set once at creation, then owned by the creator."""
    date, name = title_parts(room, date_prefix=date_prefix)
    title = f"[{date}] {name}".strip() if date else name
    return title[:DISCORD_THREAD_NAME_LIMIT]


# Inline Discord markdown specials. Escaping `[` and `]` is what kills masked-link injection:
# discord.py's ``escape_markdown`` only matches a *complete* ``[x](y)`` and leaves bare brackets
# alone, so `x](http://evil) [y` would break straight out of ``[{name}](<url>)``.
_MARKDOWN_SPECIALS = set("\\*_~|`[]")


def safe_title(text: str) -> str:
    """Untrusted room name for use *inside a message*: rendered as literal text.

    Names carry no formatting by policy, so everything is neutralised - markdown so a name can't
    style the post or forge a link, mentions so it can't ping. Note this is for message bodies
    only: ``render_thread_title`` uses the raw name, because a thread's *name* is plain text to
    Discord and escaping it would show the backslashes.
    """
    escaped = "".join(f"\\{c}" if c in _MARKDOWN_SPECIALS else c for c in text)
    return escape_mentions(escaped)


def safe_description(text: str) -> str:
    """Untrusted room description: formatting kept, mentions defused.

    Organizers write real prose here and are meant to be able to use markdown - including
    ``[label](url)`` links - so markdown is deliberately preserved. Only mentions are escaped, and
    ``AllowedMentions`` is the belt to that suspenders: even an unescaped mention wouldn't notify.
    A description can therefore contain a link to anywhere, which is accepted: it is the room
    organizer's own text shown to their own players.
    """
    return escape_mentions(text)


def thread_url(guild_id: int, thread_id: int) -> str:
    """A jump link to a thread (a forum post's thread id doubles as its channel id)."""
    return f"https://discord.com/channels/{guild_id}/{thread_id}"


def render_announcement(
    room: LobbyOpenRoom,
    *,
    guild_id: int,
    thread_id: int,
    date_prefix: bool = True,
    closed: bool = False,
    organizer_id: int | None = None,
    ping_role_id: int | None = None,
) -> str:
    """The one-line entry for a guild's announcement channel.

    ``[2026-08-15] [Room Name](<thread link>) closes <relative time> organized by @them - @role`` -
    deliberately compact, since these stack up in a feed. It states the thread's title, but the date
    sits **outside** the masked link on purpose: Discord does not process backslash escapes inside
    link text, so an escaped ``\\[2026-08-15\\]`` renders its backslashes literally, and leaving the
    brackets unescaped in there risks the ``]`` closing the link text early. Outside the link they
    are plain text and need neither. The link itself is angle-bracketed so Discord doesn't attach a
    preview embed to every announcement.

    Re-rendered and edited in place when the title, closing time, or closed-ness changes - including
    back to "closes" if the room is reopened, the same as the thread post. Editing never re-notifies,
    so the ping fires exactly once however often this is rewritten.
    """
    date, name = title_parts(room, date_prefix=date_prefix)
    link = f"[{safe_title(name)}](<{thread_url(guild_id, thread_id)}>)"
    parts = [f"[{date}] {link}" if date else link]
    if room.close_date:
        parts.append(f"{'closed' if closed else 'closes'} <t:{room.close_date}:R>")
    if organizer_id:
        parts.append(f"organized by <@{organizer_id}>")
    if ping_role_id:
        # Two mentions running together read as one name; a dash separates them when both are here.
        if organizer_id:
            parts.append("-")
        parts.append(f"<@&{ping_role_id}>")
    return " ".join(parts)


def render_lobby_post(
    room: LobbyOpenRoom,
    *,
    closed: bool,
    lobby_base_url: str,
    organizer_id: int | None = None,
    ping_role_id: int | None = None,
) -> str:
    """The bot's maintained top-of-thread post for a tracked lobby room.

    Closing time uses Discord's ``<t:unix:…>`` timestamp markup so each viewer sees it localized -
    which is exactly why the lobby API hands us ``close_date`` as an epoch integer. Links are
    wrapped in ``<…>`` so they stay copyable without Discord attaching a preview embed under every
    tracked thread. The archipelago.gg line appears only once the room actually exists, and the
    post is re-edited to carry it (there is no second pinned message).

    ``ping_role_id`` is rendered *into* the body rather than prepended by the caller at creation
    time: the post is re-edited on every room change, so a mention that only existed in the
    creation path would be silently edited away on the first edit. Editing never re-notifies, so
    carrying it costs nothing. It is None when the guild announces in a separate channel instead.
    """
    name = safe_title(room.name or "Archipelago lobby room")
    lines = [f"<@&{ping_role_id}>"] if ping_role_id else []
    # A heading, so the room name reads as the thread's title. It must be its own line, which
    # it is - any role mention sits on the line above.
    lines.append(
        f"# 🔒 {name} - this lobby has **closed**." if closed else f"# 📋 {name}"
    )
    if organizer_id:
        lines.append(f"Organizer: <@{organizer_id}>")
    lines.append(f"🔗 <{room_page_url(lobby_base_url, room.id)}>")
    if room.room_url:
        lines.append(f"🎮 Room: <{room.room_url}>")
    if room.hashtags:
        lines.append("Tags: " + " ".join(f"`#{t}`" for t in sorted(room.hashtags)))
    if room.close_date:
        when = f"<t:{room.close_date}:R> - <t:{room.close_date}:F>"
        lines.append(f"Closed {when}." if closed else f"Closes {when}.")
    if room.locked and not closed:
        lines.append("🔒 Submissions locked.")
    head = "\n".join(lines)
    # The blurb goes last on purpose - ">>>" quotes everything after it, so nothing may follow -
    # which also makes it the part that absorbs the message limit for the whole post. Everything
    # above is unbounded in principle: a name doubles in length when escaped, and a room may carry
    # any number of hashtags. Handing the blurb what's left is what keeps a big room sendable.
    blurb = render_description(room.description)
    post = f"{head}\n{blurb}" if blurb else head
    # Everything above the blurb is unbounded in principle - a name doubles in length when escaped,
    # and a room may carry any number of hashtags - so the whole post is clipped as a last resort.
    # A clipped post still says what the room is; over the limit the API rejects the send outright
    # and the thread gets nothing at all.
    return clip(post, DISCORD_MESSAGE_LIMIT)


DESCRIPTION_LIMIT = 1000


def clip(text: str, limit: int) -> str:
    """``text`` cut to at most ``limit`` characters, ellipsised if anything was lost.

    Drops a trailing lone backslash before appending, so a cut can't land mid-escape and leave a
    ``\\`` escaping the ellipsis instead of being one.
    """
    if len(text) <= limit:
        return text
    return text[:limit - 1].rstrip("\\") + "…" if limit > 0 else ""


def render_description(description: str | None) -> str:
    """The room's own blurb as a trailing block quote, trimmed if it runs long.

    ``DESCRIPTION_LIMIT`` is a *readability* cut, made on the raw text before escaping so it can
    never land inside an escape sequence. The hard message-length limit is enforced once, over the
    whole post, in ``render_lobby_post`` - doing it twice would mean two mechanisms for one
    invariant, and only one of them ever observable.
    """
    text = (description or "").strip()
    if not text:
        return ""
    return ">>> " + safe_description(clip(text, DESCRIPTION_LIMIT))


def render_room_announcement(room: LobbyOpenRoom) -> str:
    """The one-off "the room is up" message, posted separately so it lands in people's feeds.

    Re-posted (old one deleted) if the URL changes, e.g. after a regeneration. Nobody is mentioned:
    the only person a mention could reach here is the organizer, and setting the room URL on the
    lobby is what triggered this message in the first place.
    """
    return f"🎮 **The Archipelago room is up!**\n{room.room_url}"
