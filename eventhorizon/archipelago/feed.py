"""Feed relay filtering: decide whether a room event should be posted into the thread.

A filter is a set of **categories** - which kinds of event pass: chat / joins / progress / commands
(plus "other" for unrecognized types, included only by whole-feed presets).

``feed_mode`` (stored per thread) is one of:
  * ``"off"``                  - relay nothing (default)
  * a preset name (see PRESET_CHOICES)
  * ``"custom:<cat,cat,...>"`` - an explicit, composable filter built via /ap feed toggles

Two kinds of event are **never relayed**, and are unselectable rather than merely off by default -
see ``UNSELECTABLE``. Both would otherwise be reachable through the "other" catch-all that the
whole-feed presets include, so they are dropped at ``category_of`` instead: their category is
absent from ``ALL_CATEGORIES``, and no preset, toggle or hand-written mode can name it.

Modes stored before either removal (``custom:hints,items,chat|no_filler``) still parse - unknown
categories and the old item-level suffix are all ignored - so nothing needs migrating.
"""

from __future__ import annotations

from .protocol import FeedEvent

# PrintJSON 'type' → category. Unknown/empty types fall through to "other".
_CATEGORY: dict[str, str] = {
    "ItemSend": "items",
    "ItemCheat": "items",
    "Hint": "hints",
    "Chat": "chat",
    "ServerChat": "chat",
    "Join": "joins",
    "Part": "joins",
    "TagsChanged": "joins",
    "Goal": "progress",
    "Release": "progress",
    "Collect": "progress",
    "CommandResult": "commands",
    "AdminCommandResult": "commands",
    "Tutorial": "commands",
    # A `[Server]:` broadcast from the /countdown console command - and one message *per second*
    # for its whole duration. Console output, not room progress, however much it reads like an
    # event: grouping it under "progress" made `progress-only` a spammy lie.
    "Countdown": "commands",
}

# Categories no filter can name. Not a matter of taste - each is relayable in principle and
# useless in practice:
#
#   items - one event per check. A busy multiworld emits thousands over a run, far past Discord's
#           rate limits, and unreadable in a thread even if they fit.
#   hints - the server only sends hint messages to the slots a hint *concerns* (MultiServer's
#           ``notify_hints``), so a spectator sees whichever slice belongs to the slot it happens
#           to ride on. Seeing them all means subscribing to ``_read_hints_<team>_<slot>`` for
#           every slot, per connection, and de-duplicating whole-list snapshots - deliberately not
#           done. A partial, arbitrary subset is worse than none.
UNSELECTABLE = frozenset({"items", "hints"})

ALL_CATEGORIES = (set(_CATEGORY.values()) - UNSELECTABLE) | {"other"}

# Categories exposed as /ap feed toggles (not "other" - that's an implicit catch-all).
CATEGORY_TOGGLES = ["chat", "joins", "progress", "commands"]

# preset -> allowed categories (None = all of them)
_PRESETS: dict[str, set[str] | None] = {
    "all": None,
    "no-commands": ALL_CATEGORIES - {"commands"},
    "no-chat": ALL_CATEGORIES - {"chat"},
    "chat-only": {"chat"},
    "progress-only": {"progress"},
}

# (value, label) for the /ap feed preset choice.
PRESET_CHOICES: list[tuple[str, str]] = [
    ("off", "off (no relay)"),
    ("all", "all activity"),
    ("no-commands", "no command output"),
    ("no-chat", "no chat"),
    ("chat-only", "chat only"),
    ("progress-only", "goals, releases and collects only"),
]

DEFAULT_MODE = "off"
_CUSTOM_PREFIX = "custom:"


def category_of(event_type: str) -> str:
    return _CATEGORY.get(event_type, "other")


def expand(mode: str) -> set[str]:
    """Resolve any mode to its category set. ``off``/unknown → empty.

    Tolerant of modes written before item filtering was removed: an ``|item_level`` suffix is
    discarded and any category that is no longer selectable (``items``) drops out here.
    """
    if mode.startswith(_CUSTOM_PREFIX):
        cats_part, _, _old_item_level = mode[len(_CUSTOM_PREFIX):].partition("|")
        return {c for c in cats_part.split(",") if c in ALL_CATEGORIES}
    categories = _PRESETS.get(mode, ...)
    if categories is ...:
        return set()  # off / unknown
    return set(ALL_CATEGORIES) if categories is None else set(categories)


def to_mode(categories: set[str]) -> str:
    """Serialize a category set to a stored mode (empty categories → 'off')."""
    cats = {c for c in categories if c in ALL_CATEGORIES}
    return f"{_CUSTOM_PREFIX}{','.join(sorted(cats))}" if cats else "off"


def describe(mode: str) -> str:
    """Human-readable summary of a mode for confirmations / status."""
    if mode == "off":
        return "off"
    if mode in _PRESETS:
        return mode
    cats = expand(mode)
    return "+".join(sorted(cats)) if cats else "off"


def event_passes(mode: str, event: FeedEvent) -> bool:
    """True if ``event`` should be relayed under ``mode``. Unknown modes relay nothing (safe)."""
    if mode == "off":
        return False
    categories = expand(mode)
    return bool(categories) and category_of(event.type) in categories
