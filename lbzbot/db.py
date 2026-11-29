"""SQLite storage: linked accounts (LB tokens Fernet-encrypted at rest) and a small key/value table."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from pathlib import Path

import aiosqlite
from cryptography.fernet import Fernet, InvalidToken

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    discord_id  INTEGER PRIMARY KEY,
    lb_username TEXT NOT NULL,
    token_enc   TEXT,
    linked_at   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS users_lb_username ON users (lb_username COLLATE NOCASE);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


@dataclass(frozen=True, slots=True)
class LinkedUser:
    discord_id: int
    lb_username: str
    token: str | None = field(default=None, repr=False)  # decrypted; never log
    linked_at: int = 0

    @property
    def has_token(self) -> bool:
        return bool(self.token)


class Database:
    def __init__(self, path: str | Path, secret_key: str) -> None:
        self.path = str(path)
        self._fernet = Fernet(secret_key.encode())
        self._conn: aiosqlite.Connection | None = None

    async def connect(self) -> Database:
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.path)
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.executescript(SCHEMA)
        await self._conn.commit()
        return self

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("database is not connected")
        return self._conn

    def _encrypt(self, token: str | None) -> str | None:
        return self._fernet.encrypt(token.encode()).decode() if token else None

    def _decrypt(self, blob: str | None, discord_id: int) -> str | None:
        if not blob:
            return None
        try:
            return self._fernet.decrypt(blob.encode()).decode()
        except InvalidToken:
            log.warning("stored token for discord user %s cannot be decrypted with the current key", discord_id)
            return None

    def _row(self, row: tuple) -> LinkedUser:
        return LinkedUser(row[0], row[1], self._decrypt(row[2], row[0]), row[3])

    async def get_user(self, discord_id: int) -> LinkedUser | None:
        async with self.conn.execute(
            "SELECT discord_id, lb_username, token_enc, linked_at FROM users WHERE discord_id = ?", (discord_id,)
        ) as cur:
            row = await cur.fetchone()
        return self._row(row) if row else None

    async def get_by_lb_username(self, lb_username: str) -> list[LinkedUser]:
        """Every Discord account linked to this LB username (case-insensitive), token holders first."""
        async with self.conn.execute(
            "SELECT discord_id, lb_username, token_enc, linked_at FROM users WHERE lb_username = ? COLLATE NOCASE "
            "ORDER BY token_enc IS NULL, linked_at",
            (lb_username,),
        ) as cur:
            rows = await cur.fetchall()
        return [self._row(r) for r in rows]

    async def set_user(self, discord_id: int, lb_username: str, token: str | None) -> LinkedUser:
        now = int(time.time())
        await self.conn.execute(
            "INSERT INTO users (discord_id, lb_username, token_enc, linked_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(discord_id) DO UPDATE SET lb_username = excluded.lb_username, "
            "token_enc = excluded.token_enc, linked_at = excluded.linked_at",
            (discord_id, lb_username, self._encrypt(token), now),
        )
        await self.conn.commit()
        return LinkedUser(discord_id, lb_username, token, now)

    async def delete_user(self, discord_id: int) -> LinkedUser | None:
        user = await self.get_user(discord_id)
        if user is not None:
            await self.conn.execute("DELETE FROM users WHERE discord_id = ?", (discord_id,))
            await self.conn.commit()
        return user

    async def get_meta(self, key: str) -> str | None:
        async with self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)) as cur:
            row = await cur.fetchone()
        return row[0] if row else None

    async def set_meta(self, key: str, value: str) -> None:
        await self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        await self.conn.commit()
