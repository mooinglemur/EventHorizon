"""Runtime configuration loaded from the environment (.env).

Secrets/deployment config (Discord token, lobby API key, privileged roles) come from the
environment. Persistent *state* - the sqlite database and the encryption key - lives under a single
data directory (``EVENTHORIZON_DATA_DIR``, default ``./data``) so a container needs only one mount.
The Fernet key is generated and persisted there on first run, so there's no key to manage by hand.
Durable bot state (bindings, per-guild settings) lives in PostgreSQL (``DATABASE_URL``).
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path

from cryptography.fernet import Fernet
from dotenv import load_dotenv

_DEFAULT_DATA_DIR = "data"
_FERNET_KEY_FILE = "fernet.key"
_LOG_LEVELS = ("CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG")


def _csv_ints(raw: str | None) -> frozenset[int]:
    if not raw:
        return frozenset()
    out: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if part:
            out.add(int(part))
    return frozenset(out)


def _int_env(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc


def _log_level_env(name: str, default: str) -> str:
    """Validate a level name here so a typo fails at startup, not silently at INFO."""
    raw = (os.environ.get(name) or "").strip().upper()
    if not raw:
        return default
    if raw not in _LOG_LEVELS:
        raise ConfigError(f"{name} must be one of {', '.join(_LOG_LEVELS)}, got {raw!r}")
    return raw


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or malformed."""


@dataclass(frozen=True)
class Config:
    discord_token: str
    super_admin_ids: frozenset[int]
    forum_channel_ids: frozenset[int]

    lobby_api_base: str
    lobby_api_key: str | None
    lobby_poll_seconds: int  # how often to poll the lobby for open rooms; 0 disables the watcher

    fernet_key: str

    data_dir: str
    database_url: str
    bot_slot_name: str
    log_level: str  # root logger level; DEBUG also turns on discord.py's own chatter

    @classmethod
    def load(cls, *, dotenv: bool = True) -> "Config":
        if dotenv:
            load_dotenv()

        token = os.environ.get("DISCORD_TOKEN", "").strip()
        if not token:
            raise ConfigError("DISCORD_TOKEN is required")

        database_url = os.environ.get("DATABASE_URL", "").strip()
        if not database_url:
            raise ConfigError(
                "DATABASE_URL is required, e.g. "
                "postgresql://eventhorizon:<password>@db:5432/eventhorizon"
            )

        data_dir = Path(
            os.environ.get("EVENTHORIZON_DATA_DIR", _DEFAULT_DATA_DIR).strip() or _DEFAULT_DATA_DIR
        )
        data_dir.mkdir(parents=True, exist_ok=True)

        # Prefer an explicit key; otherwise persist an auto-generated one under the data dir.
        fernet_key = os.environ.get("FERNET_KEY", "").strip() or _load_or_create_fernet_key(data_dir)

        return cls(
            discord_token=token,
            super_admin_ids=_csv_ints(os.environ.get("AP_SUPER_ADMIN_IDS")),
            forum_channel_ids=_csv_ints(os.environ.get("AP_FORUM_CHANNEL_IDS")),
            lobby_api_base=os.environ.get(
                "LOBBY_API_BASE", "https://ap-lobby.ionium.us"
            ).rstrip("/"),
            lobby_api_key=(os.environ.get("LOBBY_API_KEY") or "").strip() or None,
            lobby_poll_seconds=_int_env("AP_LOBBY_POLL_SECONDS", 60),
            fernet_key=fernet_key,
            data_dir=str(data_dir),
            database_url=database_url,
            bot_slot_name=os.environ.get("AP_BOT_SLOT_NAME", "EventHorizon").strip()
            or "EventHorizon",
            log_level=_log_level_env("LOG_LEVEL", "INFO"),
        )


def _load_or_create_fernet_key(data_dir: Path) -> str:
    """Read the persisted Fernet key, generating and storing one (0600) on first run.

    Keeping the key next to the encrypted DB means anyone with the data mount can decrypt it; set
    FERNET_KEY in the environment instead if you need the key held separately from the volume.
    """
    key_path = data_dir / _FERNET_KEY_FILE
    if key_path.exists():
        return key_path.read_text().strip()
    key = Fernet.generate_key()
    key_path.write_bytes(key)
    key_path.chmod(stat.S_IRUSR | stat.S_IWUSR)  # 0600
    return key.decode()
