import functools
import re

from eventhorizon.db import WatchRule
from eventhorizon.lobby_api import LobbyOpenRoom
from eventhorizon.lobby_post import (
    DESCRIPTION_LIMIT,
    DISCORD_MESSAGE_LIMIT,
    clip,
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


def _titled(name, close_date=1783832340):
    return render_thread_title(_room(name=name, close_date=close_date), date_prefix=True)


def test_title_is_the_room_name_with_the_prefix_off():
    assert render_thread_title(_room(name="2026-08-15 Big Sync"), date_prefix=False) == (
        "2026-08-15 Big Sync"
    )


# Step 1: a well-formed date at the start is the bot's - it moves into the prefix.


def test_a_leading_date_moves_into_the_prefix():
    assert _titled("2026-08-15 Big Sync") == "[2026-08-15] Big Sync"


def test_leading_date_accepts_every_separator_and_brackets():
    for name in ("2026-08-15", "2026/08/15", "2026.08.15", "[2026-08-15]", "[2026/08/15]"):
        assert _titled(f"{name} Big Sync") == "[2026-08-15] Big Sync"


def test_leading_date_takes_its_trailing_separator_with_it():
    assert _titled("2026-08-15 - Big Sync") == "[2026-08-15] Big Sync"
    assert _titled("[2026-08-15]: Big Sync") == "[2026-08-15] Big Sync"
    assert _titled("2026.08.15 — Big Sync") == "[2026-08-15] Big Sync"


def test_a_name_that_is_only_a_date_leaves_no_trailing_space():
    assert _titled("2026-08-15") == "[2026-08-15]"


def test_an_unbalanced_bracket_is_not_a_leading_date():
    # `[2026-08-15` isn't the step-1 form, so the date is read in place (step 2) and stays put.
    assert _titled("[2026-08-15 Big Sync") == "[2026-08-15] [2026-08-15 Big Sync"


# Step 2: the same form written mid-name is the organiser's text and stays.


def test_a_date_inside_the_name_is_used_but_not_removed():
    assert _titled("Big Sync 2026-08-15") == "[2026-08-15] Big Sync 2026-08-15"


def test_an_impossible_date_is_not_a_hit():
    # 2026-13-45 fails every step, so the close date decides.
    assert _titled("2026-13-45 Big Sync") == "[2026-07-12] 2026-13-45 Big Sync"


def test_the_search_carries_on_past_an_impossible_date():
    # A step keeps looking after a match that isn't a real date, rather than giving up on the step.
    assert _titled("2026-13-45 then 2026-08-15") == "[2026-08-15] 2026-13-45 then 2026-08-15"


# Step 3: leading zeros left off. Still used, never removed.


def test_a_zero_stripped_date_is_used_in_place():
    assert _titled("2026-8-9 Big Sync") == "[2026-08-09] 2026-8-9 Big Sync"
    assert _titled("Big Sync 2026/8/9") == "[2026-08-09] Big Sync 2026/8/9"


# Step 4: a bare day/month pair, read whichever way lands nearest the close.


def test_day_month_pair_is_read_the_way_that_lands_nearest_the_close():
    # Close is 2026-07-12, so 13-7 is day-first and 7/13 is month-first - both 2026-07-13.
    assert _titled("13-7 Big Sync") == "[2026-07-13] 13-7 Big Sync"
    assert _titled("7/13 Big Sync") == "[2026-07-13] 7/13 Big Sync"


def test_day_month_pair_accepts_a_written_year():
    assert _titled("13-7-2026 Big Sync") == "[2026-07-13] 13-7-2026 Big Sync"
    assert _titled("13-7-26 Big Sync") == "[2026-07-13] 13-7-26 Big Sync"


def test_a_day_month_pair_far_from_the_close_is_not_a_date():
    # `Seed 3-1` reads exactly like a date; the close date wins instead of back-dating six months.
    assert _titled("Seed 3-1 race") == "[2026-07-12] Seed 3-1 race"
    assert _titled("Big Sync 13-7-2025") == "[2026-07-12] Big Sync 13-7-2025"


def test_a_far_off_pair_does_not_stop_the_search_for_a_near_one():
    assert _titled("Seed 3-1 on 13-7") == "[2026-07-13] Seed 3-1 on 13-7"


def test_a_yearless_pair_can_resolve_into_the_next_year():
    close = 1798761540  # 2026-12-31 23:59 UTC
    assert _titled("1-2 New Year", close_date=close) == "[2027-01-02] 1-2 New Year"


# Step 5, and the edges.


def test_the_close_date_is_the_fallback():
    assert _titled("Big Sync") == "[2026-07-12] Big Sync"


def test_without_a_close_date_only_a_written_date_can_prefix():
    assert _titled("2026-08-15 Big Sync", close_date=None) == "[2026-08-15] Big Sync"
    assert _titled("13-7 Big Sync", close_date=None) == "13-7 Big Sync"
    assert _titled("Big Sync", close_date=None) == "Big Sync"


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


def test_parse_keywords_keeps_the_admins_spelling():
    # Not normalized: the '#' is meaningful and the case is theirs to pick.
    assert parse_keywords("#ioniumsync Medium") == ("#ioniumsync", "Medium")


def test_parse_keywords_dedupes_case_insensitively_but_keeps_the_hash_apart():
    # Whichever spelling came first is the one kept, and later ones fold into it either way.
    assert parse_keywords("sync  SYNC") == ("sync",)
    assert parse_keywords("SYNC  sync  Sync") == ("SYNC",)
    # `#sync` and `sync` are different rules, so both survive.
    assert parse_keywords("#Sync sync") == ("#Sync", "sync")


def test_parse_keywords_drops_a_lone_hash():
    # It would otherwise fire on any stray '#' in a description.
    assert parse_keywords("# ## #sync") == ("#sync",)


def test_a_bare_keyword_matches_with_or_without_the_hash():
    assert keyword_matches("A weekly sync run", ["sync"])
    assert keyword_matches("tagged #sync here", ["sync"])
    assert keyword_matches("SYNC in caps", ["sync"])


def test_a_hashtagged_keyword_requires_the_hash():
    # The admin asked for '#ioniumsync', so the bare word is not a match.
    assert keyword_matches("an #ioniumsync room", ["#ioniumsync"])
    assert not keyword_matches("an ioniumsync room", ["#ioniumsync"])
    assert keyword_matches("an #IONIUMSYNC room", ["#ioniumsync"])  # still case-insensitive


def test_a_hashtagged_keyword_does_not_match_mid_hashtag():
    assert not keyword_matches("tagged ##sync", ["#sync"])
    assert not keyword_matches("tagged #weeklysync", ["#sync"])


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


def _announce(room=None, **kw):
    kw.setdefault("guild_id", 55)
    kw.setdefault("thread_id", 1234)
    kw.setdefault("date_prefix", False)
    return render_announcement(room or _room(), **kw)


def test_announcement_is_one_compact_line():
    body = _announce(organizer_id=42, ping_role_id=77)
    assert body == (
        "[Big Sync](<https://discord.com/channels/55/1234>) closes <t:1783832340:R> "
        "organized by <@42> - <@&77>"
    )


def test_announcement_states_the_thread_title_with_the_date_outside_the_link():
    # Discord does not process backslash escapes inside link text, so an escaped `\[date\]` in
    # there would show its backslashes. Outside the link the brackets are plain text.
    body = _announce(date_prefix=True)
    assert body.startswith("[2026-07-12] [Big Sync](<https://discord.com/channels/55/1234>)")
    assert "\\[" not in body


def test_announcement_has_no_date_when_the_guild_turned_it_off():
    assert _announce().startswith("[Big Sync](<https://discord.com/channels/55/1234>)")


def test_a_closed_room_says_closed():
    assert "closed <t:1783832340:R>" in _announce(closed=True)
    assert "closes" not in _announce(closed=True)


def test_a_reopened_room_says_closes_again():
    # Nothing latches: the wording is rendered from the flag every time, so reopening reverts it.
    assert "closes <t:1783832340:R>" in _announce(closed=False)


def test_announcement_without_a_role_has_no_mention():
    body = _announce()
    assert body == "[Big Sync](<https://discord.com/channels/55/1234>) closes <t:1783832340:R>"


def test_announcement_without_an_organizer_omits_the_credit():
    assert "organized by" not in _announce()


def test_the_dash_only_appears_between_two_mentions():
    # Nothing to separate when only one of them is there.
    assert _announce(ping_role_id=77).endswith("<t:1783832340:R> <@&77>")
    assert _announce(organizer_id=42).endswith("organized by <@42>")


def test_announcement_without_a_close_date_has_no_time_or_verb():
    body = _announce(_room(close_date=None), ping_role_id=77)
    assert body == "[Big Sync](<https://discord.com/channels/55/1234>) <@&77>"


def test_announcement_names_an_unnamed_room():
    assert "[Archipelago lobby room]" in _announce(_room(name=None))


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
    assert "@\u200beveryone" in body


def test_a_room_name_cannot_ping_from_the_announcement():
    # The title is the room's name with a prefix, so it is just as untrusted.
    body = _announce(_room(name=EVIL), thread_id=1)
    assert "@everyone" not in body


def test_a_room_name_cannot_forge_a_link_in_the_announcement():
    # The whole point of escaping brackets: without it this breaks out of [name](<url>).
    body = _announce(_room(name=FORGED_LINK), thread_id=1)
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
    body = render_description("x" * (DESCRIPTION_LIMIT + 400))
    assert body.startswith(">>> ")
    assert body.endswith("…")
    assert len(body) <= DESCRIPTION_LIMIT + len(">>> ") + 1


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


# -- the post fits in a Discord message --------------------------------


def _fat_room(**kw):
    """Every unbounded part pushed at once: escaped name, many hashtags, mention-heavy blurb."""
    kw.setdefault("name", "*" * 200)                       # escaping doubles this
    kw.setdefault("description", "@everyone " * 100)       # each mention gains a zero-width space
    kw.setdefault("hashtags", frozenset(f"hashtag{i:02d}" for i in range(20)))
    kw.setdefault("room_url", "https://archipelago.gg/room/" + "z" * 40)
    return _room(**kw)


def _fat_post(room):
    return render_lobby_post(room, closed=False, organizer_id=123456789012345678,
                             ping_role_id=987654321098765432)


def test_a_maximal_post_still_fits():
    # Over 2000 the API rejects the whole send, so the post wouldn't appear at all.
    assert len(_fat_post(_fat_room())) <= DISCORD_MESSAGE_LIMIT


def test_the_blurb_is_what_gives_way():
    # It is last and trimmable; everything above carries the facts people need.
    room = _fat_room(hashtags=frozenset(f"mediumlengthhashtag{i:02d}" for i in range(30)))
    body = _fat_post(room)
    assert len(body) <= DISCORD_MESSAGE_LIMIT
    assert body.endswith("…") and ">>> " in body     # trimmed, but still present
    assert "🔗" in body and "Closes" in body          # the header survived intact


def test_an_oversized_header_alone_is_still_sendable():
    # A room may carry any number of hashtags; the blurb dropping out isn't always enough.
    room = _fat_room(hashtags=frozenset(f"reallylonghashtagname{i:03d}" for i in range(60)))
    body = _fat_post(room)
    assert len(body) <= DISCORD_MESSAGE_LIMIT
    assert ">>>" not in body, "the blurb should be dropped before the header is clipped"


def test_a_clip_never_leaves_a_dangling_escape():
    # A trailing backslash would escape the ellipsis instead of being one.
    room = _fat_room(hashtags=frozenset(f"tag{i:04d}" for i in range(300)))
    assert not _fat_post(room).rstrip("…").endswith("\\")


def test_an_ordinary_room_is_untouched():
    body = _fat_post(_room(description="A friendly weekly sync."))
    assert body.endswith("A friendly weekly sync.")


def test_clip_leaves_short_text_alone():
    assert clip("short", 100) == "short"
    assert clip("exact", 5) == "exact"


def test_clip_ellipsises_what_it_cuts():
    assert clip("abcdefgh", 5) == "abcd…"
    assert len(clip("x" * 900, 100)) == 100


def test_clip_never_leaves_a_backslash_escaping_the_ellipsis():
    # The cut lands right after a `\`, which would escape the "…" instead of being one.
    assert clip("ab\\cd", 4) == "ab…"


def test_clip_with_no_room_yields_nothing():
    assert clip("anything", 0) == ""

