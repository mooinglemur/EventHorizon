from eventhorizon.archipelago import feed as F
from eventhorizon.archipelago.protocol import FeedEvent


def ev(t):
    return FeedEvent(type=t, text="x")


ITEM = ev("ItemSend")
CHEAT = ev("ItemCheat")
HINT = ev("Hint")
CHAT = ev("Chat")
CMD = ev("AdminCommandResult")
JOIN = ev("Join")
GOAL = ev("Goal")
COUNTDOWN = ev("Countdown")
ODD = ev("SomethingNew")  # a type this version doesn't know -> "other"

ALL_MODES = ("all", "no-commands", "no-chat", "chat-only", "progress-only")


def test_off_and_all():
    assert not any(F.event_passes("off", e) for e in (CHAT, JOIN, GOAL))
    assert all(F.event_passes("all", e) for e in (CHAT, CMD, JOIN, GOAL, ODD))


# -- unselectable categories -------------------------------------------


def test_item_events_never_pass_any_mode():
    """One per check in a busy multiworld: unreadable, and straight into Discord's rate limits."""
    for mode in ALL_MODES:
        assert not F.event_passes(mode, ITEM), mode
        assert not F.event_passes(mode, CHEAT), mode


def test_hint_events_never_pass_any_mode():
    """The server only sends hints to the slots they concern, so a spectator sees an arbitrary
    slice of the room. A partial subset is worse than none."""
    for mode in ALL_MODES:
        assert not F.event_passes(mode, HINT), mode


def test_unselectable_categories_cannot_be_named_in_a_custom_mode():
    # Not merely absent from the toggles - unselectable, so a hand-written mode can't let them in.
    for category in F.UNSELECTABLE:
        assert category not in F.ALL_CATEGORIES
        assert category not in F.CATEGORY_TOGGLES
    assert not F.event_passes(F.to_mode({"items", "hints", "chat"}), ITEM)
    assert not F.event_passes(F.to_mode({"items", "hints", "chat"}), HINT)
    assert not F.event_passes("custom:items", ITEM)
    assert not F.event_passes("custom:hints", HINT)


def test_they_do_not_leak_in_as_other():
    # "other" is the catch-all that whole-feed presets include, so these must not fall into it.
    assert F.category_of("ItemSend") not in F.ALL_CATEGORIES
    assert F.category_of("Hint") not in F.ALL_CATEGORIES
    assert F.category_of("SomethingNew") == "other"


def test_a_mode_stored_before_these_were_dropped_still_works():
    # No migration: the dead categories and the old |item_level suffix are all ignored.
    old = "custom:chat,hints,items|no_filler"
    assert F.expand(old) == {"chat"}
    assert F.event_passes(old, CHAT)
    assert not F.event_passes(old, ITEM) and not F.event_passes(old, HINT)
    assert F.describe(old) == "chat"


def test_the_old_item_level_suffix_does_not_eat_the_last_category():
    # Categories were stored sorted, so the suffix can land on one that is still live - and
    # `progress` here must survive it rather than being read as "progress|all".
    assert F.expand("custom:chat,progress|all") == {"chat", "progress"}
    assert F.event_passes("custom:chat,progress|all", GOAL)


# -- categories --------------------------------------------------------


def test_category_presets():
    assert not F.event_passes("no-commands", CMD) and F.event_passes("no-commands", CHAT)
    assert not F.event_passes("no-chat", CHAT) and F.event_passes("no-chat", GOAL)
    assert F.event_passes("chat-only", CHAT) and not F.event_passes("chat-only", GOAL)


def test_progress_only_preset():
    assert F.event_passes("progress-only", GOAL)
    assert not F.event_passes("progress-only", CHAT) and not F.event_passes("progress-only", CMD)


def test_a_countdown_is_console_output_not_progress():
    """`/countdown` broadcasts `[Server]: 9`, `[Server]: 8`... one a second. It reads like a room
    event, but it is command output, and grouping it under progress made the preset a spammy lie."""
    assert F.category_of("Countdown") == "commands"
    assert not F.event_passes("progress-only", COUNTDOWN)
    assert not F.event_passes("no-commands", COUNTDOWN)
    assert F.event_passes("all", COUNTDOWN)          # still relayed by the whole-feed preset
    assert F.event_passes(F.to_mode({"commands"}), COUNTDOWN)


def test_unknown_mode_relays_nothing():
    assert not F.event_passes("bogus", CHAT)


def test_compose_custom_filter():
    cats = F.expand("off")
    cats.add("chat")
    mode = F.to_mode(cats)
    assert mode == "custom:chat"
    assert F.event_passes(mode, CHAT) and not F.event_passes(mode, GOAL)

    cats = F.expand(mode)
    cats.add("progress")
    mode = F.to_mode(cats)
    assert F.event_passes(mode, CHAT) and F.event_passes(mode, GOAL)

    cats = F.expand(mode)
    cats.clear()
    assert F.to_mode(cats) == "off"


def test_compose_on_top_of_preset():
    cats = F.expand("all")
    cats.discard("chat")
    mode = F.to_mode(cats)
    assert not F.event_passes(mode, CHAT) and F.event_passes(mode, JOIN)


def test_describe():
    assert F.describe("off") == "off"
    assert F.describe("chat-only") == "chat-only"
    assert F.describe("custom:chat,progress") == "chat+progress"
    assert F.describe("custom:") == "off"
