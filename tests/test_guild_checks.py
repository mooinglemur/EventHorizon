"""The guild-membership checks the lobby asks the bot for (``GET``/``POST /api/guild_checks``)."""

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import httpx
import pytest

from eventhorizon.guild_checks import GuildChecker
from eventhorizon.lobby_api import (
    GuildCheck,
    GuildCheckResult,
    GuildStatus,
    LobbyApiError,
    LobbyClient,
)
from eventhorizon.lobby_watcher import LobbyWatcher

GUILD = 1179125430237827114
AUTHOR = 234567890123456789
OWNER = 123456789012345678


def _check(yaml_id="y1", *, guild=GUILD, owner=OWNER, author=AUTHOR, room="r1"):
    return GuildCheck(yaml_id=yaml_id, room_id=room, guild_id=guild, owner_id=owner,
                      room_author_id=author)


def _guild(members=None, *, errors=None, guild_id=GUILD):
    """A guild whose member cache misses everyone and whose REST lookup answers from
    ``members`` (user id -> pending flag), 404s anyone else, and raises ``errors[user]``."""
    members = members or {}
    errors = errors or {}

    async def fetch_member(user_id):
        if user_id in errors:
            raise errors[user_id]
        if user_id in members:
            return SimpleNamespace(id=user_id, pending=members[user_id])
        raise discord.NotFound(MagicMock(status=404), "Unknown Member")

    guild = MagicMock(id=guild_id)
    guild.get_member.return_value = None
    guild.fetch_member = AsyncMock(side_effect=fetch_member)
    return guild


class FakeLobby:
    """Serves pages of checks; records what was posted."""

    def __init__(self, *pages, list_error=None):
        self.pages = list(pages)
        self.list_error = list_error
        self.list_calls = 0
        self.posted: list[list[GuildCheckResult]] = []

    async def list_guild_checks(self, limit):
        self.list_calls += 1
        if self.list_error is not None:
            raise self.list_error
        return self.pages.pop(0) if self.pages else []

    async def post_guild_checks(self, results):
        self.posted.append(list(results))
        return len(results)


def _checker(lobby, guilds, **kw):
    return GuildChecker(lobby=lobby, get_guild=guilds.get, **kw)


def _statuses(lobby):
    return {r.yaml_id: r.status for batch in lobby.posted for r in batch}


async def test_member_not_member_and_pending():
    guild = _guild({AUTHOR: False, 1: False, 2: True})
    lobby = FakeLobby([_check("a", owner=1), _check("b", owner=2), _check("c", owner=3)])
    await _checker(lobby, {GUILD: guild}).run_once()
    assert _statuses(lobby) == {
        "a": GuildStatus.MEMBER,
        "b": GuildStatus.PENDING,
        "c": GuildStatus.NOT_MEMBER,
    }


async def test_results_echo_the_listed_guild_and_owner():
    lobby = FakeLobby([_check("a")])
    await _checker(lobby, {GUILD: _guild({AUTHOR: False, OWNER: False})}).run_once()
    (result,) = lobby.posted[0]
    assert (result.guild_id, result.owner_id) == (GUILD, OWNER)


async def test_author_not_in_guild_flags_the_room_without_looking_anyone_up():
    guild = _guild({OWNER: False})  # the uploader IS a member - that must not leak
    lobby = FakeLobby([_check("a"), _check("b", owner=5), _check("c", owner=6)])
    await _checker(lobby, {GUILD: guild}).run_once()
    assert set(_statuses(lobby).values()) == {GuildStatus.AUTHOR_NOT_IN_GUILD}
    # The author is looked up once for the whole room, and no uploader at all.
    guild.fetch_member.assert_awaited_once_with(AUTHOR)


async def test_bot_not_in_guild_makes_no_discord_call():
    other = _guild({AUTHOR: False, OWNER: False})
    lobby = FakeLobby([_check("a", guild=999)])
    await _checker(lobby, {GUILD: other}).run_once()
    assert _statuses(lobby) == {"a": GuildStatus.BOT_NOT_IN_GUILD}
    other.fetch_member.assert_not_awaited()


async def test_a_failed_lookup_is_left_out_not_reported_as_not_member():
    outage = discord.DiscordServerError(MagicMock(status=503), "unavailable")
    guild = _guild({AUTHOR: False, 1: False}, errors={2: outage, 3: TimeoutError()})
    lobby = FakeLobby([_check("ok", owner=1), _check("err", owner=2), _check("slow", owner=3)])
    await _checker(lobby, {GUILD: guild}).run_once()
    assert _statuses(lobby) == {"ok": GuildStatus.MEMBER}


async def test_a_failed_author_lookup_skips_the_room():
    outage = discord.HTTPException(MagicMock(status=500), "boom")
    guild = _guild({OWNER: False}, errors={AUTHOR: outage})
    lobby = FakeLobby([_check("a"), _check("b")])
    await _checker(lobby, {GUILD: guild}).run_once()
    assert lobby.posted == []  # neither author_not_in_guild nor anything about the uploaders
    guild.fetch_member.assert_awaited_once_with(AUTHOR)


async def test_cache_hit_skips_rest():
    guild = _guild()
    guild.get_member.side_effect = lambda uid: SimpleNamespace(id=uid, pending=False)
    lobby = FakeLobby([_check("a")])
    await _checker(lobby, {GUILD: guild}).run_once()
    assert _statuses(lobby) == {"a": GuildStatus.MEMBER}
    guild.fetch_member.assert_not_awaited()


