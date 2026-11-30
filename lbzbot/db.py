"""SQLite storage: linked accounts (LB tokens Fernet-encrypted at rest), a small key/value table, each
linked LB user's listen counts built from their own listen history (see sync.py), and the servers where
linked users ran commands (see guilds.GuildVisits)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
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
-- One row per LB user whose history is synced (key: casefolded name). `gen` is the generation of
-- listen_counts in use (0: none yet); a running import writes generation `job_gen` and swaps it in at the end.
CREATE TABLE IF NOT EXISTS sync_state (
    lb_user     TEXT PRIMARY KEY,
    lb_username TEXT NOT NULL,
    gen         INTEGER NOT NULL DEFAULT 0,
    listens     INTEGER NOT NULL DEFAULT 0,  -- listens counted in `gen`
    newest_ts   INTEGER,                     -- newest listened_at counted in `gen` (catch-ups fetch after it)
    synced_at   INTEGER,                     -- last finished import or catch-up
    job         TEXT,                        -- running import: 'import' | 'resync' (NULL: none)
    job_gen     INTEGER,
    job_total   INTEGER,                     -- the user's listen count when the job started
    job_done    INTEGER NOT NULL DEFAULT 0,  -- listens counted by the job
    job_cursor  INTEGER,                     -- next page: listens before this time (NULL: from the newest)
    job_newest  INTEGER,                     -- newest listened_at the job has counted
    resync_at   INTEGER                      -- last /resync (cooldown)
);
-- Listens per artist (kind 0), album / release group (1) and track / recording (2). `key` is 'm:<mbid>' or
-- 'n:<normalised names>'. `own`: listens for which this key is the item itself (an MBID key: all of them; a
-- name key: the listens without an MBID), used for ranks.
CREATE TABLE IF NOT EXISTS listen_counts (
    lb_user TEXT NOT NULL,
    gen     INTEGER NOT NULL,
    kind    INTEGER NOT NULL,
    key     TEXT NOT NULL,
    listens INTEGER NOT NULL,
    own     INTEGER NOT NULL,
    PRIMARY KEY (lb_user, gen, kind, key)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS listen_counts_own ON listen_counts (lb_user, gen, kind, own);
-- The last time a linked Discord user ran a command in a server, with their display name there. Only read
-- for that same server (its top listeners when the bot is not a member); deleted on /logout and re-link.
CREATE TABLE IF NOT EXISTS guild_visits (
    guild_id   INTEGER NOT NULL,
    discord_id INTEGER NOT NULL,
    seen_at    INTEGER NOT NULL,
    name       TEXT NOT NULL,
    PRIMARY KEY (guild_id, discord_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS guild_visits_user ON guild_visits (discord_id);
CREATE INDEX IF NOT EXISTS guild_visits_seen ON guild_visits (seen_at);
"""

# sync_state columns, in SyncState field order
_SYNC_COLUMNS = ("lb_user", "lb_username", "gen", "listens", "newest_ts", "synced_at", "job", "job_gen", "job_total",
                 "job_done", "job_cursor", "job_newest", "resync_at")


@dataclass(frozen=True, slots=True)
class LinkedUser:
    discord_id: int
    lb_username: str
    token: str | None = field(default=None, repr=False)  # decrypted; never log
    linked_at: int = 0

    @property
    def has_token(self) -> bool:
        return bool(self.token)


@dataclass(frozen=True, slots=True)
class SyncState:
    lb_user: str  # casefolded LB username
    lb_username: str
    gen: int = 0
    listens: int = 0
    newest_ts: int | None = None
    synced_at: int | None = None
    job: str | None = None
    job_gen: int | None = None
    job_total: int | None = None
    job_done: int = 0
    job_cursor: int | None = None
    job_newest: int | None = None
    resync_at: int | None = None

    @property
    def ready(self) -> bool:
        """A full import has finished: the counts are usable."""
        return self.gen > 0


@dataclass(frozen=True, slots=True)
class CountRow:
    """One user's listens of an item, for the server top-listeners list."""

    lb_user: str
    lb_username: str
    listens: int
    own: int
    synced_at: int | None


