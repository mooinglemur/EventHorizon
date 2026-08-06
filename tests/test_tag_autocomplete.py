"""`/ap tags set` tag-name autocomplete.

The channel option arrives as a *partial* ``AppCommandChannel`` during autocomplete - id and name
but no ``available_tags`` - so reading the tags straight off the namespace silently suggests
nothing. These pin that the partial is resolved to the real channel first.
"""

from unittest.mock import MagicMock

import discord
import pytest

from eventhorizon.cogs.ap import APCog

FORUM = 900


def _forum(tags=("⌚ Sync", "📅 Async", "🏁 Race")):
    channel = MagicMock(spec=discord.ForumChannel)
    channel.id = FORUM
    channel.available_tags = [MagicMock(spec=discord.ForumTag, name=n) for n in tags]
    # MagicMock(name=...) sets the mock's own name, not the attribute - assign it properly.
    for mock, label in zip(channel.available_tags, tags, strict=True):
        mock.name = label
    return channel


def _partial(channel_id=FORUM, resolves_to=None):
    """Stand-in for AppCommandChannel: has id, has resolve(), has no available_tags."""
    partial = MagicMock(spec=["id", "resolve"])
    partial.id = channel_id
    partial.resolve = MagicMock(return_value=resolves_to)
    return partial


def _interaction(namespace_channel, cached=None):
    interaction = MagicMock()
    interaction.namespace = MagicMock(spec=["channel"])
    interaction.namespace.channel = namespace_channel
    interaction.client.get_channel = MagicMock(return_value=cached)
    return interaction


@pytest.fixture
def cog():
    return APCog(MagicMock())


async def _choices(cog, interaction, current=""):
    return [c.name for c in await APCog._forum_tag_choices(cog, interaction, current)]


async def test_a_partial_channel_still_yields_its_tags(cog):
    """The regression: the namespace value has no available_tags, so it must be resolved."""
    forum = _forum()
    names = await _choices(cog, _interaction(_partial(resolves_to=forum)))
    assert names == ["⌚ Sync", "📅 Async", "🏁 Race"]


async def test_a_partial_that_is_not_in_cache_falls_back_to_the_client(cog):
    forum = _forum()
    interaction = _interaction(_partial(resolves_to=None), cached=forum)
    assert await _choices(cog, interaction) == ["⌚ Sync", "📅 Async", "🏁 Race"]


async def test_a_full_channel_is_used_as_is(cog):
    # The command callback is handed the real channel; don't insist on resolving that.
    forum = _forum()
    interaction = _interaction(forum)
    interaction.client.get_channel = MagicMock(side_effect=AssertionError("should not be needed"))
    assert await _choices(cog, interaction) == ["⌚ Sync", "📅 Async", "🏁 Race"]


async def test_typing_filters_case_insensitively(cog):
    forum = _forum()
    assert await _choices(cog, _interaction(_partial(resolves_to=forum)), "race") == ["🏁 Race"]
    assert await _choices(cog, _interaction(_partial(resolves_to=forum)), "ASYNC") == ["📅 Async"]


async def test_matching_is_a_substring_not_a_prefix(cog):
    # Tag names often lead with an emoji, so a prefix match would suggest nothing until it's typed.
    forum = _forum()
    assert await _choices(cog, _interaction(_partial(resolves_to=forum)), "syn") == [
        "⌚ Sync", "📅 Async",
    ]


async def test_no_channel_picked_yet_suggests_nothing(cog):
    # Discord asks for suggestions before the channel option is filled in.
    assert await _choices(cog, _interaction(None)) == []


async def test_an_unresolvable_channel_suggests_nothing(cog):
    assert await _choices(cog, _interaction(_partial(resolves_to=None), cached=None)) == []


async def test_a_non_forum_channel_suggests_nothing(cog):
    text = MagicMock(spec=discord.TextChannel)
    text.id = FORUM
    assert await _choices(cog, _interaction(_partial(resolves_to=text))) == []


async def test_the_suggestion_list_respects_discords_cap(cog):
    forum = _forum(tuple(f"tag{i}" for i in range(40)))
    assert len(await _choices(cog, _interaction(_partial(resolves_to=forum)))) == 25
