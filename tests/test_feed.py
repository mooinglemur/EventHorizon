from eventhorizon.archipelago import feed as F
from eventhorizon.archipelago.protocol import FeedEvent


def ev(t, flags=None):
    return FeedEvent(type=t, text="x", item_flags=flags)


PROG = ev("ItemSend", F.PROGRESSION)
USEFUL = ev("ItemSend", F.USEFUL)
FILLER = ev("ItemSend", 0)
CHAT = ev("Chat")
CMD = ev("AdminCommandResult")
HINT = ev("Hint")


def test_off_and_all():
    assert not any(F.event_passes("off", e) for e in (PROG, CHAT, FILLER))
    assert all(F.event_passes("all", e) for e in (PROG, USEFUL, FILLER, CHAT, CMD, HINT))


def test_item_importance_presets():
    assert F.event_passes("no-filler", PROG) and not F.event_passes("no-filler", FILLER)
    assert F.event_passes("no-filler", CHAT)
    assert F.event_passes("progression", PROG)
    assert not F.event_passes("progression", USEFUL) and not F.event_passes("progression", FILLER)
    assert F.event_passes("progression", CHAT)  # non-item categories still pass


def test_category_presets():
    assert not F.event_passes("no-commands", CMD) and F.event_passes("no-commands", CHAT)
    assert not F.event_passes("no-chat", CHAT) and F.event_passes("no-chat", PROG)
    assert F.event_passes("chat-only", CHAT) and not F.event_passes("chat-only", PROG)


def test_unknown_mode_relays_nothing():
    assert not F.event_passes("bogus", CHAT)


def test_compose_custom_filter():
    # off -> +chat
    cats, level = F.expand("off")
    cats.add("chat")
    m = F.to_mode(cats, level)
    assert m == "custom:chat|all"
    assert F.event_passes(m, CHAT) and not F.event_passes(m, PROG)
    # +items, item_level no_filler
    cats, level = F.expand(m)
    cats.add("items")
    m = F.to_mode(cats, "no_filler")
    assert F.event_passes(m, CHAT) and F.event_passes(m, USEFUL) and not F.event_passes(m, FILLER)
    # remove all categories collapses to off
    cats, level = F.expand(m)
    cats.clear()
    assert F.to_mode(cats, level) == "off"


def test_compose_on_top_of_preset():
    cats, level = F.expand("all")
    cats.discard("chat")
    m = F.to_mode(cats, level)
    assert not F.event_passes(m, CHAT) and F.event_passes(m, ev("Join"))


def test_describe():
    assert F.describe("off") == "off"
    assert F.describe("no-filler") == "no-filler"
    assert "items" in F.describe("custom:chat,items|no_filler")
