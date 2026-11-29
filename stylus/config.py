"""Environment configuration."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


class ConfigError(Exception):
    """Raised when required configuration is missing or invalid."""


@dataclass(frozen=True, slots=True)
class Config:
    """Secrets are excluded from repr so a logged Config never leaks them."""

    discord_token: str = field(repr=False)
    secret_key: str = field(repr=False)
    db_path: str = "./stylus.db"
    dev_guild_id: int | None = None
    log_level: str = "INFO"
    contact: str | None = None
    lb_token: str | None = field(default=None, repr=False)  # optional bot-level LB token for endpoints LB serves only with auth
    force_ipv4: bool = False

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Config:
        env = dict(os.environ if env is None else env)
        missing = [k for k in ("DISCORD_TOKEN", "STYLUS_SECRET_KEY") if not env.get(k, "").strip()]
        if missing:
            raise ConfigError(
                "missing required environment variable(s): " + ", ".join(missing)
                + ". Generate STYLUS_SECRET_KEY with: python -m stylus genkey"
            )
        secret = env["STYLUS_SECRET_KEY"].strip()
        _check_fernet_key(secret)
        guild_raw = env.get("STYLUS_DEV_GUILD_ID", "").strip()
        try:
            guild = int(guild_raw) if guild_raw else None
        except ValueError:
            raise ConfigError(f"STYLUS_DEV_GUILD_ID must be a numeric guild id, got {guild_raw!r}") from None
        return cls(
            discord_token=env["DISCORD_TOKEN"].strip(),
            secret_key=secret,
            db_path=env.get("STYLUS_DB_PATH", "").strip() or "./stylus.db",
            dev_guild_id=guild,
            log_level=(env.get("STYLUS_LOG_LEVEL", "").strip() or "INFO").upper(),
            contact=env.get("STYLUS_CONTACT", "").strip() or None,
            lb_token=env.get("STYLUS_LB_TOKEN", "").strip() or None,
            force_ipv4=env.get("STYLUS_FORCE_IPV4", "").strip().lower() in ("1", "true", "yes"),
        )


def _check_fernet_key(key: str) -> None:
    from cryptography.fernet import Fernet

    try:
        Fernet(key.encode())
    except (ValueError, TypeError):
        raise ConfigError(
            "STYLUS_SECRET_KEY is not a valid Fernet key (32 url-safe base64-encoded bytes). "
            "Generate one with: python -m stylus genkey"
        ) from None
