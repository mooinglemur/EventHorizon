"""Audit log lines for command activity.

Every ``/ap`` invocation is logged at INFO so a running container's logs answer "who ran what,
where, and was it allowed" without a separate audit store. The formatting is pure (and unit
tested) here; the cog and bot only emit the lines.

Secrets are the one hazard: slash-command options are plain text in the log, so values are
redacted whenever the option *name* looks secret (``password``, ``token``…), whenever a
``name``/``value`` pair names a secret option (``/ap option name=server_password``), and whenever
a free-text value embeds one (``/ap say /option server_password hunter2``).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

REDACTION = "***"

# Substrings that mark an option (or a console option name) as secret-bearing.
_SECRET_MARKERS = ("password", "passwd", "secret", "token", "api_key", "apikey")
# Options that *name* another option, so their value decides whether a sibling `value` is secret.
_NAMING_PARAMS = ("name", "option")
_MAX_VALUE_LEN = 120

# A secret-looking word followed by its argument inside a free-text console line, e.g.
# "/option server_password hunter2" or "!admin login hunter2".
_SECRET_ARG = re.compile(
    r"(?i)\b((?:[\w.]*(?:password|passwd|secret|token)[\w.]*)|login)(\s+)(\S+)"
)


def is_secret_name(name: str) -> bool:
    lowered = name.lower()
    return any(marker in lowered for marker in _SECRET_MARKERS)


def redact_secrets(line: str) -> str:
    """Mask the argument following a secret-looking word in a free-text/console line."""
    return _SECRET_ARG.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTION}", line)


def format_value(value: Any) -> str:
    """Render one option value: discord objects as ``name(id)``, text redacted and truncated."""
    ident = getattr(value, "id", None)
    if ident is not None:  # discord.User / Role / Channel / Thread…
        label = getattr(value, "name", None) or getattr(value, "display_name", None)
        return f"{label}({ident})" if label else str(ident)
    if isinstance(value, str):
        text = redact_secrets(value)
    else:
        text = str(value)
    if len(text) > _MAX_VALUE_LEN:
        text = text[:_MAX_VALUE_LEN] + "…"
    return text


def format_params(params: Mapping[str, Any]) -> str:
    """``player=Foo item=Sword`` - omitting unset options, redacting secret-bearing ones."""
    supplied = {name: value for name, value in params.items() if value is not None}
    # `/ap option name=server_password value=hunter2`: the secret is in the sibling option.
    naming_secret = any(
        isinstance(value, str) and is_secret_name(value)
        for name, value in supplied.items()
        if name in _NAMING_PARAMS
    )
    parts = []
    for name, value in supplied.items():
        secret = is_secret_name(name) or (naming_secret and name == "value")
        parts.append(f"{name}={REDACTION if secret else format_value(value)}")
    return " ".join(parts)


def format_invocation(
    *,
    command: str,
    user: str,
    user_id: int | None,
    guild_id: int | None = None,
    channel_id: int | None = None,
    params: Mapping[str, Any] | None = None,
    outcome: str | None = None,
) -> str:
    """One audit line: ``/ap release player=Foo | by moo(1) guild=2 channel=3 | denied: …``."""
    rendered = format_params(params or {})
    head = f"{command} {rendered}" if rendered else command
    line = f"{head} | by {user}({user_id if user_id is not None else '-'})"
    line += f" guild={guild_id if guild_id is not None else '-'}"
    line += f" channel={channel_id if channel_id is not None else '-'}"
    if outcome:
        line += f" | {outcome}"
    return line
