"""Entry point: `python -m lbzbot` runs the bot; `python -m lbzbot genkey` prints a new secret key."""

from __future__ import annotations

import logging
import sys

from lbzbot.config import Config, ConfigError


# discord.py logs every gateway event and HTTP payload at DEBUG, /login's modal (the LB token) included:
# these loggers never go below INFO, whatever LBZBOT_LOG_LEVEL says.
QUIET_LOGGERS = ("discord",)


def configure_logging(level: str) -> None:
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger().setLevel(level)
    floor = max(logging.INFO, logging.getLevelNamesMapping()[level])
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(floor)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "genkey":
        from cryptography.fernet import Fernet

        print(Fernet.generate_key().decode())
        return 0
    try:
        config = Config.from_env()
    except ConfigError as exc:
        print(f"lbzbot: {exc}", file=sys.stderr)
        return 2

    configure_logging(config.log_level)
    if not config.contact:
        logging.getLogger("lbzbot").warning(
            "LBZBOT_CONTACT is not set: ListenBrainz and MusicBrainz require contact info in the User-Agent "
            "and may block requests without it")
    from lbzbot.bot import run

    run(config)
    return 0


if __name__ == "__main__":
    sys.exit(main())
