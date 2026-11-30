"""Server top listeners (guilds.py, cogs/search.py), synced own counts on cards, /glartist and /glalbum,
and the import progress message (progress.py)."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import discord

from lbzbot import embeds, guilds, history, progress
from lbzbot.cogs import help as help_cog
from lbzbot.cogs import search
from lbzbot.cogs.search import AlbumCard, ArtistCard, Cards, ServerScope, ServerTop, TrackCard, UserCount
from lbzbot.history import MemberCount
from lbzbot.lb.models import ArtistCredit, EntityListeners, Listener
from lbzbot.sync import Job

ARTIST = "91a81925-92f9-4fc9-b897-93cf01226282"


# --- members and the channel filter ---


class FakeGuild:
    def __init__(self, members: dict[int, str], *, query_fails: BaseException | None = None) -> None:
        self.id = 99
        self.name = "Test server"
        self._members = {i: SimpleNamespace(id=i, display_name=n) for i, n in members.items()}
        self.queries: list[list[int]] = []
        self.fetches: list[int] = []
        self.query_fails = query_fails

    async def query_members(self, *, user_ids, limit, cache):
        assert limit == 100 and len(user_ids) <= 100 and cache is False
        self.queries.append(list(user_ids))
        if self.query_fails is not None:
            raise self.query_fails
        return [self._members[i] for i in user_ids if i in self._members]

    async def fetch_member(self, uid):
        self.fetches.append(uid)
        if uid not in self._members:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Member")
        return self._members[uid]


class FakeChannel:
    def __init__(self, hidden_from: set[int]) -> None:
        self.hidden_from = hidden_from

    def permissions_for(self, member):
        return SimpleNamespace(view_channel=member.id not in self.hidden_from)


async def test_channel_members_filters_members_and_channel_access() -> None:
    guild = FakeGuild({1: "Ann", 2: "Bob", 3: "Cat"})
    directory = guilds.MemberDirectory()
    links = [(1, "ann_lb"), (2, "bob_lb"), (3, "cat_lb"), (4, "gone_lb")]
    got = await guilds.channel_members(directory, guild, FakeChannel({3}), links)
    assert got == [("Ann", "ann_lb"), ("Bob", "bob_lb")]
    await guilds.channel_members(directory, guild, FakeChannel(set()), links)
    assert guild.queries == [[1, 2, 3, 4]]  # members and misses are cached


async def test_member_lookup_chunks_expires_and_falls_back_to_rest() -> None:
    guild = FakeGuild({i: f"m{i}" for i in range(150)})
    directory = guilds.MemberDirectory(ttl=0)
    found = await directory.members(guild, range(250))
    assert len(found) == 150 and [len(q) for q in guild.queries] == [100, 100, 50]
    await directory.members(guild, [1])
    assert len(guild.queries) == 4  # ttl 0: looked up again
    broken = FakeGuild({1: "Ann"}, query_fails=discord.ClientException("no gateway"))
    found = await guilds.MemberDirectory().members(broken, [1, 2])
    assert list(found) == [1] and broken.fetches == [1, 2]


async def test_member_query_timeout_uses_rest(monkeypatch) -> None:
    class Slow(FakeGuild):
        async def query_members(self, **kw):
            await asyncio.sleep(10)

    monkeypatch.setattr(guilds, "QUERY_TIMEOUT", 0.01)
    guild = Slow({5: "Eve"})
    assert list(await guilds.MemberDirectory().members(guild, [5])) == [5]


def test_bot_guild_needs_the_bot_in_the_server() -> None:
    guild = FakeGuild({})
    channel = object()
    guild.get_channel_or_thread = lambda cid: channel if cid == 7 else None
    client = SimpleNamespace(get_guild=lambda gid: guild if gid == 99 else None)
    inter = SimpleNamespace(guild_id=99, channel_id=7, channel=None, client=client)
    assert guilds.bot_guild(inter) == (guild, channel)
    assert guilds.bot_guild(SimpleNamespace(guild_id=5, channel_id=7, channel=None, client=client)) is None
    assert guilds.bot_guild(SimpleNamespace(guild_id=None, channel_id=7, channel=None, client=client)) is None


# --- embed sections ---


def _album(**kw) -> AlbumCard:
    listeners = EntityListeners("rg", "Album", (Listener("lb_top", 50),), 50, 1, "all_time")
    return AlbumCard(mbid="rg", title="Album", artist="Rob Band", listeners=listeners, **kw)


def test_server_section_replaces_lb_listeners_with_stale_age() -> None:
    now = 1_800_000_000
    top = ServerTop("Test server", (MemberCount("Ann", "ann_lb", 12, now - 3 * 86400),
                                    MemberCount("Bob", "bob_lb", 1, now - 60)))
    embed = discord.Embed()
    search.server_listeners_field(embed, top, now=now)
    (field,) = embed.fields
    assert field.name == "Top listeners in Test server"
    assert field.value.splitlines() == [
        f"1. [Ann](https://listenbrainz.org/user/ann_lb/) - *12 listens*{embeds.SEP}<t:{now - 3 * 86400}:R>",
        "2. [Bob](https://listenbrainz.org/user/bob_lb/) - *1 listen*"]


def test_listeners_section_by_place() -> None:
    top = ServerTop("Test server", (MemberCount("Ann", "ann_lb", 2, int(time.time())),))
    for card, server, expected in (
        (_album(), None, [search.TOP_LISTENERS]),  # DM or no bot in the server: LB-wide
        (_album(), top, ["Top listeners in Test server"]),
        (_album(), ServerTop("Test server", ()), []),  # no member listened: no section
        (TrackCard(mbid="r", title="Song", artist="Rob Band"), top, ["Top listeners in Test server"]),
        (TrackCard(mbid="r", title="Song", artist="Rob Band"), None, []),
    ):
        embed = discord.Embed()
        search.listeners_section(embed, card, server)
        assert [f.name for f in embed.fields] == expected


async def test_server_scope_ranks_members_by_synced_counts(db) -> None:
    st = await db.start_job("ann_lb", "import", 1)
    listen = {"listened_at": 1, "track_metadata": {"artist_name": "Rob Band", "track_name": "Song",
                                                   "release_name": "Album"}}
    await db.add_job_page("ann_lb", st.job_gen, history.aggregate([listen]), 1, cursor=0, newest=1)
    await db.finish_job("ann_lb")

    async def members():
        return [("Ann", "ann_lb"), ("Bob", "bob_lb")]

    scope = ServerScope(db, "Test server", members())
    top = await scope.top(_album())
    assert top.server == "Test server" and [(m.display_name, m.listens) for m in top.rows] == [("Ann", 1)]
    top = await scope.top(ArtistCard(mbid=ARTIST, name="Rob Band"))
    assert [m.listens for m in top.rows] == [1]


def test_synced_item_uses_credits() -> None:
    card = TrackCard(mbid="r", title="Song", artist="A & B", credits=(ArtistCredit("A", None, " & "),
                                                                      ArtistCredit("B")))
    assert search.synced_item(card) == history.Item(history.TRACK, "r", "A & B", "Song", ("A", "B"))


# --- own counts from the synced history ---


def test_user_count_from_sync_is_complete_and_dated_only_when_old() -> None:
    now = 1_800_000_000
    fresh = UserCount.synced(history.SyncedCount("rob", 5, 2, 40, now - 60), "artists", now=now)
    assert (fresh.listens, fresh.rank, fresh.total, fresh.complete, fresh.as_of) == (5, 2, 40, True, None)
    old = UserCount.synced(history.SyncedCount("rob", 0, None, 40, now - 2 * 86400), "recordings", now=now)
    assert old.listens is None and old.as_of == now - 2 * 86400


async def test_cards_overlay_synced_count(db, services) -> None:
    cards = Cards(services, db)
    card = _album()
    assert await cards.with_synced_count(card, "rob") is card  # no import yet: stats path stays
    st = await db.start_job("rob", "import", 1)
    listen = {"listened_at": 1, "track_metadata": {"artist_name": "Rob Band", "track_name": "Song",
                                                   "release_name": "Album"}}
    await db.add_job_page("rob", st.job_gen, history.aggregate([listen] * 1), 1, cursor=0, newest=1)
    await db.finish_job("rob")
    assert await cards.synced("rob")
    out = await cards.with_synced_count(card, "rob")
    assert out.user.listens == 1 and out.user.complete and out.user.noun == search.NOUNS["release_groups"]


# --- /glartist and /glalbum ---


async def test_gl_commands_mirror_artist_and_album() -> None:
    tree = await help_cog.load_tree()
    cmds = {c.name: c for c in tree.get_commands()}
    for gl, base in (("glartist", "artist"), ("glalbum", "album")):
        assert [p.name for p in cmds[gl].parameters] == [p.name for p in cmds[base].parameters]
        assert cmds[gl].get_parameter("query").autocomplete
    assert "gltrack" not in cmds
    assert help_cog.ORDER.index("glartist") == help_cog.ORDER.index("track") + 1
    assert "resync" in help_cog.ORDER


# --- progress message ---


def test_progress_texts() -> None:
    job = Job("rob", "import", total=2000, done=500)
    assert progress.progress_text(job) == f"Listen import\n{embeds.progress_bar(500, 2000)} 500 / 2,000"
    assert progress.progress_text(job, expired=True) == "Listen import still running: 500 / 2,000"
    job.failed = True
    job.finished.set()
    assert progress.progress_text(job) == "Listen import paused at 500 / 2,000. It continues with your next command."
    done = Job("rob", "import", total=2000, done=2001)
    done.finished.set()
    assert progress.progress_text(done) == "2,001 listens imported"


def test_progress_deadline() -> None:
    created = datetime.now(UTC) - timedelta(minutes=10)
    left = progress.deadline(created) - time.monotonic()
    assert 3 * 60 < left <= 4 * 60  # 15 min window, last edit a minute before
    assert progress.deadline(created - timedelta(hours=1)) <= time.monotonic() + 0.01


async def test_report_edits_until_done() -> None:
    job = Job("rob", "import", total=10)
    edits: list[str] = []

    async def edit(e):
        edits.append(e.description)

    async def work():
        await asyncio.sleep(0.03)
        job.done = 10
        job.finished.set()

    await asyncio.gather(work(), progress.report(job, edit, until=time.monotonic() + 60, header="Connected",
                                                 interval=0.01))
    assert edits[-1] == "Connected\n\n10 listens imported"


async def test_report_last_edit_before_the_window_closes() -> None:
    job = Job("rob", "import", total=10, done=3)
    edits: list[str] = []

    async def edit(e):
        edits.append(e.description)

    await progress.report(job, edit, until=time.monotonic() + 0.03, interval=0.01)
    assert edits[-1] == "Listen import still running: 3 / 10" and job.running