async def test_a_full_page_fetches_again_in_the_same_tick():
    guild = _guild({AUTHOR: False, OWNER: False})
    lobby = FakeLobby([_check("a"), _check("b")], [_check("c")])
    sent = await _checker(lobby, {GUILD: guild}, page_size=2).run_once()
    assert lobby.list_calls == 2 and sent == 3
    assert set(_statuses(lobby)) == {"a", "b", "c"}


async def test_paging_is_bounded():
    guild = _guild({AUTHOR: False, OWNER: False})
    pages = [[_check(f"{p}-{i}") for i in range(2)] for p in range(10)]
    lobby = FakeLobby(*pages)
    await _checker(lobby, {GUILD: guild}, page_size=2, max_pages=3).run_once()
    assert lobby.list_calls == 3


async def test_skipped_yamls_heading_the_next_page_are_not_retried():
    # A failed lookup stays unchecked, so the lobby lists it first again.
    guild = _guild({AUTHOR: False, OWNER: False},
                   errors={7: discord.HTTPException(MagicMock(status=500), "boom")})
    bad = _check("bad", owner=7)
    lobby = FakeLobby([bad, _check("a")], [bad, _check("b")], [bad])
    await _checker(lobby, {GUILD: guild}, page_size=2, max_pages=5).run_once()
    assert set(_statuses(lobby)) == {"a", "b"}
    assert [c.args for c in guild.fetch_member.await_args_list].count((7,)) == 1
    assert lobby.list_calls == 3  # the third page held nothing new: stop


async def test_an_outage_stops_paging_once_a_full_page_repeats():
    # Discord down: nothing gets answered, so the lobby keeps listing the same full page.
    outage = discord.DiscordServerError(MagicMock(status=503), "unavailable")
    guild = _guild(errors={AUTHOR: outage})
    page = [_check("a"), _check("b")]
    lobby = FakeLobby(*[list(page) for _ in range(5)])
    await _checker(lobby, {GUILD: guild}, page_size=2, max_pages=5).run_once()
    assert lobby.posted == []
    assert lobby.list_calls == 2  # the second page held nothing new


async def test_empty_listing_posts_nothing():
    lobby = FakeLobby([])
    assert await _checker(lobby, {}).run_once() == 0
    assert lobby.posted == [] and lobby.list_calls == 1


async def test_older_lobby_404_is_logged_once(caplog):
    lobby = FakeLobby(list_error=LobbyApiError("HTTP 404", status=404))
    checker = _checker(lobby, {})
    with caplog.at_level(logging.INFO, logger="eventhorizon.guild_checks"):
        for _ in range(3):
            assert await checker.run_once() == 0
    infos = [r for r in caplog.records if r.levelno >= logging.INFO]
    assert len(infos) == 1 and "doesn't offer" in infos[0].getMessage()
    assert lobby.list_calls == 3 and lobby.posted == []


async def test_a_failing_guild_check_does_not_stop_the_room_poll():
    rooms_lobby = MagicMock()
    rooms_lobby.list_open_rooms = AsyncMock(return_value=[])
    follow_up = AsyncMock(side_effect=RuntimeError("boom"))
    watcher = LobbyWatcher(lobby=rooms_lobby, watched_provider=dict, interval=0.01,
                           after_poll=follow_up)
    watcher.start()
    try:
        for _ in range(100):
            if follow_up.await_count >= 2:
                break
            await asyncio.sleep(0.01)
    finally:
        await watcher.stop()
    assert follow_up.await_count >= 2
    assert rooms_lobby.list_open_rooms.await_count >= 2


# -- the client ---------------------------------------------------------------


def _client_with(handler) -> LobbyClient:
    client = LobbyClient("https://lobby.test", "key")
    client._http = httpx.AsyncClient(
        base_url="https://lobby.test", transport=httpx.MockTransport(handler)
    )
    return client


async def test_client_lists_checks_and_skips_malformed():
    def handler(request):
        assert request.method == "GET" and request.url.path == "/api/guild_checks"
        assert dict(request.url.params) == {"limit": "500"}
        return httpx.Response(200, json={"checks": [
            {"yaml_id": "y1", "room_id": "r1", "guild_id": GUILD, "owner_id": OWNER,
             "room_author_id": AUTHOR},
            {"yaml_id": "y2", "room_id": "r1", "guild_id": None, "owner_id": OWNER,
             "room_author_id": AUTHOR},
            {"yaml_id": "y3", "room_id": "r1", "guild_id": True, "owner_id": OWNER,
             "room_author_id": AUTHOR},
        ]})

    client = _client_with(handler)
    checks = await client.list_guild_checks(500)
    await client.close()
    assert checks == [_check("y1")]


async def test_client_posts_results_as_the_lobby_expects():
    seen = {}

    def handler(request):
        seen["method"], seen["body"] = request.method, json.loads(request.content)
        return httpx.Response(200, json={"stored": 1})

    client = _client_with(handler)
    stored = await client.post_guild_checks(
        [GuildCheckResult("y1", GUILD, OWNER, GuildStatus.NOT_MEMBER)]
    )
    await client.close()
    assert stored == 1 and seen["method"] == "POST"
    assert seen["body"] == {"results": [
        {"yaml_id": "y1", "guild_id": GUILD, "owner_id": OWNER, "status": "not_member"}
    ]}


@pytest.mark.parametrize("status", [303, 404, 422])
async def test_client_non_200_is_an_error_carrying_the_status(status):
    client = _client_with(lambda request: httpx.Response(status))
    with pytest.raises(LobbyApiError) as info:
        await client.list_guild_checks(10)
    await client.close()
    assert info.value.status == status
