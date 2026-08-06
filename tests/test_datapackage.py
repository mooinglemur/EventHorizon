"""The (game, checksum) data package cache and the per-room name index."""

import json

from eventhorizon.archipelago.datapackage import (
    DataPackageStore,
    GameData,
    NameIndex,
    parse_game_data,
)

RAW = {
    "item_name_to_id": {"Sword": 1, "Shield": 2},
    "location_name_to_id": {"Chest": 10},
    "checksum": "abc",
}


# -- parsing -----------------------------------------------------------


def test_tables_are_reversed_to_id_lookup():
    # The wire format is name -> id; every lookup we do goes the other way.
    data = parse_game_data(RAW)
    assert data.items == {1: "Sword", 2: "Shield"}
    assert data.locations == {10: "Chest"}


def test_malformed_entries_are_skipped_not_fatal():
    # One bad row shouldn't cost the room every other name in the game.
    data = parse_game_data({"item_name_to_id": {"Good": 1, "Bad": "x", 7: 2, "Bool": True}})
    assert data.items == {1: "Good"}


def test_junk_input_yields_empty_tables():
    assert parse_game_data(None) == GameData()
    assert parse_game_data({"item_name_to_id": "nope"}) == GameData()


# -- the cache ---------------------------------------------------------


def test_a_miss_then_a_hit():
    store = DataPackageStore()
    assert store.get("OoT", "v1") is None
    store.put("OoT", "v1", RAW)
    assert store.get("OoT", "v1").items == {1: "Sword", 2: "Shield"}


def test_a_new_checksum_is_a_different_entry():
    """The checksum makes this a content address: a hit is current, a stale entry is never asked for."""
    store = DataPackageStore()
    store.put("OoT", "v1", RAW)
    assert store.get("OoT", "v2") is None
    assert store.missing({"OoT": "v2"}) == ["OoT"]


def test_missing_lists_only_what_must_be_fetched():
    store = DataPackageStore()
    store.put("OoT", "v1", RAW)
    assert store.missing({"OoT": "v1", "ALTTP": "v9", "SM": "v3"}) == ["ALTTP", "SM"]  # sorted
    assert store.missing({"OoT": "v1"}) == []


def test_the_cache_survives_a_restart(tmp_path):
    store = DataPackageStore(tmp_path)
    store.put("OoT", "v1", RAW)
    # A fresh process, same directory: no refetch.
    assert DataPackageStore(tmp_path).get("OoT", "v1").items == {1: "Sword", 2: "Shield"}
    assert DataPackageStore(tmp_path).missing({"OoT": "v1"}) == []


def test_a_game_name_cannot_escape_the_cache_directory(tmp_path):
    store = DataPackageStore(tmp_path)
    store.put("../../etc/evil", "v1/../..", RAW)
    written = list(tmp_path.iterdir())
    assert len(written) == 1 and written[0].parent == tmp_path
    assert "/" not in written[0].name


def test_a_corrupt_cache_file_is_ignored(tmp_path):
    store = DataPackageStore(tmp_path)
    store.put("OoT", "v1", RAW)
    for path in tmp_path.iterdir():
        path.write_text("{ this is not json")
    # A truncated file means refetch, not a crash.
    assert DataPackageStore(tmp_path).get("OoT", "v1") is None


def test_an_unwritable_directory_degrades_to_memory_only(tmp_path):
    blocked = tmp_path / "file"
    blocked.write_text("not a directory")
    store = DataPackageStore(blocked / "cache")
    store.put("OoT", "v1", RAW)
    assert store.get("OoT", "v1").items == {1: "Sword"} | {2: "Shield"}   # memory still works


def test_what_is_written_is_what_arrived(tmp_path):
    # Stored raw, so a later version of the parser can read old files.
    DataPackageStore(tmp_path).put("OoT", "v1", RAW)
    written = json.loads(next(iter(tmp_path.iterdir())).read_text())
    assert written == RAW


# -- the per-room index ------------------------------------------------


def _index():
    return NameIndex(
        players={1: "Zelda"},
        slot_games={1: "OoT"},
        games={"OoT": GameData(items={5: "Sword"}, locations={7: "Chest"})},
    )


def test_lookups_resolve():
    index = _index()
    assert index.player_name(1) == "Zelda"
    assert index.item_name(5, 1) == "Sword"
    assert index.location_name(7, 1) == "Chest"


def test_ids_may_arrive_as_strings():
    index = _index()
    assert index.player_name("1") == "Zelda"
    assert index.item_name("5", "1") == "Sword"


def test_unknown_ids_resolve_to_nothing():
    index = _index()
    assert index.player_name(99) is None
    assert index.item_name(99, 1) is None
    assert index.item_name("not a number", 1) is None
    assert index.player_name(None) is None


def test_an_unowned_id_falls_back_to_scanning_every_game():
    index = NameIndex(games={"A": GameData(items={5: "Sword"})})
    assert index.item_name(5, None) == "Sword"
    assert index.item_name(5, 42) == "Sword"   # slot we know nothing about
