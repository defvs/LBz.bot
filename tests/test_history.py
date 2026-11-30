"""Keys of the synced listen counts (history.py) and the count tables (db.py)."""

from __future__ import annotations

from typing import Any

import aiosqlite

from lbzbot import history
from lbzbot.db import Database
from lbzbot.history import ALBUM, ARTIST, TRACK, Item, aggregate, listen_keys

CHAINSMOKERS = "91a81925-92f9-4fc9-b897-93cf01226282"
COLDPLAY = "cc197bad-dc9c-440d-a5b5-d52ba2e14234"
SJLT = "6fdd95d6-9837-4d95-91f4-b123d0696a2a"
MEMORIES = "b4deecbb-2b7d-42ac-b7df-9ae7439d532b"


def listen(ts: int, artist: str = "The Chainsmokers", track: str = "Something Just Like This",
           release: str | None = "Memories...Do Not Open", *, mapping: dict[str, Any] | None = None) -> dict:
    tm: dict[str, Any] = {"artist_name": artist, "track_name": track, "additional_info": {}}
    if release:
        tm["release_name"] = release
    if mapping is not None:
        tm["mbid_mapping"] = mapping
    return {"listened_at": ts, "track_metadata": tm}


def mapped(ts: int, **kw: Any) -> dict:
    """A listen LB mapped to The Chainsmokers & Coldplay - Something Just Like This."""
    return listen(ts, "The Chainsmokers, Coldplay", **kw, mapping={
        "recording_mbid": SJLT, "recording_name": "Something Just Like This", "release_mbid": "r1",
        "release_group_mbid": MEMORIES, "artist_mbids": [CHAINSMOKERS, COLDPLAY],
        "artists": [{"artist_credit_name": "The Chainsmokers", "artist_mbid": CHAINSMOKERS, "join_phrase": " & "},
                    {"artist_credit_name": "Coldplay", "artist_mbid": COLDPLAY, "join_phrase": ""}]})


def test_mapped_listen_counts_for_every_credited_artist() -> None:
    keys = listen_keys(mapped(1))
    assert keys == {
        (ARTIST, "m:" + CHAINSMOKERS, 1), (ARTIST, "m:" + COLDPLAY, 1),
        (ARTIST, "n:the chainsmokers", 0), (ARTIST, "n:coldplay", 0),
        (ALBUM, "m:" + MEMORIES, 1), (ALBUM, "n:the chainsmokers coldplay\x1fmemories do not open", 0),
        (TRACK, "m:" + SJLT, 1), (TRACK, "n:the chainsmokers coldplay\x1fsomething just like this", 0),
    }


def test_unmapped_listen_counts_by_name() -> None:
    keys = listen_keys(listen(1))
    assert keys == {(ARTIST, "n:the chainsmokers", 1),
                    (ALBUM, "n:the chainsmokers\x1fmemories do not open", 1),
                    (TRACK, "n:the chainsmokers\x1fsomething just like this", 1)}


def test_player_recording_mbid_alone_counts_by_name() -> None:
    """A mapping with only the player's recording MBID is not LB's mapping (LB's stats file it elsewhere)."""
    keys = listen_keys(listen(1, mapping={"recording_mbid": "17f0b876-0000-0000-0000-000000000000"}))
    assert keys == listen_keys(listen(1))


def test_symbol_names_and_missing_parts() -> None:
    keys = listen_keys(listen(1, "★", "Lazarus", None))
    assert (ARTIST, "n:★", 1) in keys and (TRACK, "n:★\x1flazarus", 1) in keys
    assert not any(k == ALBUM for k, _key, _own in keys)


def test_aggregate_sums_listens_and_own() -> None:
    counts = aggregate([mapped(1), mapped(2), listen(3)])
    assert counts[(ARTIST, "m:" + CHAINSMOKERS)] == [2, 2]
    assert counts[(ARTIST, "n:the chainsmokers")] == [3, 1]
    assert counts[(TRACK, "n:the chainsmokers\x1fsomething just like this")] == [1, 1]


def sjlt(**kw: Any) -> Item:
    return Item(TRACK, SJLT, "The Chainsmokers & Coldplay", "Something Just Like This",
                ("The Chainsmokers", "Coldplay"), **kw)


