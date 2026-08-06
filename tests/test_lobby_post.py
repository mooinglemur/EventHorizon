import functools
import re

from eventhorizon.db import WatchRule
from eventhorizon.lobby_api import LobbyOpenRoom
from eventhorizon.lobby_post import (
    keyword_matches,
    match_forum_tags,
    parse_keywords,
    reconcile_tags,
    render_announcement,
    render_description,
    render_room_announcement,
    render_thread_title,
    select_watch_rule,
)
from eventhorizon.lobby_post import render_lobby_post as _render

BASE = "https://ap-lobby.example"
render_lobby_post = functools.partial(_render, lobby_base_url=BASE)


def _room(**kw):
    kw.setdefault("id", "u")
    kw.setdefault("name", "Big Sync")
    kw.setdefault("description", None)
    kw.setdefault("close_date", 1783832340)  # 2026-07-12 04:59 UTC
    kw.setdefault("locked", False)
    kw.setdefault("author_id", None)
    kw.setdefault("hashtags", frozenset({"mclabsync"}))
    return LobbyOpenRoom(**kw)


# -- maintained post ---------------------------------------------------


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


def test_post_links_the_lobby_room():
    # Wrapped in <> so Discord makes it clickable without attaching a preview embed.
    body = render_lobby_post(_room(id="a8a5a548"), closed=False)
    assert f"<{BASE}/room/a8a5a548>" in body


def test_closed_post_keeps_the_link():
    body = render_lobby_post(_room(id="a8a5a548"), closed=True)
    assert f"<{BASE}/room/a8a5a548>" in body


def test_room_page_url_tolerates_a_trailing_slash():
    from eventhorizon.lobby_api import room_page_url

    assert room_page_url("https://x.test/", "u") == "https://x.test/room/u"


def test_locked_note_only_when_open():
    assert "Submissions locked" in render_lobby_post(_room(locked=True), closed=False)
    assert "Submissions locked" not in render_lobby_post(_room(locked=True), closed=True)


def test_post_mentions_the_organizer():
    body = render_lobby_post(_room(), closed=False, organizer_id=42)
    assert "Organizer: <@42>" in body


def test_post_carries_the_ap_room_once_it_exists():
    url = "https://archipelago.gg/room/abc123"
    assert f"<{url}>" in render_lobby_post(_room(room_url=url), closed=False)
    assert "archipelago.gg" not in render_lobby_post(_room(), closed=False)


def test_the_room_is_up_message_carries_the_url_and_mentions_nobody():
    # The organizer is the person who set the URL, so pinging them here reaches only them.
    url = "https://archipelago.gg/room/abc123"
    body = render_room_announcement(_room(room_url=url))
    assert url in body
    assert "<@" not in body


# -- forum tag reconciliation -----------------------------------------


def test_reconcile_adds_a_newly_earned_tag():
    final, added, removed = reconcile_tags(bot_applied=[1], desired=[1, 2], current=[1])
    assert (final, added, removed) == ([1, 2], [2], [])


def test_reconcile_removes_what_the_bot_applied_and_is_no_longer_earned():
    final, added, removed = reconcile_tags(bot_applied=[1, 2], desired=[1], current=[1, 2])
    assert (final, added, removed) == ([1], [], [2])


def test_reconcile_keeps_a_tag_a_human_added():
    # 99 was never the bot's; it survives untouched.
    final, added, removed = reconcile_tags(bot_applied=[1], desired=[1], current=[1, 99])
    assert final == [1, 99] and not added and not removed


def test_reconcile_does_not_re_add_a_tag_a_human_removed():
    # Still desired, but the bot already claimed it - so its absence is a human decision.
    final, added, removed = reconcile_tags(bot_applied=[1], desired=[1], current=[])
    assert final == [] and not added and not removed


def test_reconcile_removing_an_already_absent_tag_is_a_no_op():
    final, added, removed = reconcile_tags(bot_applied=[1], desired=[], current=[99])
    assert final == [99] and not added and not removed


def test_reconcile_from_scratch_applies_everything_desired():
    final, added, removed = reconcile_tags(bot_applied=[], desired=[1, 2], current=[])
    assert final == [1, 2] and added == [1, 2] and not removed


# -- thread title / date prefix ---------------------------------------


