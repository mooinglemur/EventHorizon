from eventhorizon.archipelago import protocol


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
    p = {"cmd": "PrintJSON", "type": "ItemSend", "item": {"flags": 1},
         "data": [{"text": "got Sword"}]}
    ev = protocol.parse_feed_event(p)
    assert ev is not None
    assert ev.type == "ItemSend" and ev.item_flags == 1 and ev.text == "got Sword"
    # non-PrintJSON and empty-text yield None
    assert protocol.parse_feed_event({"cmd": "Connected"}) is None
    assert protocol.parse_feed_event({"cmd": "PrintJSON", "data": []}) is None
