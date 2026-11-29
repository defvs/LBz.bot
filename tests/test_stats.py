"""/topartists /topalbums /toptracks /recent: ranges, pagination, embeds, empty / 204 / 404 states.

Fixtures in tests/fixtures/stats/ are trimmed live LB responses ({"status", "params", "body"}).
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from stylus import art, embeds
from stylus.art import CoverArt
from stylus.cogs import stats
from stylus.cogs.stats import (
    KINDS,
    MAX_ITEMS,
    RANGE_CHOICES,
    RecentList,
    TopList,
    build_top_embed,
    format_span,
    range_bounds,
    top_page_count,
)
from stylus.errors import UserError
from stylus.http import NotFound
from stylus.lb.client import ListenBrainzClient
from stylus.lb.models import Listen, StatArtist, StatRecording, StatReleaseGroup, StatsPage, StatsRange
from stylus.services import Services

FIXTURES = Path(__file__).parent / "fixtures" / "stats"
NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"{name}.json").read_text())


class FakeHttp:
    """Answers LB paths from fixtures; `routes` maps a path to a fixture name or a callable(params)."""

    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def get_json(self, url: str, *, params: dict[str, Any] | None = None, token: str | None = None,
                       cache_ttl: float = 0) -> Any:
        path = urlsplit(url).path.removeprefix("/1")
        params = {k: v for k, v in (params or {}).items() if v is not None}
        self.calls.append((path, params))
        route = self.routes.get(path)
        if route is None:
            raise AssertionError(f"unexpected request {path} {params}")
        if callable(route):
            return route(params)
        rec = fixture(route)
        if rec["status"] == 404:
            raise NotFound(404, rec["body"]["error"], url)
        return rec["body"]

    async def head_status(self, url: str, *, cache_ttl: float = 0) -> int:
        self.calls.append(("HEAD " + url, {}))
        return 404


def services(routes: dict[str, Any]) -> tuple[Services, FakeHttp]:
    http = FakeHttp(routes)
    return Services(http=http, lb=ListenBrainzClient(http), mb=None), http  # type: ignore[arg-type]


def stats_route(name: str) -> Any:
    """Serve a stats fixture at any offset (items repeated), like a long list on LB."""
    body = fixture(name)["body"]

    def route(params: dict[str, Any]) -> Any:
        payload = dict(body["payload"])
        payload["offset"] = params.get("offset", 0)
        return {"payload": payload}
    return route


def count_calls(http: FakeHttp, path: str) -> int:
    return sum(1 for p, _ in http.calls if p == path)


# --- ranges ------------------------------------------------------------------------------------


def d(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


@pytest.mark.parametrize(("range_", "start", "end"), [
    (StatsRange.THIS_WEEK, d(2026, 11, 23), d(2026, 11, 30)),
    (StatsRange.WEEK, d(2026, 11, 16), d(2026, 11, 23)),
    (StatsRange.THIS_MONTH, d(2026, 11, 1), d(2026, 12, 1)),
    (StatsRange.MONTH, d(2026, 10, 1), d(2026, 11, 1)),
    (StatsRange.QUARTER, d(2026, 7, 1), d(2026, 10, 1)),
    (StatsRange.HALF_YEARLY, d(2026, 1, 1), d(2026, 7, 1)),
    (StatsRange.THIS_YEAR, d(2026, 1, 1), d(2027, 1, 1)),
    (StatsRange.YEAR, d(2025, 1, 1), d(2026, 1, 1)),
    (StatsRange.ALL_TIME, None, None),
])
def test_range_bounds_match_lb(range_: StatsRange, start: datetime | None, end: datetime | None) -> None:
    # values observed live on 2026-11-29 (docs/research/api.md 1.3)
    assert range_bounds(range_, NOW) == (start, end)


def test_range_bounds_year_and_quarter_edges() -> None:
    jan = d(2027, 1, 5, 8)
    assert range_bounds(StatsRange.MONTH, jan) == (d(2026, 12, 1), d(2027, 1, 1))
    assert range_bounds(StatsRange.QUARTER, jan) == (d(2026, 10, 1), d(2027, 1, 1))
    assert range_bounds(StatsRange.HALF_YEARLY, jan) == (d(2026, 7, 1), d(2027, 1, 1))
    monday = d(2026, 11, 30, 0, 0)
    assert range_bounds(StatsRange.THIS_WEEK, monday) == (monday, d(2026, 12, 7))


def test_range_bounds_match_live_payload() -> None:
    p = fixture("maladju_release_groups_month")["body"]["payload"]
    start, end = range_bounds(StatsRange.MONTH, datetime.fromtimestamp(p["last_updated"], UTC))
    assert (int(start.timestamp()), int(end.timestamp())) == (p["from_ts"], p["to_ts"])


def test_range_choices() -> None:
    assert [c.name for c in RANGE_CHOICES] == [
        "This week", "This month", "This year", "Last week", "Last month", "Last quarter", "Last half year",
        "Last year", "All time"]
    assert {c.value for c in RANGE_CHOICES} == {r.value for r in StatsRange}
    assert stats.parse_range(None) is StatsRange.WEEK
    assert stats.parse_range("half_yearly") is StatsRange.HALF_YEARLY
    with pytest.raises(UserError):
        stats.parse_range("last_week")


def test_format_span() -> None:
    ts = lambda x: int(x.timestamp())  # noqa: E731
    assert format_span(ts(d(2026, 11, 16)), ts(d(2026, 11, 23))) == "16-22 Nov 2026"
    assert format_span(ts(d(2026, 11, 30)), ts(d(2026, 12, 7))) == "30 Nov - 6 Dec 2026"
    assert format_span(ts(d(2025, 12, 29)), ts(d(2026, 1, 5))) == "29 Dec 2025 - 4 Jan 2026"
    assert format_span(ts(d(2026, 1, 1)), ts(d(2027, 1, 1))) == "1 Jan - 31 Dec 2026"


# --- pagination math ---------------------------------------------------------------------------


@pytest.mark.parametrize(("total", "pages"), [(0, 1), (1, 1), (10, 1), (11, 2), (1102, 100), (20695, 100)])
def test_top_page_count(total: int, pages: int) -> None:
    assert top_page_count(total) == pages


async def test_top_list_fetches_lazily_and_caches() -> None:
    path = "/stats/user/maladju/release-groups"
    svc, http = services({path: stats_route("maladju_release_groups_month")})
    top = TopList(svc, KINDS["albums"], "maladju", StatsRange.MONTH)
    await top.load()
    assert count_calls(http, path) == 1
    assert top.page_count == 100  # 1102 albums, LB serves the top 1000
    assert len(await top.items(0)) == 10
    assert len(await top.items(1)) == 10
    assert count_calls(http, path) == 1  # pages 1-10 come from the first chunk of 100
    await top.items(99)
    await top.items(99)
    assert count_calls(http, path) == 2
    assert http.calls[-1][1]["offset"] == 900 and http.calls[-1][1]["count"] == 100
    assert MAX_ITEMS == 1000


async def test_top_list_cover_of_first_album() -> None:
    svc, _ = services({"/stats/user/maladju/release-groups": "maladju_release_groups_month"})
    top = TopList(svc, KINDS["albums"], "maladju", StatsRange.MONTH)
    await top.load()
    first = top.first.items[0]
    assert top.cover is not None and first.caa_release_mbid in top.cover.thumb_url


async def test_top_artists_thumbnail_is_the_first_artists_photo(monkeypatch) -> None:
    svc, _ = services({"/stats/user/maladju/artists": "maladju_artists_week"})
    asked: list[str] = []

    async def artist_image(http: Any, mbid: str) -> CoverArt:
        asked.append(mbid)
        return CoverArt(thumb_url="https://x/250.jpg", large_url="https://x/1280.jpg", full_url="https://x/full.jpg")

    monkeypatch.setattr(art, "artist_image", artist_image)
    top = TopList(svc, KINDS["artists"], "maladju", StatsRange.WEEK)
    await top.load()
    assert asked == [top.first.items[0].mbid]
    embed = await top.render(0)
    assert embed.thumbnail.url == "https://x/full.jpg"  # full size, through embeds.apply_cover


async def test_top_artists_without_photo_have_no_thumbnail(monkeypatch) -> None:
    svc, _ = services({"/stats/user/maladju/artists": "maladju_artists_week"})

    async def artist_image(http: Any, mbid: str) -> None:
        raise NotFound(404, "no", "https://www.wikidata.org/w/api.php")

    monkeypatch.setattr(art, "artist_image", artist_image)
    top = TopList(svc, KINDS["artists"], "maladju", StatsRange.WEEK)
    await top.load()
    assert (await top.render(0)).thumbnail.url is None


# --- empty states ------------------------------------------------------------------------------


async def test_unknown_user() -> None:
    svc, _ = services({"/stats/user/nonexistent_user_zq9x/artists": "unknown_user"})
    with pytest.raises(UserError, match="ListenBrainz user nonexistent\\\\_user\\\\_zq9x was not found."):
        await stats.render_top(svc, "artists", "nonexistent_user_zq9x", StatsRange.WEEK)


async def test_204_without_listens_in_range() -> None:
    # rob: stats 204 for last week, newest listen in Feb 2026
    svc, http = services({"/stats/user/rob/artists": "rob_artists_week", "/user/rob/listens": "rob_listens_1"})
    with pytest.raises(UserError) as err:
        await stats.render_top(svc, "artists", "rob", StatsRange.WEEK)
    assert err.value.message == "No listens for rob last week."
    _, params = http.calls[-1]
    assert params["count"] == 1 and "max_ts" in params


def _listens_route(ts: int | None) -> Any:
    listens = [] if ts is None else [{"listened_at": ts, "user_name": "rob",
                                      "track_metadata": {"artist_name": "A", "track_name": "T"}}]
    return lambda params: {"payload": {"count": len(listens), "listens": listens,
                                       "latest_listen_ts": ts or 0}}


async def test_204_not_calculated_yet() -> None:
    recent = int((datetime.now(UTC) - timedelta(hours=1)).timestamp())
    svc, _ = services({"/stats/user/rob/artists": "rob_artists_week", "/user/rob/listens": _listens_route(recent)})
    with pytest.raises(UserError) as err:
        await stats.render_top(svc, "artists", "rob", StatsRange.THIS_WEEK)
    assert err.value.message == "ListenBrainz has not calculated statistics for rob yet (this week)."


async def test_204_no_listens_at_all() -> None:
    svc, _ = services({"/stats/user/rob/artists": "rob_artists_week", "/user/rob/listens": _listens_route(None)})
    with pytest.raises(UserError) as err:
        await stats.render_top(svc, "artists", "rob", StatsRange.ALL_TIME)
    assert err.value.message == "rob has no listens yet."


async def test_empty_range() -> None:
    def empty(params: dict[str, Any]) -> Any:
        return {"payload": {"artists": [], "count": 0, "offset": 0, "range": "week", "total_artist_count": 0,
                            "user_id": "rob", "from_ts": 1, "to_ts": 2, "last_updated": 3}}
    svc, _ = services({"/stats/user/rob/artists": empty})
    with pytest.raises(UserError, match="No listens for rob last week."):
        await stats.render_top(svc, "artists", "rob", StatsRange.WEEK)


# --- top list embeds ---------------------------------------------------------------------------


def page_of(name: str, key: str, parser: Any, total_key: str) -> StatsPage[Any]:
    p = fixture(name)["body"]["payload"]
    return ListenBrainzClient._page(p, key, total_key, parser, p["user_id"], p["range"])


def test_top_albums_embed() -> None:
    meta = page_of("maladju_release_groups_month", "release_groups", StatReleaseGroup.parse,
                   "total_release_group_count")
    embed = build_top_embed(KINDS["albums"], meta, meta.items[10:20], index=1, page_count=100, username="maladju",
                            avatar_url="https://cdn.discordapp.com/avatars/1/a.png", now=NOW)
    assert embed.title == "Top albums last month"
    assert embed.url == "https://listenbrainz.org/user/maladju/stats/top-albums/?range=month"
    assert embed.author.name == "maladju" and embed.author.url == "https://listenbrainz.org/user/maladju/"
    assert embed.author.icon_url == "https://cdn.discordapp.com/avatars/1/a.png"
    assert embed.footer.text == "Page 2/100 · 1,102 albums · 1-31 Oct 2026 · Updated 28 Nov"
    lines = embed.description.split("\n")
    assert len(lines) == 10
    assert lines[0].startswith("11. ") and lines[-1].startswith("20. ")
    assert all(re.search(r" - \*[\d,]+ listens?\*$", ln) for ln in lines)
    assert re.fullmatch(r"11\. \*\*\[Solar Fields\]\(https://listenbrainz.org/artist/[0-9a-f-]{36}/\) - "
                        r"\[Origin # 04\]\(https://listenbrainz.org/album/[0-9a-f-]{36}/\)\*\* - \*17 listens\*",
                        lines[0])
    # rank 14 has no release group MBID: it links to a search, never to a dead page
    assert "search_type=album" in lines[3]
    assert len(embed) <= embeds.TOTAL_MAX


def test_top_tracks_and_artists_embed() -> None:
    meta = page_of("maladju_recordings_this_month", "recordings", StatRecording.parse, "total_recording_count")
    embed = build_top_embed(KINDS["tracks"], meta, meta.items[:10], index=0, page_count=3, username="maladju",
                            now=NOW)
    assert embed.title == "Top tracks this month"
    assert embed.footer.text.startswith("Page 1/3 · ") and "1-30 Nov 2026" in embed.footer.text
    assert embed.description.startswith("1. **")
    assert "listenbrainz.org/track/" in embed.description

    meta = page_of("mr_monkey_artists_all_time", "artists", StatArtist.parse, "total_artist_count")
    embed = build_top_embed(KINDS["artists"], meta, meta.items[:10], index=0, page_count=100, username="mr_monkey",
                            now=NOW)
    assert embed.title == "Top artists of all time"
    assert embed.url == "https://listenbrainz.org/user/mr_monkey/stats/top-artists/?range=all_time"
    assert embed.footer.text == "Page 1/100 · 13,421 artists · Updated 25 Oct"  # no 2002-... span for all time
    assert "listenbrainz.org/artist/" in embed.description


def test_quarter_title_links_to_plain_stats_chart() -> None:
    meta = StatsPage(items=(), total_count=5, offset=0, range=StatsRange.QUARTER, user_name="a b/c")
    embed = build_top_embed(KINDS["artists"], meta, [], index=0, page_count=1, username="a b/c", now=NOW)
    assert embed.title == "Top artists last quarter"
    assert embed.url == "https://listenbrainz.org/user/a%20b%2Fc/stats/top-artists/"


def test_long_names_fit_discord_limits() -> None:
    name = "東京事変" * 60 + "*_~|`>[]"
    items = [StatRecording(artist_name=name, title=name, recording_mbid=None, listen_count=12345)
             for _ in range(10)]
    meta = StatsPage(items=tuple(items), total_count=10, offset=0, range=StatsRange.WEEK, user_name="u",
                     from_ts=1, to_ts=2)
    embed = build_top_embed(KINDS["tracks"], meta, items, index=0, page_count=1, username="u", now=NOW)
    assert len(embed.description) <= embeds.DESCRIPTION_MAX
    assert len(embed) <= embeds.TOTAL_MAX
    lines = embed.description.split("\n")
    assert len(lines) == 10 and lines[-1].startswith("10. ") and lines[-1].endswith("*12,345 listens*")
    assert "\\*\\_\\~" not in embed.description  # names were cut before escaping, so no escape is split


def test_links_dropped_only_where_needed() -> None:
    name = "東京事変" * 10 + "*_~"
    items = [StatRecording(artist_name=name, title=name, recording_mbid=None, listen_count=1) for _ in range(10)]
    lines = [stats.track_line(x) for x in items]
    assert sum(len(x.linked) for x in lines) > embeds.DESCRIPTION_MAX
    text = stats.fit_lines(lines, start=1)
    assert len(text) <= embeds.DESCRIPTION_MAX
    linked = [ln for ln in text.split("\n") if "(https://" in ln]
    assert 1 <= len(linked) < 10
    assert all(ln.endswith("*1 listen*") for ln in text.split("\n"))


def test_multi_artist_credit_links_each_artist() -> None:
    item = StatRecording.parse({
        "artist_name": "Röyksopp feat. Robyn", "track_name": "Do It Again", "listen_count": 3,
        "recording_mbid": "11111111-1111-1111-1111-111111111111",
        "artists": [{"artist_credit_name": "Röyksopp", "artist_mbid": "1c70a3fc-fa3c-4be1-8b55-c3192db8a884",
                     "join_phrase": " feat. "},
                    {"artist_credit_name": "Robyn", "artist_mbid": "22222222-2222-2222-2222-222222222222",
                     "join_phrase": ""}]})
    assert stats.track_line(item).linked == (
        "**[Röyksopp](https://listenbrainz.org/artist/1c70a3fc-fa3c-4be1-8b55-c3192db8a884/) feat. "
        "[Robyn](https://listenbrainz.org/artist/22222222-2222-2222-2222-222222222222/) - "
        "[Do It Again](https://listenbrainz.org/track/11111111-1111-1111-1111-111111111111/)** - *3 listens*")
    assert stats.track_line(item).plain == "**Röyksopp feat. Robyn - Do It Again** - *3 listens*"


def test_names_are_sanitized() -> None:
    item = StatArtist(name="*NSYNC_ [live]", mbid="0b8b5c4f-0000-0000-0000-000000000000", listen_count=1)
    line = stats.artist_line(item).linked
    assert "\\*NSYNC\\_ \\[live\\]" in line and line.endswith("*1 listen*")


def test_fit_lines_drops_longest_links_first() -> None:
    lines = [stats.Line("[a](" + "x" * 50 + ")", "a"), stats.Line("[b](" + "y" * 500 + ")", "b")]
    assert stats.fit_lines(lines, limit=100) == "[a](" + "x" * 50 + ")\nb"


# --- /recent -----------------------------------------------------------------------------------


def synthetic_listens(params: dict[str, Any]) -> Any:
    """1000 listens one minute apart, newest at NOW; honours count and max_ts."""
    top = int(NOW.timestamp())
    max_ts = int(params.get("max_ts") or top + 1)
    count = int(params["count"])
    out = []
    for i in range(1000):
        ts = top - 60 * i
        if ts < max_ts:
            out.append({"listened_at": ts, "user_name": "maladju",
                        "track_metadata": {"artist_name": f"Artist {i}", "track_name": f"Title {i}"}})
        if len(out) == count:
            break
    return {"payload": {"count": len(out), "listens": out, "latest_listen_ts": top}}


async def test_recent_with_playing_now_from_fixtures() -> None:
    svc, http = services({
        "/user/maladju/playing-now": "maladju_playing_now",
        "/user/maladju/listens": "maladju_listens",
        "/user/maladju/listen-count": "maladju_listen_count",
    })
    recent = await stats.render_recent(svc, "maladju")
    # 14 recorded listens (trimmed fixture, so the history ends there) + the playing-now track
    assert recent.exhausted and recent.available == 15 and recent.page_count == 3
    # the playing-now track has no MBIDs: the thumbnail is the newest submitted listen's cover
    vla = fixture("maladju_listens")["body"]["payload"]["listens"][0]["track_metadata"]["mbid_mapping"]
    assert recent.cover is not None and vla["caa_release_mbid"] in recent.cover.thumb_url
    embed = await recent.render(0)
    blocks = embed.description.split("\n")
    # playing-now track has no MBIDs: every part links to an LB search
    assert re.fullmatch(r"\*\*\[Trifonic\]\(\S+search_type=artist\) - \[Parks On Fire\]\(\S+search_type=track\)\*\*",
                        blocks[0])
    assert re.fullmatch(r"-# Now playing · \[Trifonic\]\(\S+\) - \[Emergence\]\(\S+search_type=album\)", blocks[1])
    assert re.fullmatch(r"\*\*\[Carbon Based Lifeforms\]\(https://listenbrainz.org/artist/\S+/\) - "
                        r"\[Vla\]\(https://listenbrainz.org/track/\S+/\)\*\*", blocks[2])
    assert re.fullmatch(r"-# <t:1795947856:R> · \[Carbon Based Lifeforms\]\(\S+\) - "
                        r"\[Vla\]\(https://listenbrainz.org/album/\S+/\)", blocks[3])
    assert len(blocks) == 12  # 6 entries, two lines each
    assert embed.title == "Recent listens" and embed.url == "https://listenbrainz.org/user/maladju/"
    total = fixture("maladju_listen_count")["body"]["payload"]["count"]
    assert embed.footer.text == f"Page 1/3 · {total:,} listens"
    last = await recent.render(2)
    assert len(last.description.split("\n")) == 6  # entries 13-15
    assert count_calls(http, "/user/maladju/listens") == 1


async def test_recent_pages_back_with_max_ts() -> None:
    svc, http = services({
        "/user/maladju/playing-now": lambda p: {"payload": {"count": 0, "listens": []}},
        "/user/maladju/listens": synthetic_listens,
        "/user/maladju/listen-count": lambda p: {"payload": {"count": 1000}},
    })
    recent = await stats.render_recent(svc, "maladju")
    assert recent.page_count == 84  # RECENT_MAX = 500 listens, 6 per page
    first = await recent.entries(0)
    assert [x.track.artist_name for x in first] == [f"Artist {i}" for i in range(6)]
    assert count_calls(http, "/user/maladju/listens") == 1
    page = await recent.entries(16)  # listens 96-101 need a second request
    assert [x.track.title for x in page] == [f"Title {i}" for i in range(96, 102)]
    calls = [p for path, p in http.calls if path == "/user/maladju/listens"]
    assert len(calls) == 2 and calls[1]["max_ts"] == int(NOW.timestamp()) - 60 * 99
    last = await recent.entries(83)
    assert [x.track.title for x in last] == ["Title 498", "Title 499"]
    assert len([1 for path, _ in http.calls if path == "/user/maladju/listens"]) == 5


async def test_recent_drops_submitted_copy_of_playing_track() -> None:
    now = int(datetime.now(UTC).timestamp())
    tm = {"artist_name": "A", "track_name": "T", "additional_info": {"duration_ms": 200000}}
    listens = [{"listened_at": now - 30, "user_name": "u", "track_metadata": tm},
               {"listened_at": now - 400, "user_name": "u", "track_metadata": {"artist_name": "B", "track_name": "S"}}]
    svc, _ = services({
        "/user/u/playing-now": lambda p: {"payload": {"count": 1, "listens": [{"playing_now": True, "user_name": "u",
                                                                              "track_metadata": tm}]}},
        "/user/u/listens": lambda p: {"payload": {"count": 2, "listens": listens}},
        "/user/u/listen-count": lambda p: {"payload": {"count": 2}},
    })
    recent = await stats.render_recent(svc, "u")
    entries = await recent.entries(0)
    assert [(e.playing_now, e.track.artist_name) for e in entries] == [(True, "A"), (False, "B")]


async def test_recent_unknown_user_and_no_listens() -> None:
    svc, _ = services({"/user/nobody/playing-now": "unknown_user", "/user/nobody/listens": "unknown_user",
                       "/user/nobody/listen-count": "unknown_user"})
    with pytest.raises(UserError, match="was not found"):
        await stats.render_recent(svc, "nobody")
    svc, _ = services({"/user/u/playing-now": lambda p: {"payload": {"count": 0, "listens": []}},
                       "/user/u/listens": lambda p: {"payload": {"count": 0, "listens": []}},
                       "/user/u/listen-count": lambda p: {"payload": {"count": 0}}})
    with pytest.raises(UserError, match="^u has no listens yet.$"):
        await stats.render_recent(svc, "u")


def test_recent_line_without_album() -> None:
    listen = Listen.parse({"listened_at": 1795660101, "user_name": "u",
                           "track_metadata": {"artist_name": "Lana Del Rey", "track_name": "Summertime Sadness"}})
    line = stats.recent_line(listen).linked
    assert line.endswith("\n-# <t:1795660101:R>")
    assert "search_type=track" in line