def test_title_is_the_room_name_by_default():
    assert render_thread_title(_room(), date_prefix=False) == "Big Sync"


def test_date_prefix_uses_the_utc_close_date():
    assert render_thread_title(_room(), date_prefix=True) == "2026-07-12 Big Sync"


def test_date_prefix_not_doubled_when_the_name_already_has_one():
    room = _room(name="2026-08-15 Big Sync")
    assert render_thread_title(room, date_prefix=True) == "2026-08-15 Big Sync"


def test_date_prefix_skipped_without_a_close_date():
    assert render_thread_title(_room(close_date=None), date_prefix=True) == "Big Sync"


def test_title_is_truncated_to_discords_limit():
    assert len(render_thread_title(_room(name="x" * 200), date_prefix=True)) == 100


def test_unnamed_room_still_gets_a_title():
    assert render_thread_title(_room(name=None), date_prefix=False) == "Archipelago lobby room"


# -- watch rule selection ---------------------------------------------

SYNC = WatchRule(hashtag="sync", channel_id=1, ping_role_id=7)
ASYNC = WatchRule(hashtag="async", channel_id=2)
RULES = {"sync": SYNC, "async": ASYNC}


def test_select_rule_picks_the_matching_one():
    assert select_watch_rule(RULES, {"sync"}) == (SYNC, ["sync"])


def test_select_rule_breaks_ties_alphabetically():
    # A room carrying both hashtags gets one thread; the choice must not depend on set ordering.
    rule, candidates = select_watch_rule(RULES, {"sync", "async"})
    assert rule is ASYNC
    assert candidates == ["async", "sync"]


def test_select_rule_ignores_unwatched_tags():
    assert select_watch_rule(RULES, {"weekly"}) == (None, [])
    assert select_watch_rule({}, {"sync"}) == (None, [])


# -- keyword parsing / matching ---------------------------------------


def test_parse_keywords_whitespace_and_commas():
    assert parse_keywords("sync async") == ("sync", "async")
    assert parse_keywords("weekly sync, sync") == ("weekly sync", "sync")


def test_parse_keywords_normalizes_and_dedupes():
    assert parse_keywords("#Sync sync  SYNC") == ("sync",)


def test_keyword_matches_bare_and_hashtagged():
    assert keyword_matches("A weekly sync run", ["sync"])
    assert keyword_matches("tagged #sync here", ["sync"])
    assert keyword_matches("SYNC in caps", ["sync"])


def test_keyword_does_not_match_inside_another_word():
    # The whole point of the word boundary: `sync` must not fire on `async`.
    assert not keyword_matches("this is an async", ["sync"])
    assert keyword_matches("this is an async", ["async"])


def test_keyword_ignores_empty_text_and_words():
    assert not keyword_matches(None, ["sync"])
    assert not keyword_matches("sync", [])


def test_match_forum_tags_scans_name_and_description():
    keywords = {20: ("async",), 10: ("sync",)}
    assert match_forum_tags(keywords, _room(name="Big Sync", description=None)) == [10]
    assert match_forum_tags(keywords, _room(name="Weekly", description="an #async run")) == [20]
    # Sorted by tag id, so the applied order is stable poll to poll.
    assert match_forum_tags(keywords, _room(name="Sync", description="#async")) == [10, 20]


def test_match_forum_tags_returns_nothing_without_a_hit():
    assert match_forum_tags({10: ("race",)}, _room()) == []


def test_match_forum_tags_respects_discords_five_tag_cap():
    keywords = {i: ("sync",) for i in range(1, 9)}
    assert match_forum_tags(keywords, _room()) == [1, 2, 3, 4, 5]


# -- announcement-channel entry ----------------------------------------


def test_announcement_is_one_compact_line():
    body = render_announcement(_room(), guild_id=55, thread_id=1234, ping_role_id=77)
    assert body == (
        "[Big Sync](<https://discord.com/channels/55/1234>) <t:1783832340:R> <@&77>"
    )


def test_announcement_without_a_role_has_no_mention():
    body = render_announcement(_room(), guild_id=55, thread_id=1234)
    assert body == "[Big Sync](<https://discord.com/channels/55/1234>) <t:1783832340:R>"


