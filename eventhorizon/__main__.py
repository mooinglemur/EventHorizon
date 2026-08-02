"""Entrypoint: load config, build the bot (which owns the supervisor), and run it."""

from __future__ import annotations

import logging

from .bot import EventHorizonBot
from .config import Config, ConfigError


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    try:
        config = Config.load()
    except ConfigError as exc:
        raise SystemExit(f"Configuration error: {exc}")
    # Applied after load(): LOG_LEVEL may come from .env, which Config.load() reads.
    logging.getLogger().setLevel(config.log_level)

    bot = EventHorizonBot(config)
    # discord.py's run() manages the event loop and calls close() (our cleanup) on shutdown.
    bot.run(config.discord_token, log_handler=None)


if __name__ == "__main__":
    main()
