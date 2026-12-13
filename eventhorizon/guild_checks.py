"""Checks whether the uploaders of a lobby room's YAMLs are members of the room's Discord server.

A lobby room can name a Discord server (``discord_guild_id``), and its review tab flags YAMLs
whose uploader isn't in it. The lobby can't see who is in a server; the bot can. So on each lobby
poll the bot asks ``GET /api/guild_checks`` for YAMLs to check, looks their owners up, and sends
the answers to ``POST /api/guild_checks``. This is flag-only: nothing is rejected.

Rules that shape the code (see ``GuildStatus`` for what each answer means to the lobby):

- **Bot not in the server** is answered from the gateway's guild list, never from the API. Discord
  answers 403 there, and 401/403/429 responses count toward the 10,000-per-10-minutes
  invalid-request limit that gets the bot's IP banned by Cloudflare.
- **The room's author is checked first**, once per (server, author) per tick. If they aren't a
  member, every YAML of the room is ``author_not_in_guild`` and no uploader is looked up -
  otherwise anyone could create a room naming some server and learn who is in it.
- **A failed lookup is never ``not_member``.** Any error other than 404 Unknown Member leaves the
  YAML out of the POST; it stays unchecked and the lobby lists it again next tick. Reporting
  ``not_member`` there would flag a player for Discord's outage.

The bot only has to be in the server: getting one member by id needs no permission bits. The
bot runs with the Server Members intent, so the member cache is complete and kept current, and
nearly every lookup is a cache hit. A miss still falls back to one REST lookup before anyone is
reported ``not_member``: in practice that is only people who really aren't members, and a 404
doesn't count toward the invalid-request limit.

The answer for one (server, author, owner) question lives in ``status_for``, apart from the
polling, so any other way of asking it can share the same rules. ``bot_not_in_guild`` is kept
cheap and exact for the same reason.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

import aiohttp
import discord

from .lobby_api import GuildCheck, GuildCheckResult, GuildStatus, LobbyApiError, LobbyClient

log = logging.getLogger(__name__)

# The lobby lists at most this many per request, and takes at most this many results per POST.
MAX_PAGE = 1000
DEFAULT_PAGE = 500
# Pages fetched in one tick when each comes back full, so one tick can't run long.
DEFAULT_MAX_PAGES = 4

# A lookup that failed for a reason other than "not a member" (5xx, timeout, connection reset).
LOOKUP_ERRORS = (discord.HTTPException, aiohttp.ClientError, TimeoutError)


async def fetch_guild_member(guild: discord.Guild, user_id: int) -> discord.Member | None:
    """``user_id`` as a member of ``guild``, or None if Discord says they aren't one.

    Cache first (complete, with the members intent), then one REST lookup on a miss, which
    needs no permission. Any failure other than 404 Unknown Member
    propagates: "couldn't tell" must never read as "not a member".
    """
    member = guild.get_member(user_id)
    if member is not None:
        return member
    try:
        return await guild.fetch_member(user_id)
    except discord.NotFound:
        return None


class _Failed:
    """Memo marker for a lookup that errored this tick."""


_FAILED = _Failed()
Memo = dict[tuple[int, int], "discord.Member | None | _Failed"]


class GuildChecker:
    """Answers the lobby's guild checks; ``run_once`` is one tick of the lobby poll loop."""

    def __init__(
        self,
        *,
        lobby: LobbyClient,
        get_guild: Callable[[int], discord.Guild | None],
        page_size: int = DEFAULT_PAGE,
        max_pages: int = DEFAULT_MAX_PAGES,
    ) -> None:
        self._lobby = lobby
        self._get_guild = get_guild
        self._page_size = max(1, min(page_size, MAX_PAGE))
        self._max_pages = max(1, max_pages)
        # A lobby without the endpoint answers 404 every tick; say so once, not every minute.
        self._unsupported_logged = False

    async def status_for(
        self, guild_id: int, author_id: int, owner_id: int, memo: Memo | None = None
    ) -> GuildStatus | None:
        """Whether ``owner_id`` may be reported as a member of ``guild_id`` to ``author_id``'s
        room, or None if a lookup failed and nothing should be reported.

        ``memo`` carries lookups across calls (one tick), so a room's author is looked up once
        per server however many YAMLs the room has.
        """
        guild = self._get_guild(guild_id)
        if guild is None:
            return GuildStatus.BOT_NOT_IN_GUILD  # from the gateway; never ask the API (403s)
        memo = {} if memo is None else memo

        author = await self._lookup(guild, author_id, memo) if author_id > 0 else None
        if author is _FAILED:
            return None
        if author is None:
            return GuildStatus.AUTHOR_NOT_IN_GUILD

        owner = await self._lookup(guild, owner_id, memo)
        if owner is _FAILED:
            return None
        if owner is None:
            return GuildStatus.NOT_MEMBER
        return GuildStatus.PENDING if owner.pending else GuildStatus.MEMBER

    async def _lookup(
        self, guild: discord.Guild, user_id: int, memo: Memo
    ) -> discord.Member | None | _Failed:
        key = (guild.id, user_id)
        if key not in memo:
            try:
                memo[key] = await fetch_guild_member(guild, user_id)
            except LOOKUP_ERRORS as exc:
                log.warning(
                    "guild checks [guild %s]: member lookup for %s failed: %s",
                    guild.id, user_id, exc,
                )
                memo[key] = _FAILED
        return memo[key]

    async def run_once(self) -> int:
        """Fetch pending checks, answer them, post the answers. Returns how many were sent.

        A full page means there may be more, so fetch again - up to ``max_pages`` per tick. YAMLs
        whose lookup failed are still unchecked and so head the next page; they are not retried
        within the tick, and a page holding nothing new ends it.
        """
        memo: Memo = {}
        seen: set[str] = set()
        sent = stored = skipped = 0
        for _ in range(self._max_pages):
            try:
                checks = await self._lobby.list_guild_checks(self._page_size)
            except LobbyApiError as exc:
                self._log_list_failure(exc)
                break
            self._unsupported_logged = False

            fresh = [c for c in checks if c.yaml_id not in seen]
            seen.update(c.yaml_id for c in checks)
            results = []
            for check in fresh:
                result = await self._answer(check, memo)
                if result is None:
                    skipped += 1
                else:
                    results.append(result)

            if results:
                try:
                    stored += await self._lobby.post_guild_checks(results)
                except LobbyApiError as exc:
                    log.warning("guild checks: posting %d result(s) failed: %s", len(results), exc)
                    break
                sent += len(results)
            if len(checks) < self._page_size or not fresh:
                break

        if sent or skipped:
            log.info(
                "guild checks: sent %d result(s), lobby stored %d; %d skipped (lookup failed)",
                sent, stored, skipped,
            )
        return sent

    async def _answer(self, check: GuildCheck, memo: Memo) -> GuildCheckResult | None:
        status = await self.status_for(check.guild_id, check.room_author_id, check.owner_id, memo)
        if status is None:
            return None
        return GuildCheckResult(
            yaml_id=check.yaml_id,
            guild_id=check.guild_id,
            owner_id=check.owner_id,
            status=status,
        )

    def _log_list_failure(self, exc: LobbyApiError) -> None:
        if exc.status != 404:
            log.warning("guild checks: %s", exc)
            return
        # An older lobby, without the endpoint yet. Not an error, and it will stay that way until
        # the lobby is upgraded - once is enough.
        if not self._unsupported_logged:
            log.info("guild checks: the lobby doesn't offer /api/guild_checks yet (HTTP 404)")
            self._unsupported_logged = True
        else:
            log.debug("guild checks: still HTTP 404 from /api/guild_checks")