def user_key(lb_username: str) -> str:
    return lb_username.casefold()


class Database:
    def __init__(self, path: str | Path, secret_key: str) -> None:
        self.path = str(path)
        self._fernet = Fernet(secret_key.encode())
        self._conn: aiosqlite.Connection | None = None
        self._write = asyncio.Lock()  # one write transaction at a time on the shared connection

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

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        """Statements that commit together (other writers wait; nothing commits half of them)."""
        async with self._write:
            try:
                yield self.conn
            except BaseException:
                await self.conn.rollback()
                raise
            await self.conn.commit()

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
        async with self.transaction() as conn:
            await conn.execute(
                "INSERT INTO users (discord_id, lb_username, token_enc, linked_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(discord_id) DO UPDATE SET lb_username = excluded.lb_username, "
                "token_enc = excluded.token_enc, linked_at = excluded.linked_at",
                (discord_id, lb_username, self._encrypt(token), now),
            )
        return LinkedUser(discord_id, lb_username, token, now)

    async def delete_user(self, discord_id: int) -> LinkedUser | None:
        user = await self.get_user(discord_id)
        if user is not None:
            async with self.transaction() as conn:
                await conn.execute("DELETE FROM users WHERE discord_id = ?", (discord_id,))
                await conn.execute("DELETE FROM guild_visits WHERE discord_id = ?", (discord_id,))
        return user

    async def linked_accounts(self) -> list[tuple[int, str]]:
        """(discord_id, lb_username) of every link (tokens are not read)."""
        async with self.conn.execute("SELECT discord_id, lb_username FROM users") as cur:
            return [(int(r[0]), r[1]) for r in await cur.fetchall()]

    async def is_linked(self, lb_username: str) -> bool:
        async with self.conn.execute("SELECT 1 FROM users WHERE lb_username = ? COLLATE NOCASE LIMIT 1",
                                     (lb_username,)) as cur:
            return await cur.fetchone() is not None

    async def get_meta(self, key: str) -> str | None:
        async with self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)) as cur:
            row = await cur.fetchone()
        return row[0] if row else None

    async def set_meta(self, key: str, value: str) -> None:
        async with self.transaction() as conn:
            await conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    # --- servers where linked users ran commands ---------------------------------------------------

    async def record_visit(self, guild_id: int, discord_id: int, name: str, at: int) -> None:
        async with self.transaction() as conn:
            await conn.execute(
                "INSERT INTO guild_visits (guild_id, discord_id, seen_at, name) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(guild_id, discord_id) DO UPDATE SET seen_at = MAX(seen_at, excluded.seen_at), "
                "name = excluded.name", (guild_id, discord_id, at, name))

    async def guild_visitors(self, guild_id: int, since: int) -> list[tuple[int, str, str]]:
        """(discord_id, display name, LB username) of the linked users seen in this server at or after
        `since`, most recent first."""
        async with self.conn.execute(
            "SELECT v.discord_id, v.name, u.lb_username FROM guild_visits v "
            "JOIN users u ON u.discord_id = v.discord_id WHERE v.guild_id = ? AND v.seen_at >= ? "
            "ORDER BY v.seen_at DESC", (guild_id, since)) as cur:
            return [(int(d), n, lb) for d, n, lb in await cur.fetchall()]

    async def delete_visits(self, discord_id: int) -> int:
        async with self.transaction() as conn:
            cur = await conn.execute("DELETE FROM guild_visits WHERE discord_id = ?", (discord_id,))
            return cur.rowcount

    async def prune_visits(self, before: int) -> int:
        """Delete visits older than `before`."""
        async with self.transaction() as conn:
            cur = await conn.execute("DELETE FROM guild_visits WHERE seen_at < ?", (before,))
            return cur.rowcount

    # --- synced listen counts ------------------------------------------------------------------

    async def get_sync(self, lb_username: str) -> SyncState | None:
        async with self.conn.execute(f"SELECT {', '.join(_SYNC_COLUMNS)} FROM sync_state WHERE lb_user = ?",
                                     (user_key(lb_username),)) as cur:
            row = await cur.fetchone()
        return SyncState(*row) if row else None

    async def running_jobs(self) -> list[SyncState]:
        """Imports that had not finished (e.g. when the bot stopped)."""
        async with self.conn.execute(f"SELECT {', '.join(_SYNC_COLUMNS)} FROM sync_state WHERE job IS NOT NULL "
                                     "ORDER BY lb_user") as cur:
            return [SyncState(*r) for r in await cur.fetchall()]

    async def start_job(self, lb_username: str, job: str, total: int | None, *, resync_at: int | None = None
                        ) -> SyncState:
        """Begin an import into a fresh generation (the counts in use stay until it finishes)."""
        key = user_key(lb_username)
        async with self.transaction() as conn:
            await conn.execute("INSERT INTO sync_state (lb_user, lb_username) VALUES (?, ?) ON CONFLICT(lb_user) "
                               "DO UPDATE SET lb_username = excluded.lb_username", (key, lb_username))
            async with conn.execute("SELECT gen FROM sync_state WHERE lb_user = ?", (key,)) as cur:
                (gen,) = await cur.fetchone()  # type: ignore[misc]
            job_gen = gen + 1
            await conn.execute("DELETE FROM listen_counts WHERE lb_user = ? AND gen = ?", (key, job_gen))
            await conn.execute(
                "UPDATE sync_state SET job = ?, job_gen = ?, job_total = ?, job_done = 0, job_cursor = NULL, "
                "job_newest = NULL, resync_at = COALESCE(?, resync_at) WHERE lb_user = ?",
                (job, job_gen, total, resync_at, key))
        state = await self.get_sync(lb_username)
        assert state is not None
        return state

    async def set_job_total(self, lb_username: str, total: int) -> None:
        async with self.transaction() as conn:
            await conn.execute("UPDATE sync_state SET job_total = ? WHERE lb_user = ?", (total, user_key(lb_username)))

    @staticmethod
    async def _add_counts(conn: aiosqlite.Connection, key: str, gen: int,
                          counts: Mapping[tuple[int, str], Sequence[int]]) -> None:
        await conn.executemany(
            "INSERT INTO listen_counts (lb_user, gen, kind, key, listens, own) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(lb_user, gen, kind, key) DO UPDATE SET listens = listens + excluded.listens, "
            "own = own + excluded.own",
            [(key, gen, kind, k, n, own) for (kind, k), (n, own) in counts.items()])

    async def add_job_page(self, lb_username: str, gen: int, counts: Mapping[tuple[int, str], Sequence[int]],
                           listens: int, *, cursor: int | None, newest: int | None) -> None:
        """Count one page of an import and move its cursor, together (a restart resumes from the cursor)."""
        key = user_key(lb_username)
        async with self.transaction() as conn:
            await self._add_counts(conn, key, gen, counts)
            await conn.execute(
                "UPDATE sync_state SET job_done = job_done + ?, job_cursor = ?, "
                "job_newest = MAX(COALESCE(job_newest, 0), COALESCE(?, 0)) WHERE lb_user = ? AND job_gen = ?",
                (listens, cursor, newest, key, gen))

    async def add_live_page(self, lb_username: str, gen: int, counts: Mapping[tuple[int, str], Sequence[int]],
                            listens: int, *, newest: int | None) -> None:
        """Count catch-up listens into the generation in use."""
        key = user_key(lb_username)
        async with self.transaction() as conn:
            await self._add_counts(conn, key, gen, counts)
            await conn.execute(
                "UPDATE sync_state SET listens = listens + ?, newest_ts = MAX(COALESCE(newest_ts, 0), "
                "COALESCE(?, 0)) WHERE lb_user = ? AND gen = ?", (listens, newest, key, gen))

    async def mark_synced(self, lb_username: str, at: int | None = None) -> None:
        async with self.transaction() as conn:
            await conn.execute("UPDATE sync_state SET synced_at = ? WHERE lb_user = ?",
                               (int(time.time()) if at is None else at, user_key(lb_username)))

    async def finish_job(self, lb_username: str) -> SyncState | None:
        """Swap the job's generation in and drop the old one."""
        key = user_key(lb_username)
        async with self.transaction() as conn:
            async with conn.execute("SELECT gen, job_gen FROM sync_state WHERE lb_user = ? AND job IS NOT NULL",
                                    (key,)) as cur:
                row = await cur.fetchone()
            if row is None:
                return None
            old, new = row
            await conn.execute("DELETE FROM listen_counts WHERE lb_user = ? AND gen = ?", (key, old))
            await conn.execute(
                "UPDATE sync_state SET gen = job_gen, listens = job_done, newest_ts = job_newest, synced_at = ?, "
                "job = NULL, job_gen = NULL, job_total = NULL, job_done = 0, job_cursor = NULL, job_newest = NULL "
                "WHERE lb_user = ?", (int(time.time()), key))
        return await self.get_sync(lb_username)

    async def delete_history(self, lb_username: str) -> bool:
        """Drop everything synced for this LB user. True when there was something."""
        key = user_key(lb_username)
        async with self.transaction() as conn:
            cur = await conn.execute("DELETE FROM sync_state WHERE lb_user = ?", (key,))
            found = cur.rowcount > 0
            await conn.execute("DELETE FROM listen_counts WHERE lb_user = ?", (key,))
        return found

    async def count_rows(self, lb_username: str, gen: int, kind: int, keys: Sequence[str]
                         ) -> dict[str, tuple[int, int]]:
        """{key: (listens, own)}"""
        if not keys:
            return {}
        marks = ",".join("?" * len(keys))
        async with self.conn.execute(
            "SELECT key, listens, own FROM listen_counts WHERE lb_user = ? AND gen = ? AND kind = ? "
            f"AND key IN ({marks})", (user_key(lb_username), gen, kind, *keys)) as cur:
            return {k: (n, own) for k, n, own in await cur.fetchall()}

    async def rank_of(self, lb_username: str, gen: int, kind: int, listens: int | None) -> tuple[int | None, int]:
        """(rank of an item with `listens`, distinct items) among the user's items of this kind."""
        key = user_key(lb_username)
        rank = None
        if listens:
            async with self.conn.execute(
                "SELECT COUNT(*) FROM listen_counts WHERE lb_user = ? AND gen = ? AND kind = ? AND own > ?",
                (key, gen, kind, listens)) as cur:
                (above,) = await cur.fetchone()  # type: ignore[misc]
            rank = above + 1
        async with self.conn.execute(
            "SELECT COUNT(*) FROM listen_counts WHERE lb_user = ? AND gen = ? AND kind = ? AND own > 0",
            (key, gen, kind)) as cur:
            (total,) = await cur.fetchone()  # type: ignore[misc]
        return rank, total

    async def counts_for_users(self, lb_usernames: Iterable[str], kind: int, keys: Sequence[str]
                               ) -> dict[str, dict[str, CountRow]]:
        """{lb_user: {key: row}} for users with a finished import (their generation in use)."""
        users = sorted({user_key(u) for u in lb_usernames})
        if not users or not keys:
            return {}
        out: dict[str, dict[str, CountRow]] = {}
        # SQLite allows 32,766 parameters per statement: chunk the user list well under it
        for i in range(0, len(users), 500):
            chunk = users[i:i + 500]
            sql = ("SELECT s.lb_user, s.lb_username, c.key, c.listens, c.own, s.synced_at FROM sync_state s "
                   "JOIN listen_counts c ON c.lb_user = s.lb_user AND c.gen = s.gen "
                   f"WHERE s.gen > 0 AND s.lb_user IN ({','.join('?' * len(chunk))}) AND c.kind = ? "
                   f"AND c.key IN ({','.join('?' * len(keys))})")
            async with self.conn.execute(sql, (*chunk, kind, *keys)) as cur:
                for lb_user, name, k, n, own, synced in await cur.fetchall():
                    out.setdefault(lb_user, {})[k] = CountRow(lb_user, name, n, own, synced)
        return out
