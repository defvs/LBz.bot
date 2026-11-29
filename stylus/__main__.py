"""Entry point: `python -m stylus` runs the bot; `python -m stylus genkey` prints a new secret key."""

from __future__ import annotations

import logging
import sys

from stylus.config import Config, ConfigError


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "genkey":
        from cryptography.fernet import Fernet

        print(Fernet.generate_key().decode())
        return 0
    try:
        config = Config.from_env()
    except ConfigError as exc:
        print(f"stylus: {exc}", file=sys.stderr)
        return 2

    logging.basicConfig(
        level=config.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    from stylus.bot import run

    run(config)
    return 0


if __name__ == "__main__":
    sys.exit(main())
