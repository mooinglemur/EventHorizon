"""Feed relay filtering: decide whether a room event should be posted into the thread.

A filter has two axes:
  * categories - which kinds of events pass: items / hints / chat / joins / progress / commands
    (plus "other" for unrecognized types, included only by whole-feed presets).
  * item importance - for item events, filter by the item's flags (progression/useful/trap/filler).

``feed_mode`` (stored per thread) is one of:
  * ``"off"``                       - relay nothing (default)
  * a preset name (see PRESET_CHOICES)
  * ``"custom:<cat,cat,...>|<level>"`` - an explicit, composable filter built via /ap feed toggles
"""

from __future__ import annotations

from .protocol import FeedEvent

# Item flag bits (Archipelago NetworkItem.flags).
PROGRESSION = 0b001
USEFUL = 0b010
TRAP = 0b100
# filler == flags 0 (no bits set)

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
    "Countdown": "progress",
    "CommandResult": "commands",
    "AdminCommandResult": "commands",
    "Tutorial": "commands",
}
ALL_CATEGORIES = set(_CATEGORY.values()) | {"other"}

# Categories exposed as /ap feed toggles (not "other" - that's an implicit catch-all).
CATEGORY_TOGGLES = ["items", "hints", "chat", "joins", "progress", "commands"]

# (value, label) for the item-importance choice.
ITEM_LEVEL_CHOICES: list[tuple[str, str]] = [
    ("all", "all items"),
    ("no_filler", "no filler"),
    ("progression", "progression only"),
]
_ITEM_LEVELS = {v for v, _ in ITEM_LEVEL_CHOICES}

# preset -> (allowed categories | None for all, item level)
_PRESETS: dict[str, tuple[set[str] | None, str]] = {
    "all": (None, "all"),
    "no-filler": (None, "no_filler"),
    "progression": (None, "progression"),
    "no-commands": (ALL_CATEGORIES - {"commands"}, "all"),
    "no-chat": (ALL_CATEGORIES - {"chat"}, "all"),
    "chat-only": ({"chat"}, "all"),
}

# (value, label) for the /ap feed preset choice.
PRESET_CHOICES: list[tuple[str, str]] = [
    ("off", "off (no relay)"),
    ("all", "all activity"),
    ("no-filler", "no filler items"),
    ("progression", "progression items only"),
    ("no-commands", "no command output"),
    ("no-chat", "no chat"),
    ("chat-only", "chat only"),
]

DEFAULT_MODE = "off"
_CUSTOM_PREFIX = "custom:"


def category_of(event_type: str) -> str:
    return _CATEGORY.get(event_type, "other")


def expand(mode: str) -> tuple[set[str], str]:
    """Resolve any mode to its (categories, item_level). ``off``/unknown → no categories."""
    if mode.startswith(_CUSTOM_PREFIX):
        body = mode[len(_CUSTOM_PREFIX):]
        cats_part, _, level = body.partition("|")
        cats = {c for c in cats_part.split(",") if c in ALL_CATEGORIES}
        return cats, (level if level in _ITEM_LEVELS else "all")
    cfg = _PRESETS.get(mode)
    if cfg is None:
        return set(), "all"  # off / unknown
    categories, level = cfg
    return (set(ALL_CATEGORIES) if categories is None else set(categories)), level


def to_mode(categories: set[str], item_level: str) -> str:
    """Serialize a category set + item level to a stored mode (empty categories → 'off')."""
    cats = {c for c in categories if c in ALL_CATEGORIES}
    if not cats:
        return "off"
    level = item_level if item_level in _ITEM_LEVELS else "all"
    return f"{_CUSTOM_PREFIX}{','.join(sorted(cats))}|{level}"


def describe(mode: str) -> str:
    """Human-readable summary of a mode for confirmations / status."""
    if mode == "off":
        return "off"
    if mode in _PRESETS:
        return mode
    cats, level = expand(mode)
    if not cats:
        return "off"
    summary = "+".join(sorted(cats))
    if "items" in cats and level != "all":
        summary += f" (items: {level})"
    return summary


def event_passes(mode: str, event: FeedEvent) -> bool:
    """True if ``event`` should be relayed under ``mode``. Unknown modes relay nothing (safe)."""
    if mode == "off":
        return False
    categories, item_level = expand(mode)
    if not categories:
        return False
    cat = category_of(event.type)
    if cat not in categories:
        return False
    if cat == "items":
        return _item_passes(item_level, event.item_flags)
    return True


def _item_passes(level: str, flags: int | None) -> bool:
    flags = flags or 0
    if level == "no_filler":
        return flags != 0
    if level == "progression":
        return bool(flags & PROGRESSION)
    return True  # "all"