def test_announcement_without_a_close_date_has_no_time():
    body = render_announcement(_room(close_date=None), guild_id=55, thread_id=1234, ping_role_id=77)
    assert body == "[Big Sync](<https://discord.com/channels/55/1234>) <@&77>"


def test_announcement_names_an_unnamed_room():
    assert "[Archipelago lobby room]" in render_announcement(
        _room(name=None), guild_id=55, thread_id=1234
    )


def test_post_carries_the_ping_role_so_edits_cannot_drop_it():
    # The mention lives in the rendered body, not just the creation-time prefix.
    body = render_lobby_post(_room(), closed=False, ping_role_id=77)
    assert body.startswith("<@&77>\n")
    assert "<@&77>" not in render_lobby_post(_room(), closed=False)


# -- untrusted room text ------------------------------------------------

EVIL = "@everyone free stuff"
FORGED_LINK = "x](https://evil.example) [y"


def test_a_room_name_cannot_ping_from_the_post():
    body = render_lobby_post(_room(name=EVIL), closed=False)
    assert "@everyone" not in body            # zero-width space breaks the mention
    assert "@​everyone" in body


def test_a_room_name_cannot_ping_from_the_announcement():
    body = render_announcement(_room(name=EVIL), guild_id=55, thread_id=1)
    assert "@everyone" not in body


def test_a_room_name_cannot_forge_a_link_in_the_announcement():
    # The whole point of escaping brackets: without it this breaks out of [name](<url>).
    body = render_announcement(_room(name=FORGED_LINK), guild_id=55, thread_id=1)
    assert "\\[" in body and "\\]" in body
    # With escaped characters dropped, exactly one live `](` remains - the bot's own link.
    assert re.sub(r"\\.", "", body).count("](") == 1
    assert "](<https://discord.com/channels/55/1>)" in body


def test_a_room_name_carries_no_markdown():
    body = render_lobby_post(_room(name="**bold** `code` ~~strike~~"), closed=False)
    for raw in ("**bold**", "`code`", "~~strike~~"):
        assert raw not in body
    assert "\\*\\*bold\\*\\*" in body


def test_the_bots_own_mentions_still_work():
    # Escaping is applied to the untrusted name, not to the whole post.
    body = render_lobby_post(_room(name=EVIL), closed=False, organizer_id=42, ping_role_id=77)
    assert body.startswith("<@&77>\n")
    assert "Organizer: <@42>" in body


# -- description --------------------------------------------------------


def test_description_is_quoted_at_the_end_of_the_post():
    body = render_lobby_post(_room(description="Join us!"), closed=False)
    assert body.endswith(">>> Join us!")


def test_description_keeps_markdown_including_links():
    md = "**Rules** and a [guide](https://example.test/guide)"
    body = render_lobby_post(_room(description=md), closed=False)
    assert md in body


def test_description_cannot_ping():
    body = render_lobby_post(_room(description="ping @everyone and <@&123456789012345678>"),
                             closed=False)
    assert "@everyone" not in body
    assert "<@&123456789012345678>" not in body


def test_a_long_description_is_trimmed():
    body = render_description("x" * 900)
    assert body.startswith(">>> ")
    assert body.endswith("…")
    assert len(body) < 600


def test_an_empty_description_adds_nothing():
    assert render_description(None) == "" and render_description("   ") == ""
    assert ">>>" not in render_lobby_post(_room(description=None), closed=False)


def test_thread_names_are_not_escaped():
    # A thread's name is plain text to Discord; escaping would show the backslashes.
    assert render_thread_title(_room(name="**Big** Sync"), date_prefix=False) == "**Big** Sync"


def test_the_room_name_is_a_heading_on_its_own_line():
    # Discord only renders `#` as a heading at the start of a line, so the role ping - which sits
    # above it - must not run into the title.
    body = render_lobby_post(_room(), closed=False, ping_role_id=77)
    assert body.splitlines()[:2] == ["<@&77>", "# 📋 Big Sync"]
    # ...and with no ping the heading is the first line.
    assert render_lobby_post(_room(), closed=False).startswith("# 📋 Big Sync")


def test_the_closed_title_is_a_heading_too():
    assert render_lobby_post(_room(), closed=True).startswith("# 🔒 Big Sync")
