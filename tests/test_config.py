"""Configuration from the environment and logging setup."""

from __future__ import annotations

import logging

import pytest
from cryptography.fernet import Fernet

from lbzbot.__main__ import configure_logging, main
from lbzbot.config import Config, ConfigError


def env(**extra: str) -> dict[str, str]:
    return {"DISCORD_TOKEN": "t", "LBZBOT_SECRET_KEY": Fernet.generate_key().decode(), **extra}


def test_log_level_validated():
    assert Config.from_env(env(LBZBOT_LOG_LEVEL="debug")).log_level == "DEBUG"
    assert Config.from_env(env()).log_level == "INFO"
    with pytest.raises(ConfigError, match="LBZBOT_LOG_LEVEL"):
        Config.from_env(env(LBZBOT_LOG_LEVEL="verbose"))


def test_invalid_log_level_exits_cleanly(monkeypatch, capsys):
    for k, v in env(LBZBOT_LOG_LEVEL="loud").items():
        monkeypatch.setenv(k, v)
    assert main([]) == 2  # an error message and exit code, not a traceback and a restart loop
    assert "LBZBOT_LOG_LEVEL" in capsys.readouterr().err


def test_discord_logs_stay_at_info_at_debug_level():
    """discord.gateway logs each event payload at DEBUG; /login's modal carries the LB token."""
    configure_logging("DEBUG")
    try:
        for name in ("discord", "discord.gateway", "discord.http", "discord.client"):
            assert not logging.getLogger(name).isEnabledFor(logging.DEBUG)
        assert logging.getLogger("lbzbot.http").isEnabledFor(logging.DEBUG)
        configure_logging("WARNING")
        assert not logging.getLogger("discord.gateway").isEnabledFor(logging.INFO)
    finally:
        logging.getLogger("discord").setLevel(logging.NOTSET)
        logging.getLogger().setLevel(logging.WARNING)
