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


# --- servers without the bot: the linked users seen there (guilds.GuildVisits) ---

DAY = 86400
T0 = 1_800_000_000


async def _imported(db, lb: str, listens: int = 1) -> None:
    st = await db.start_job(lb, "import", listens)
    listen = {"listened_at": 1, "track_metadata": {"artist_name": "Rob Band", "track_name": "Song",
                                                   "release_name": "Album"}}
    await db.add_job_page(lb, st.job_gen, history.aggregate([listen] * listens), listens, cursor=0, newest=1)
    await db.finish_job(lb)


async def _visit_rows(db) -> list[tuple]:
    async with db.conn.execute("SELECT guild_id, discord_id, seen_at, name FROM guild_visits "
                               "ORDER BY guild_id, discord_id") as cur:
        return list(await cur.fetchall())


async def test_visits_are_debounced_per_server_and_user(db) -> None:
    visits = guilds.GuildVisits(db)
    await visits.seen(5, 1, "Ann", now=T0)
    assert visits.seen(5, 1, "Ann", now=T0 + 600) is None  # within the hour: no write
    await visits.seen(6, 1, "Ann", now=T0 + 600)  # another server
    assert await _visit_rows(db) == [(5, 1, T0, "Ann"), (6, 1, T0 + 600, "Ann")]
    await visits.seen(5, 1, "Annie", now=T0 + 700)  # new display name: written now
    await visits.seen(5, 1, "Annie", now=T0 + 700 + 3600)  # an hour later
    assert (await _visit_rows(db))[0] == (5, 1, T0 + 4300, "Annie")


async def test_visit_write_failure_never_raises(db) -> None:
    visits = guilds.GuildVisits(db)
    await db.close()
    task = visits.seen(5, 1, "Ann", now=T0)
    await task  # logged, not raised
    assert task.exception() is None and (5, 1) not in visits._written  # retried on the next command


async def test_visitors_within_90_days_and_old_visits_pruned(db) -> None:
    for uid in (1, 2, 3):
        await db.set_user(uid, f"u{uid}", None)
    visits = guilds.GuildVisits(db)
    await visits.seen(5, 1, "Old", now=T0 - 91 * DAY)
    await visits.seen(5, 2, "Recent", now=T0 - 89 * DAY)
    await visits.seen(7, 3, "Elsewhere", now=T0)
    await visits.seen(5, 4, "Unlinked", now=T0)
    assert await visits.visitors(5, now=T0) == [(2, "Recent", "u2")]  # this server, linked, last 90 days
    visits._pruned_at = None
    await visits.seen(5, 3, "Cat", now=T0)  # a write prunes (at most once a day)
    assert [r[1] for r in await _visit_rows(db) if r[0] == 5] == [2, 3, 4]


class _Sync:
    def __init__(self) -> None:
        self.used: list[str] = []
        self.forgotten: list[str] = []

    async def on_use(self, name):
        self.used.append(name)

    async def forget(self, name):
        self.forgotten.append(name)
        return True

    async def ensure_import(self, name):
        return None


def _command(user, guild_id, name="artist"):
    return SimpleNamespace(type=discord.InteractionType.application_command, data={"name": name}, user=user,
                           guild_id=guild_id, extras={})


async def test_command_hook_records_linked_users_in_servers(db) -> None:
    from tests.conftest import fake_user
    await db.set_user(1, "ann_lb", None)
    bot = SimpleNamespace(db=db, sync=_Sync(), visits=guilds.GuildVisits(db))
    await progress.on_command(bot, _command(fake_user(1, "Ann"), 5))
    await progress.on_command(bot, _command(fake_user(1, "Ann"), None))  # DM: no server
    await progress.on_command(bot, _command(fake_user(2, "Bob"), 5))  # not linked
    await progress.on_command(bot, _command(fake_user(1, "Ann"), 6, name="resync"))  # every command counts
    await bot.visits.settle()
    assert [(g, d, n) for g, d, _t, n in await _visit_rows(db)] == [(5, 1, "Ann"), (6, 1, "Ann")]
    assert bot.sync.used == ["ann_lb", "ann_lb"]  # /resync starts its own sync


def _no_bot_interaction(user, guild_name):
    return SimpleNamespace(guild_id=5, channel_id=7, channel=None, user=user,
                           client=SimpleNamespace(get_guild=lambda gid: None),
                           guild=SimpleNamespace(id=5, name=guild_name))


