from eventhorizon.archipelago import protocol
from eventhorizon.archipelago.datapackage import GameData, NameIndex


def test_connect_packet_is_spectator():
    p = protocol.connect_packet(name="Bot", password=None, uuid="u1")
    assert p["cmd"] == "Connect"
    assert p["tags"] == ["AP", "TextOnly"]
    assert p["items_handling"] == 0
    assert p["password"] == ""
    assert p["slot_data"] is False


def test_admin_text_helpers():
    assert protocol.admin_login_text("pw") == "!admin login pw"
    assert protocol.admin_command_text("release") == "!admin /release"
    assert protocol.admin_command_text("/players") == "!admin /players"


def test_render_printjson():
    pj = {"cmd": "PrintJSON", "data": [{"text": "Hello "}, {"text": "world"}]}
    assert protocol.render_printjson(pj) == "Hello world"
    assert protocol.render_printjson({"cmd": "PrintJSON", "text": "legacy"}) == "legacy"
    assert protocol.render_printjson({"cmd": "PrintJSON"}) == ""


def test_parse_feed_event():
    p = {"cmd": "PrintJSON", "type": "Chat", "data": [{"text": "hello all"}]}
    ev = protocol.parse_feed_event(p)
    assert ev is not None
    assert ev.type == "Chat" and ev.text == "hello all"
    # non-PrintJSON and empty-text yield None
    assert protocol.parse_feed_event({"cmd": "Connected"}) is None
    assert protocol.parse_feed_event({"cmd": "PrintJSON", "data": []}) is None


# -- resolving the numbers in a PrintJSON ------------------------------


def _names():
    return NameIndex(
        players={1: "Zelda", 2: "Link"},
        slot_games={1: "Ocarina of Time", 2: "A Link to the Past"},
        games={
            "Ocarina of Time": GameData(items={60022: "Progressive Sword"},
                                        locations={67001: "Kokiri Sword Chest"}),
            "A Link to the Past": GameData(items={84000: "Moon Pearl"}, locations={}),
        },
    )


def _sent(**over):
    """The shape of an ItemSend line: ids everywhere, with `player` naming the owning slot."""
    segments = [
        {"type": "player_id", "text": "1"},
        {"text": " sent "},
        {"type": "item_id", "text": "60022", "player": 1},
        {"text": " to "},
        {"type": "player_id", "text": "2"},
        {"text": " ("},
        {"type": "location_id", "text": "67001", "player": 1},
        {"text": ")"},
    ]
    return {"cmd": "PrintJSON", "type": "ItemSend", "data": segments, **over}


def test_ids_render_as_numbers_without_a_name_index():
    assert protocol.render_printjson(_sent()) == "1 sent 60022 to 2 (67001)"


def test_ids_resolve_to_names():
    text = protocol.render_printjson(_sent(), _names())
    assert text == "Zelda sent Progressive Sword to Link (Kokiri Sword Chest)"


def test_an_unknown_id_keeps_its_number():
    # Better a line with a number in it than no line, or a wait for a package that may not come.
    segments = [{"type": "player_id", "text": "9"}, {"text": " got "},
                {"type": "item_id", "text": "999999", "player": 9}]
    text = protocol.render_printjson({"cmd": "PrintJSON", "data": segments}, _names())
    assert text == "9 got 999999"


def test_an_item_id_without_an_owner_is_searched_for():
    # `player` is the authority (ids are only unique within a game) but it isn't always sent.
    segments = [{"type": "item_id", "text": "84000"}]
    assert protocol.render_printjson({"cmd": "PrintJSON", "data": segments}, _names()) == "Moon Pearl"


def test_the_owning_game_wins_over_a_coincidental_match():
    names = NameIndex(
        slot_games={1: "B"},
        games={"A": GameData(items={7: "A's Item"}), "B": GameData(items={7: "B's Item"})},
    )
    segments = [{"type": "item_id", "text": "7", "player": 1}]
    assert protocol.render_printjson({"cmd": "PrintJSON", "data": segments}, names) == "B's Item"


def test_already_named_segments_are_left_alone():
    segments = [{"type": "player_name", "text": "Guest"}, {"text": " said "},
                {"type": "item_name", "text": "Bombs"}]
    assert protocol.render_printjson({"cmd": "PrintJSON", "data": segments}, _names()) == (
        "Guest said Bombs"
    )


def test_feed_event_text_is_resolved():
    ev = protocol.parse_feed_event(_sent(type="Hint"), _names())
    assert ev is not None and "Progressive Sword" in ev.text


# -- room metadata off the handshake -----------------------------------


def test_room_metadata_reads_the_checksums():
    info = {"cmd": "RoomInfo", "datapackage_checksums": {"Ocarina of Time": "abc", "Bad": 7}}
    assert protocol.room_metadata(info) == {"Ocarina of Time": "abc"}
    assert protocol.room_metadata({"cmd": "RoomInfo"}) == {}


def test_slot_maps_prefer_the_alias():
    # The alias is what the room itself calls that player, so it's what the feed should.
    connected = {
        "players": [
            {"team": 0, "slot": 1, "name": "Player1", "alias": "Zelda"},
            {"team": 0, "slot": 2, "name": "Link"},
            {"team": 0, "slot": 3},              # malformed - skipped, not fatal
        ],
        "slot_info": {"1": {"game": "Ocarina of Time"}, "2": {"game": "ALTTP"}, "x": {"game": "?"}},
    }
    players, games = protocol.slot_maps(connected)
    assert players == {1: "Zelda", 2: "Link"}
    assert games == {1: "Ocarina of Time", 2: "ALTTP"}


def test_slot_maps_tolerate_an_empty_connected():
    assert protocol.slot_maps({"cmd": "Connected"}) == ({}, {})


def test_get_data_package_is_always_scoped():
    # Unscoped, the server returns every game it knows - megabytes nobody asked for.
    packet = protocol.get_data_package_packet(["A", "B"])
    assert packet == {"cmd": "GetDataPackage", "games": ["A", "B"]}