def test_item_count_adds_unmapped_listens_under_its_names() -> None:
    rows = {"m:" + SJLT: (4, 4),
            "n:the chainsmokers coldplay\x1fsomething just like this": (5, 1),  # 4 mapped + 1 unmapped
            "n:the chainsmokers\x1fsomething just like this": (2, 2)}  # sent without Coldplay, unmapped
    assert sjlt().count(rows) == 4 + 1 + 2
    assert sjlt().keys() == ["m:" + SJLT, "n:the chainsmokers coldplay\x1fsomething just like this",
                             "n:the chainsmokers\x1fsomething just like this", "n:coldplay\x1fsomething just like this"]


def test_item_count_without_its_mbid_falls_back_to_the_name() -> None:
    rows = {"n:the chainsmokers coldplay\x1fsomething just like this": (3, 0)}  # mapped to another recording
    assert sjlt().count(rows) == 3
    assert sjlt().count({}) == 0
    artist = Item(ARTIST, CHAINSMOKERS, None, "The Chainsmokers")
    assert artist.keys() == ["m:" + CHAINSMOKERS, "n:the chainsmokers"]
    assert artist.count({"m:" + CHAINSMOKERS: (2, 2), "n:the chainsmokers": (3, 1)}) == 3


async def _imported(db: Database, name: str, listens: list[dict]) -> None:
    st = await db.start_job(name, "import", len(listens))
    await db.add_job_page(name, st.job_gen, aggregate(listens), len(listens), cursor=0,
                          newest=max(x["listened_at"] for x in listens))
    await db.finish_job(name)


async def test_user_count_and_rank(db) -> None:
    assert await history.user_count(db, "rob", sjlt()) is None
    await _imported(db, "Rob", [mapped(1), mapped(2), listen(3, "The Chainsmokers", "Closer"), listen(4)])
    found = await history.user_count(db, "rob", sjlt())
    assert (found.user_name, found.listens, found.rank, found.total) == ("Rob", 3, 1, 3)
    none = await history.user_count(db, "rob", Item(TRACK, None, "Someone", "Else"))
    assert (none.listens, none.rank, none.total) == (0, None, 3)


async def test_top_listeners_ranks_members_and_skips_unsynced(db) -> None:
    await _imported(db, "a", [mapped(1)])
    await _imported(db, "b", [mapped(1), mapped(2), listen(3)])
    await _imported(db, "c", [listen(1, "Other", "Song")])
    await db.start_job("d", "import", 10)  # import running: left out
    members = [("Ann", "a"), ("Bob", "b"), ("Bob alt", "B"), ("Cat", "c"), ("Dan", "d"), ("Eve", "e")]
    rows = await history.top_listeners(db, members, sjlt(), 5)
    assert [(r.display_name, r.lb_username, r.listens) for r in rows] == [("Bob", "b", 3), ("Ann", "a", 1)]
    assert rows[0].synced_at is not None


async def test_resync_generation_swap(db) -> None:
    await _imported(db, "rob", [mapped(1)])
    st = await db.start_job("rob", "resync", 2)
    await db.add_job_page("rob", st.job_gen, aggregate([mapped(1), mapped(2)]), 2, cursor=0, newest=2)
    assert (await history.user_count(db, "rob", sjlt())).listens == 1  # old counts until the swap
    await db.finish_job("rob")
    assert (await history.user_count(db, "rob", sjlt())).listens == 2
    async with db.conn.execute("SELECT DISTINCT gen FROM listen_counts") as cur:
        assert await cur.fetchall() == [(2,)]


async def test_sync_tables_leave_users_intact(tmp_path, secret_key) -> None:
    path = tmp_path / "old.db"
    async with aiosqlite.connect(path) as raw:  # a database from before the sync tables
        await raw.execute("CREATE TABLE users (discord_id INTEGER PRIMARY KEY, lb_username TEXT NOT NULL, "
                          "token_enc TEXT, linked_at INTEGER NOT NULL)")
        await raw.execute("INSERT INTO users VALUES (1, 'rob', NULL, 1)")
        await raw.commit()
    db = await Database(path, secret_key).connect()
    try:
        assert (await db.get_user(1)).lb_username == "rob"
        assert await db.linked_accounts() == [(1, "rob")]
        assert await db.get_sync("rob") is None
    finally:
        await db.close()


async def test_delete_history(db) -> None:
    await _imported(db, "rob", [mapped(1)])
    assert await db.delete_history("ROB")
    assert await db.get_sync("rob") is None
    async with db.conn.execute("SELECT COUNT(*) FROM listen_counts") as cur:
        assert (await cur.fetchone()) == (0,)