async def test_server_without_the_bot_lists_users_seen_there(db) -> None:
    from tests.conftest import fake_user
    for uid, lb in ((1, "ann_lb"), (2, "bob_lb"), (3, "cat_lb"), (4, "dan_lb"), (5, "eve_lb")):
        await db.set_user(uid, lb, None)
    for lb, n in (("ann_lb", 1), ("bob_lb", 3), ("cat_lb", 2), ("dan_lb", 9)):
        await _imported(db, lb, n)
    visits = guilds.GuildVisits(db)
    now = time.time()
    await visits.seen(5, 2, "Bob", now=now - DAY)
    await visits.seen(5, 3, "Cat", now=now - 91 * DAY)  # too old
    await visits.seen(9, 4, "Dan", now=now)  # another server
    await visits.seen(5, 5, "Eve", now=now)  # no import yet
    cog = search.SearchCog(SimpleNamespace(db=db, visits=visits))
    # the invoker's visit is not in the database yet: they are listed anyway
    scope = await cog.server_scope(_no_bot_interaction(fake_user(1, "Ann"), ""))
    assert scope.server is None
    top = await scope.top(_album())
    assert [(m.display_name, m.listens) for m in top.rows] == [("Bob", 3), ("Ann", 1)]
    embed = discord.Embed()
    search.listeners_section(embed, _album(), top)
    assert [f.name for f in embed.fields] == ["Top listeners in this server"]
    named = await cog.server_scope(_no_bot_interaction(fake_user(1, "Ann"), "Cool server"))
    assert named.server == "Cool server"
    assert (await named.top(_album())).rows == top.rows


async def test_server_with_the_bot_and_dms_do_not_use_visits(db) -> None:
    guild = FakeGuild({})
    guild.get_channel_or_thread = lambda cid: None
    client = SimpleNamespace(get_guild=lambda gid: guild if gid == 99 else None)
    inter = SimpleNamespace(guild_id=99, channel_id=7, channel=None, client=client)
    assert guilds.visitor_guild(inter) is None  # the bot is a member: members and channel as before
    assert guilds.visitor_guild(SimpleNamespace(guild_id=None, client=client)) is None
    assert guilds.visitor_guild(SimpleNamespace(guild_id=5, client=client)) == 5
    cog = search.SearchCog(SimpleNamespace(db=db, visits=guilds.GuildVisits(db)))
    assert await cog.server_scope(SimpleNamespace(guild_id=None, channel_id=7, channel=None, client=client)) is None


def test_section_title_without_a_server_name() -> None:
    top = ServerTop(None, (MemberCount("Ann", "ann_lb", 2, int(time.time())),))
    embed = discord.Embed()
    search.server_listeners_field(embed, top)
    assert embed.fields[0].name == "Top listeners in this server"
    assert guilds.guild_name(SimpleNamespace(guild=None)) is None
    assert guilds.guild_name(SimpleNamespace(guild=SimpleNamespace(name=" "))) is None
    assert guilds.guild_name(SimpleNamespace(guild=SimpleNamespace(name="Cool"))) == "Cool"


class _Response:
    def __init__(self) -> None:
        self.sent: list = []

    async def defer(self, **kw):
        pass


def _account_interaction(user):
    sent: list = []

    async def send(**kw):
        sent.append(kw)

    return SimpleNamespace(user=user, response=_Response(), followup=SimpleNamespace(send=send), sent=sent)


async def test_logout_and_relink_delete_visits(db) -> None:
    from lbzbot.cogs import account
    from tests.conftest import fake_user
    visits = guilds.GuildVisits(db)
    bot = SimpleNamespace(db=db, sync=_Sync(), visits=visits,
                          lb=SimpleNamespace(validate_token=None))
    await db.set_user(1, "ann_lb", None)
    await db.set_user(2, "bob_lb", None)
    for g in (5, 6):
        await visits.seen(g, 1, "Ann", now=T0)
        await visits.seen(g, 2, "Bob", now=T0)
    await visits.settle()

    # re-link to the same LB name keeps the visits; to another name deletes them
    async def validate(token):
        return names.pop(0)

    names = ["ANN_LB", "ann_new"]
    bot.lb.validate_token = validate
    for _ in range(2):
        modal = account.TokenModal(bot)
        modal.token.component._value = "0123abcd-0123-0123-0123-0123456789ab"
        await modal.on_submit(_account_interaction(fake_user(1, "Ann")))
        if names:
            assert len([r for r in await _visit_rows(db) if r[1] == 1]) == 2
    assert [r[1] for r in await _visit_rows(db)] == [2, 2]
    assert visits.seen(5, 1, "Ann", now=T0 + 60) is not None  # the debounce was reset too
    await visits.settle()

    # /logout: Bob's visits go, and a write still in flight does not bring them back
    visits.seen(7, 2, "Bob", now=T0 + 60)
    cog = account.Account(bot)
    inter = _account_interaction(fake_user(2, "Bob"))
    await account.Account.logout.callback(cog, inter)
    assert [r[1] for r in await _visit_rows(db)] == [1]
    assert "Disconnected" in inter.sent[0]["embed"].description
