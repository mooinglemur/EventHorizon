import logging
import types

from eventhorizon import audit
from eventhorizon.cogs.ap import log_command


class FakeUser:
    """Stand-in for a discord.User/Role/Channel option value (has .id and .name)."""

    def __init__(self, id: int, name: str) -> None:
        self.id = id
        self.name = name


def test_format_invocation_basic():
    line = audit.format_invocation(
        command="/ap release",
        user="moo",
        user_id=1,
        guild_id=2,
        channel_id=3,
        params={"player": "Foo"},
    )
    assert line == "/ap release player=Foo | by moo(1) guild=2 channel=3"


def test_format_invocation_outcome_and_missing_context():
    line = audit.format_invocation(
        command="/ap status", user="moo", user_id=1, outcome="denied: not privileged"
    )
    assert line == "/ap status | by moo(1) guild=- channel=- | denied: not privileged"


def test_unset_options_are_omitted():
    assert audit.format_params({"player": None, "item": "Sword"}) == "item=Sword"


def test_false_is_kept():
    # A boolean toggle explicitly set to False is meaningful; only None means "not supplied".
    assert audit.format_params({"chat": False}) == "chat=False"


def test_discord_objects_render_as_name_and_id():
    assert audit.format_params({"user": FakeUser(7, "moo")}) == "user=moo(7)"


def test_secret_option_name_is_redacted():
    assert audit.format_params({"password": "hunter2"}) == "password=***"
    assert audit.format_params({"api_key": "abc"}) == "api_key=***"


def test_option_name_value_pair_redacts_the_value():
    # /ap option name=server_password value=hunter2
    rendered = audit.format_params({"name": "server_password", "value": "hunter2"})
    assert rendered == "name=server_password value=***"


def test_option_name_value_pair_left_alone_when_not_secret():
    rendered = audit.format_params({"name": "release_mode", "value": "auto"})
    assert rendered == "name=release_mode value=auto"


def test_free_text_secret_is_redacted():
    # /ap say /option server_password hunter2
    assert audit.format_params({"text": "/option server_password hunter2"}) == (
        "text=/option server_password ***"
    )
    assert audit.redact_secrets("!admin login hunter2") == "!admin login ***"


def _fake_interaction(**namespace):
    return types.SimpleNamespace(
        command=types.SimpleNamespace(qualified_name="ap send"),
        namespace=types.SimpleNamespace(**namespace),
        user=FakeUser(1, "moo"),
        guild_id=2,
        channel_id=3,
    )


def test_log_command_pulls_options_off_the_interaction(caplog):
    with caplog.at_level(logging.INFO, logger="eventhorizon.cogs.ap"):
        log_command(_fake_interaction(player="Foo", item="Sword"))
    assert caplog.messages == ["/ap send player=Foo item=Sword | by moo(1) guild=2 channel=3"]


def test_log_command_records_denials(caplog):
    with caplog.at_level(logging.INFO, logger="eventhorizon.cogs.ap"):
        log_command(_fake_interaction(player="Foo"), outcome="denied: not privileged")
    assert caplog.messages[0].endswith("| denied: not privileged")


def test_long_values_are_truncated():
    rendered = audit.format_params({"text": "x" * 500})
    assert rendered.endswith("…")
    assert len(rendered) < 200
