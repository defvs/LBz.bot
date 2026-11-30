"""/track /album /artist: query parsing, ranking, cards built from recorded responses, artist images,
the no-results and no-token cases.

Fixtures in tests/fixtures/search/ are trimmed live responses (see record.py there): Radiohead,
OK Computer and Let Down, for the user Dilucas; the searches the ranking tests use ("get lucky",
"karma police", "blackstar", "kino") with their LB popularity; slices of LB's sitewide top lists. The
token-only `top-recordings-for-artist` / `top-release-groups-for-artist` payloads are written inline in
the same shape (the recorder has no token).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from lbzbot import art, links
from lbzbot.cogs import search
from lbzbot.cogs.search import (
    Cards,
    album_global_tracks,
    album_user_tracks,
    build_embed,
    cross_field_query,
    group_recordings,
    lb_tracklist,
    match_rank,
    Ref,
    parse_ref,
    rank_artists,
    rank_release_groups,
    render,
    resolve_ref,
    sitewide_matches,
    sitewide_recording,
    split_query,
    suggestions,
)
from lbzbot.errors import UserError
from lbzbot.http import TTLCache
from lbzbot.lb.models import Popularity, StatRecording
from lbzbot.library import Library
from lbzbot.mb.client import MBArtist, MBRecording, MBReleaseGroup

FIXTURES = Path(__file__).parent / "fixtures" / "search"
LB = "https://api.listenbrainz.org/1"
MB = "https://musicbrainz.org/ws/2"
RADIOHEAD = "a74b1b7f-71a5-4011-9441-d0b5e4122711"
OK_COMPUTER = "b1392450-e666-3926-a536-22c65f834433"
OK_COMPUTER_RELEASE = "30702389-5c67-4438-9ea0-2351c8de0f1d"
OK_COMPUTER_LB_RELEASE = "1834eae1-741b-3c03-9ca5-0df3decb43ea"  # LB's tracklist: the most listened release
GET_LUCKY = "833f00e1-781f-4edd-90e4-e52712618862"  # Random Access Memories version
KARMA_POLICE = "9e2ad5bc-c6f9-40d2-a36f-3122ee2072a3"
BLACKSTAR = "1fd18f5b-9a92-41fd-a590-da6b5cc60d85"  # David Bowie - ★ (the album)
KINO = "064db6e8-fdfb-4acb-a327-fc2de75b37de"  # Кино
LET_DOWN = "47b02a82-c3bf-4647-b894-dd1c8f608e7f"
USER = "Dilucas"
UNAUTHORIZED = {"code": 401, "error": "You need to provide an Authorization header."}


def fx(name: str) -> Any:
    return json.loads((FIXTURES / f"{name}.json").read_text())


def pops(name: str, key: str) -> dict[str, Popularity]:
    return {p.mbid: p for p in (Popularity.parse(x, key) for x in fx(name))}


@pytest.fixture(autouse=True)
def fresh_caches(monkeypatch):
    monkeypatch.setattr(art, "_artist_images", TTLCache(max_size=64))


@pytest.fixture
def cards(services):
    services.http.limiter("musicbrainz.org").policy.min_interval = 0
    return Cards(services)


def stats(mocked, kind: str) -> None:
    key = kind.replace("-", "_")
    mocked.get(f"{LB}/stats/user/{USER}/{kind}", payload=fx(f"lb_stats_{key}_{USER.lower()}"))


def description_lines(embed) -> list[str]:
    return (embed.description or "").split("\n")


# --- query parsing ---------------------------------------------------------------------------------


@pytest.mark.parametrize(("query", "expected"), [
    ("Radiohead - Creep", ("Radiohead", "Creep")),
    ("  AC/DC  –  T.N.T. ", ("AC/DC", "T.N.T.")),
    ("Daft Punk — Get Lucky", ("Daft Punk", "Get Lucky")),
    ("Röyksopp | Some Resolve", ("Röyksopp", "Some Resolve")),
    ("Röyksopp|Some Resolve", ("Röyksopp", "Some Resolve")),
    ("Jay-Z - 99 Problems", ("Jay-Z", "99 Problems")),
    ("Jay-Z", (None, "Jay-Z")),
    ("t.A.T.u. - Нас не догонят", ("t.A.T.u.", "Нас не догонят")),
    ("坂本龍一 - Merry Christmas Mr. Lawrence", ("坂本龍一", "Merry Christmas Mr. Lawrence")),
    ("ok computer", (None, "ok computer")),
    (" - Creep", (None, "- Creep")),
])
def test_split_query(query, expected):
    assert split_query(query) == expected


@pytest.mark.parametrize(("query", "expected"), [
    (f"mbid:{LET_DOWN}", Ref(LET_DOWN)),
    (LET_DOWN.upper(), Ref(LET_DOWN)),
    (f"https://musicbrainz.org/recording/{LET_DOWN}", Ref(LET_DOWN, "track")),
    (f"https://listenbrainz.org/album/{OK_COMPUTER}/", Ref(OK_COMPUTER, "album")),
    (f"https://musicbrainz.org/release-group/{OK_COMPUTER}", Ref(OK_COMPUTER, "album")),
    (f"https://musicbrainz.org/release/{OK_COMPUTER_RELEASE}", Ref(OK_COMPUTER_RELEASE, "release")),
    (f"https://musicbrainz.org/work/{LET_DOWN}", Ref(LET_DOWN, "work")),
    ("let down", None),
    ("mbid:not-a-uuid", None),
])
def test_parse_ref(query, expected):
    assert parse_ref(query) == expected


async def test_pasted_url_entity_is_respected(cards, mocked):
    assert await resolve_ref(cards.services, "album", Ref(OK_COMPUTER, "album")) == OK_COMPUTER
    assert await resolve_ref(cards.services, "track", Ref(LET_DOWN)) == LET_DOWN  # autocomplete pick
    # a release opens its album
    mocked.get(f"{MB}/release/{OK_COMPUTER_RELEASE}", payload={  # shape of /release/{id}?inc=release-groups
        "id": OK_COMPUTER_RELEASE, "title": "OK Computer", "release-group": {"id": OK_COMPUTER, "title": "OK Computer"}})
    assert await resolve_ref(cards.services, "album", Ref(OK_COMPUTER_RELEASE, "release")) == OK_COMPUTER
    with pytest.raises(UserError, match="That link is to a track. Use /track for it."):
        await resolve_ref(cards.services, "album", Ref(LET_DOWN, "track"))
    with pytest.raises(UserError, match="That link is to an album. Use /album for it."):
        await resolve_ref(cards.services, "track", Ref(OK_COMPUTER_RELEASE, "release"))
    with pytest.raises(UserError, match="not to an artist, album or track"):
        await resolve_ref(cards.services, "artist", Ref(LET_DOWN, "work"))


def test_cross_field_query():
    assert cross_field_query(("recording", "artist"), "radiohead creep") == (
        '(recording:"radiohead" OR artist:"radiohead") AND (recording:"creep" OR artist:"creep")')
    # punctuation (quotes, Lucene operators) never reaches the query
    assert cross_field_query(("recording", "artist"), 'say "hi" AND:(x') == (
        '(recording:"say" OR artist:"say") AND (recording:"hi" OR artist:"hi") AND '
        '(recording:"and" OR artist:"and") AND (recording:"x" OR artist:"x")')
    assert cross_field_query(("recording", "artist"), "  ") is None
    many = cross_field_query(("recording", "artist"), " ".join(f"w{i}" for i in range(30)))
    assert many is not None and many.count(" AND ") == 11


def test_match_rank_tiers():
    q = {"radiohead", "creep"}
    assert match_rank(q, "Radiohead", "Creep")[0] == 0
    assert match_rank(q, "Radiohead", "Creep (acoustic)")[0] == 1
    assert match_rank(q, "Prince", "Creep")[0] == 2
    assert match_rank(q, "Radiohead", "Creep") < match_rank(q, "Radiohead", "Creep (acoustic)")
    # a title of symbols is matched by its alias: the words left after the artist's count as the title
    assert match_rank({"david", "bowie", "blackstar"}, "David Bowie", "★")[0] == 0
    assert match_rank({"blackstar"}, "David Bowie", "★")[0] == 0


# --- ranking ---------------------------------------------------------------------------------------


def test_group_recordings_from_search():
    recs = [MBRecording.parse(x) for x in fx("mb_search_recording")["recordings"]]
    found = group_recordings(recs, "Radiohead - Let Down", None)
    assert found[0].artist == "Radiohead" and found[0].title == "Let Down"
    assert len({(c.artist, c.title) for c in found}) == len(found)  # one candidate per distinct track
    assert sum(len(c.members) for c in found) <= len(recs)


def _rec(mbid: str, artist: str, title: str, releases: int) -> MBRecording:
    return MBRecording.parse({"id": mbid, "title": title, "artist-credit": [{"name": artist, "artist": {"id": mbid}}],
                              "releases": [{"id": f"r{i}", "title": "X", "status": "Official"}
                                           for i in range(releases)]})


def test_group_recordings_prefers_the_track_on_more_releases():
    cover = _rec("00000000-0000-0000-0000-000000000001", "Daft Punk", "Get Lucky", 1)
    real = _rec("00000000-0000-0000-0000-000000000002", "Daft Punk feat. Pharrell Williams", "Get Lucky", 35)
    found = group_recordings([cover, real], "Daft Punk - Get Lucky", None)
    assert [c.mbid for c in found] == [real.mbid, cover.mbid]


def test_group_recordings_library_first():
    a = _rec("00000000-0000-0000-0000-000000000001", "Dragonette", "Get Lucky", 5)
    b = _rec("00000000-0000-0000-0000-000000000002", "Daft Punk", "Get Lucky", 1)
    lib = Library.build("recordings", USER, (StatRecording.parse(
        {"artist_name": "Daft Punk", "track_name": "Get Lucky", "listen_count": 3, "recording_mbid": b.mbid}),),
        1, None)
    assert group_recordings([a, b], "get lucky", lib)[0].mbid == b.mbid


def test_rank_release_groups_from_search():
    rgs = [MBReleaseGroup.parse(x) for x in fx("mb_search_release_group")["release-groups"]]
    found = rank_release_groups(rgs, "ok computer", None)
    assert (found[0].artist, found[0].title, found[0].mbid) == ("Radiohead", "OK Computer", OK_COMPUTER)
    assert found[0].hint and found[0].hint.startswith("1997")


def test_rank_artists_from_search():
    found = rank_artists([MBArtist.parse(x) for x in fx("mb_search_artist")["artists"]], None)
    assert found[0].mbid == RADIOHEAD
    assert "Group" in (found[0].hint or "")


def _get_lucky_recordings() -> list[MBRecording]:
    found = [MBRecording.parse(x) for x in fx("mb_search_recording_get_lucky")["recordings"]]
    top = [StatRecording.parse(x) for x in fx("lb_sitewide_recordings")["payload"]["recordings"]]
    extra = [sitewide_recording(r) for r in sitewide_matches(top, "get lucky", lambda r: r.artist_name,
                                                             lambda r: r.title)]
    return [*found, *extra]


def test_title_only_search_finds_the_famous_version():
    """'get lucky': MB ranks 840 matches equally; the most listened one is Daft Punk's album version,
    which MB's first 100 hits don't hold (LB's sitewide top list does)."""
    recs = _get_lucky_recordings()
    listens = pops("lb_popularity_recording_get_lucky", "recording_mbid")
    found = group_recordings(recs, "get lucky", None, listens, complete=False)
    best = found[0]
    assert best.artist == "Daft Punk feat. Pharrell Williams & Nile Rodgers" and best.title == "Get Lucky"
    assert best.mbid == GET_LUCKY and best.listens == listens[GET_LUCKY].total_listen_count
    assert best.complete  # a sitewide top entry is the recording listens map to
    # the track groups every Daft Punk "Get Lucky" recording; it ranks on their summed listens
    assert len(best.members) > 1 and best.total_listens > best.listens
    assert found[1].artist == "New Young Pony Club"
    # without popularity the famous version is not first: the ranking is what finds it
    assert group_recordings(recs, "get lucky", None)[0].mbid != GET_LUCKY


def test_more_listens_beat_more_artist_words():
    """'karma police': Radiohead's song, not a song called "Karma" by an artist called "... Police"."""
    recs = [MBRecording.parse(x) for x in fx("mb_search_recording_karma_police")["recordings"]]
    listens = pops("lb_popularity_recording_karma_police", "recording_mbid")
    found = group_recordings(recs, "karma police", None, listens, complete=False)
    assert (found[0].artist, found[0].title) == ("Radiohead", "Karma Police")
    assert found[0].mbid == KARMA_POLICE
    assert found[0].listens == max(listens[r.mbid].total_listen_count or 0 for r in recs if r.mbid in listens)


async def test_track_search_end_to_end(cards, mocked):
    mocked.get(f"{LB}/stats/sitewide/recordings", payload=fx("lb_sitewide_recordings"))
    mocked.get(f"{MB}/recording", payload=fx("mb_search_recording_get_lucky"))
    mocked.post(f"{LB}/popularity/recording", payload=fx("lb_popularity_recording_get_lucky"))
    found = await search.search(cards, "track", "get lucky")
    assert found[0].mbid == GET_LUCKY
    (req,) = mocked.requests[("GET", f"{MB}/recording")]
    assert req.kwargs["params"]["limit"] == search.TRACK_SEARCH_LIMIT
    # the sitewide list is fetched once and kept
    mocked.get(f"{MB}/recording", payload=fx("mb_search_recording_get_lucky"))
    await search.search(cards, "track", "get lucky")
    assert len(mocked.requests[("GET", f"{LB}/stats/sitewide/recordings")]) == 1


async def test_track_search_survives_a_musicbrainz_outage(cards, mocked):
    mocked.get(f"{LB}/stats/sitewide/recordings", payload=fx("lb_sitewide_recordings"))
    mocked.get(f"{MB}/recording", status=503, payload={"error": "The MusicBrainz web server is currently busy."})
    mocked.post(f"{LB}/popularity/recording", payload=fx("lb_popularity_recording_get_lucky"))
    found = await search.search(cards, "track", "get lucky")
    assert [c.mbid for c in found] == [GET_LUCKY]  # LB's sitewide top list alone


async def test_search_down_means_one_search_only(cards, mocked):
    from lbzbot.http import SearchUnavailable

    cards.services.http.max_retries = 1
    mocked.get(f"{LB}/stats/sitewide/recordings", payload=fx("lb_sitewide_recordings"))
    for _ in range(2):  # the narrowed search and its one retry; no cross-field search after it
        mocked.get(f"{MB}/recording", status=503, headers={"Retry-After": "0"}, payload={"error": "busy"})
    with pytest.raises(SearchUnavailable):
        await search.search(cards, "track", "Nobody - Nothing Like This")
    assert mocked.routes == []


def test_title_named_like_its_artist_does_not_win():
    """'intro': The xx's "Intro" (listened) over "Intro" by an artist called Intro."""
    named = _rec("00000000-0000-0000-0000-000000000001", "Intro", "Intro", 3)
    xx = _rec("00000000-0000-0000-0000-000000000002", "The xx", "Intro", 3)
    listens = {xx.mbid: Popularity(xx.mbid, 5_000_000, 400_000), named.mbid: Popularity(named.mbid, 40, 5)}
    assert [c.artist for c in group_recordings([named, xx], "intro", None, listens)] == ["The xx", "Intro"]


def test_album_found_by_its_releases_titles():
    """'blackstar': Bowie's album is titled "★"; its releases (and alias) say Blackstar."""
    rgs = [MBReleaseGroup.parse(x) for x in fx("mb_search_release_group_blackstar")["release-groups"]]
    listens = pops("lb_popularity_release_group_blackstar", "release_group_mbid")
    found = rank_release_groups(rgs, "blackstar", None, listens)
    assert (found[0].mbid, found[0].artist, found[0].title) == (BLACKSTAR, "David Bowie", "★")
    assert found[0].listens == listens[BLACKSTAR].total_listen_count


def test_artist_alias_match_ranked_by_listens():
    """'kino': Кино (alias Kino) over the other artists named Kino."""
    artists = [MBArtist.parse(x) for x in fx("mb_search_artist_kino")["artists"]]
    listens = pops("lb_popularity_artist_kino", "artist_mbid")
    found = rank_artists(artists, None, "kino", listens)
    assert (found[0].mbid, found[0].artist) == (KINO, "Кино")
    assert found[0].listens == listens[KINO].total_listen_count


def test_suggestions_from_library():
    lib = Library.build("recordings", USER, tuple(StatRecording.parse(x) for x in
                                                  fx("lb_stats_recordings_dilucas")["payload"]["recordings"]),
                        9674, None)
    choices = suggestions(lib, "let dow")
    assert choices[0].name == "Radiohead - Let Down" and choices[0].value == f"mbid:{LET_DOWN}"
    assert suggestions(lib, "zzzz") == [] and suggestions(None, "let") == []
    assert len(suggestions(lib, "")) == 25


# --- track card ------------------------------------------------------------------------------------


def _track_routes(mocked, *, popularity: dict[str, Any]) -> None:
    mocked.get(f"{LB}/metadata/recording/", payload=fx("lb_metadata_recording"))
    stats(mocked, "recordings")
    mocked.get(f"{LB}/feedback/user/{USER}/get-feedback-for-recordings", payload=fx("lb_feedback"))
    mocked.post(f"{LB}/popularity/recording", **popularity)


async def test_track_card(cards, mocked):
    _track_routes(mocked, popularity={"payload": fx("lb_popularity_let_down")})
    card = await cards.track(LET_DOWN, username=USER, token=None)
    embed = build_embed(card)
    lines = description_lines(embed)
    artist_link = f"[Radiohead]({links.lb_artist(RADIOHEAD)})"
    assert lines[0] == f"**{artist_link} - [Let Down]({links.lb_track(LET_DOWN)})**"
    assert lines[1] == f"[OK Computer]({links.lb_album(OK_COMPUTER)})"
    assert lines[2].startswith("4:59 · Released 1997-05-21")
    pop = fx("lb_popularity_let_down")[0]
    assert f"**{pop['total_listen_count']:,}** listens · **{pop['total_user_count']:,}** listeners" in embed.description
    assert f"**3,282** listens by **{USER}** · #1 of 9,674 tracks" in embed.description
    assert embed.footer.text.startswith(f"Stats for {USER} as of ")
    assert "/login" not in embed.footer.text
    assert embed.thumbnail.url == f"https://coverartarchive.org/release/{OK_COMPUTER_RELEASE}/43287476628"
    assert embed.title is None and embed.author.name


async def test_track_card_without_token_when_popularity_is_refused(cards, mocked):
    _track_routes(mocked, popularity={"status": 401, "payload": UNAUTHORIZED})
    card = await cards.track(LET_DOWN, username=USER, token=None)
    embed = build_embed(card)
    assert card.needs_token and card.popularity is None
    assert "listeners" not in embed.description
    assert embed.footer.text.endswith("Global listens need /login")
    assert "listens by" in embed.description  # the keyless rows stay


async def test_track_card_sends_the_invoker_token(cards, mocked):
    _track_routes(mocked, popularity={"payload": fx("lb_popularity_let_down")})
    await cards.track(LET_DOWN, username=USER, token="invoker-token")
    (req,) = mocked.requests[("POST", f"{LB}/popularity/recording")]
    assert req.kwargs["headers"]["Authorization"] == "Token invoker-token"


# --- album card ------------------------------------------------------------------------------------


def _album_routes(mocked, *, user: bool, releases: bool = True) -> None:
    mocked.get(f"{LB}/metadata/release_group/", payload=fx("lb_metadata_release_group_tracks"))
    mocked.get(f"{LB}/stats/release-group/{OK_COMPUTER}/listeners", payload=fx("lb_release_group_listeners"))
    if user:
        stats(mocked, "release-groups")
        stats(mocked, "recordings")
    if releases:  # no token: the album's listens are summed over its releases
        mocked.get(f"{MB}/release", payload=fx("mb_browse_releases_ok_computer"))
        mocked.post(f"{LB}/popularity/release", payload=fx("lb_popularity_release_ok_computer"))
    mocked.post(f"{LB}/popularity/recording", payload=fx("lb_popularity_ok_computer_tracks"))


def _release_sum() -> int:
    return sum(x["total_listen_count"] or 0 for x in fx("lb_popularity_release_ok_computer"))


TOP_ALBUMS_FOR_ARTIST = [  # shape of /popularity/top-release-groups-for-artist (token only)
    {"artist": {"artist_credit_id": 1, "artist_credit_mbids": [RADIOHEAD], "artist_credit_name": "Radiohead",
                "artists": [{"artist_credit_name": "Radiohead", "artist_mbid": RADIOHEAD, "join_phrase": ""}]},
     "release_group": {"caa_id": 1, "caa_release_mbid": OK_COMPUTER_RELEASE, "date": "1997-05-21",
                       "name": "OK Computer", "type": "Album"},
     "release_group_mbid": OK_COMPUTER, "total_listen_count": 24384321, "total_user_count": 357020},
]


async def test_album_card_for_a_user(cards, mocked):
    _album_routes(mocked, user=True)
    card = await cards.album(OK_COMPUTER, username=USER, token=None)
    embed = build_embed(card)
    lines = description_lines(embed)
    assert lines[0] == f"**[Radiohead]({links.lb_artist(RADIOHEAD)}) - [OK Computer]({links.lb_album(OK_COMPUTER)})**"
    assert lines[1] == "Album · Released 1997-05-21 · 12 tracks · 53:28"
    # all-time listens from LB popularity (the source of the track counts), summed over the releases
    assert f"\n**{_release_sum():,}** listens\n" in embed.description
    assert f"listens by **{USER}**" in embed.description
    top, who = embed.fields
    assert top.name == f"Top tracks for {USER}"
    assert top.value.split("\n")[0] == (f"1. [Radiohead]({links.lb_artist(RADIOHEAD)}) - "
                                        f"[Let Down]({links.lb_track(LET_DOWN)}) - *3,282 listens*")
    assert who.name == "Top listeners on ListenBrainz" and who.value.startswith("1. [")
    assert embed.footer.text.endswith("Album listeners need /login")
    # the release list is read once and only for the totals
    assert len(mocked.requests[("GET", f"{MB}/release")]) == 1


async def test_album_card_global_top_tracks_from_lb_tracklist(cards, mocked):
    _album_routes(mocked, user=False)
    card = await cards.album(OK_COMPUTER, username=None, token=None)
    embed = build_embed(card)
    assert card.top_tracks_global and card.track_count == 12
    counts = [t.listens for t in card.top_tracks]
    assert counts == sorted(counts, reverse=True) and len(counts) == search.TOP_N
    by_track = {x["recording_mbid"]: x["total_listen_count"] for x in fx("lb_popularity_ok_computer_tracks")}
    assert counts[0] == max(by_track.values())  # Karma Police, the album's most listened track
    assert card.top_tracks[0].title == "Karma Police"
    assert embed.fields[0].name == "Top tracks"
    assert embed.author.name is None and embed.footer.text == "Album listeners need /login"
    assert f"**{_release_sum():,}** listens" in embed.description and "listeners" not in embed.description


async def test_album_card_totals_with_a_token(cards, mocked):
    _album_routes(mocked, user=False, releases=False)
    mocked.get(f"{LB}/popularity/top-release-groups-for-artist/{RADIOHEAD}", payload=TOP_ALBUMS_FOR_ARTIST)
    card = await cards.album(OK_COMPUTER, username=None, token="invoker-token")
    embed = build_embed(card)
    assert "**24,384,321** listens · **357,020** listeners" in embed.description
    assert not card.needs_token and embed.footer.text is None
    assert ("GET", f"{MB}/release") not in mocked.requests  # no MB request with a token


async def test_album_card_without_totals_when_musicbrainz_fails(cards, mocked):
    _album_routes(mocked, user=False, releases=False)
    mocked.get(f"{MB}/release", status=503, payload={"error": "busy"})
    card = await cards.album(OK_COMPUTER, username=None, token=None)
    assert card.popularity is None  # no partial sum
    assert card.top_tracks and card.track_count == 12


def test_album_top_tracks_aggregate_versions_of_a_song():
    tracklist = lb_tracklist(fx("lb_metadata_release_group_tracks")[OK_COMPUTER]["recording"])
    assert len(tracklist) == 12 and tracklist[0].title == "Airbag"
    listens = pops("lb_popularity_ok_computer_tracks", "recording_mbid")
    top = album_global_tracks(tracklist, listens)
    assert [t.title for t in top[:2]] == ["Karma Police", "Paranoid Android"]
    lib = Library.build("recordings", USER, tuple(StatRecording.parse(x) for x in
                                                  fx("lb_stats_recordings_dilucas")["payload"]["recordings"]),
                        9674, None)
    mine = album_user_tracks(lib, tracklist, "OK Computer")
    assert mine[0].title == "Let Down" and mine[0].listens == 3282


async def test_album_card_tracklist_from_musicbrainz_when_lb_has_none(cards, mocked):
    mocked.get(f"{LB}/metadata/release_group/", payload=fx("lb_metadata_release_group"))  # no "recording"
    mocked.get(f"{LB}/stats/release-group/{OK_COMPUTER}/listeners", payload=fx("lb_release_group_listeners"))
    mocked.get(f"{MB}/release", payload=fx("mb_browse_releases_ok_computer"))
    mocked.get(f"{MB}/release/{OK_COMPUTER_RELEASE}", payload=fx("mb_release_ok_computer"))
    mocked.post(f"{LB}/popularity/release", payload=fx("lb_popularity_release_ok_computer"))
    mocked.post(f"{LB}/popularity/recording", payload=fx("lb_popularity_ok_computer"))
    card = await cards.album(OK_COMPUTER, username=None, token=None)
    assert card.track_count == 12 and card.top_tracks_global and card.top_tracks


# --- artist card -----------------------------------------------------------------------------------


def _artist_routes(mocked, *, user: bool) -> None:
    for _ in range(2):  # the card and the artist image read the same LB metadata (one request when cached)
        mocked.get(f"{LB}/metadata/artist/", payload=fx("lb_metadata_artist"))
    mocked.get(f"{LB}/stats/artist/{RADIOHEAD}/listeners", payload=fx("lb_artist_listeners"))
    mocked.post(f"{LB}/popularity/artist", payload=fx("lb_popularity_artist_radiohead"))
    if user:
        stats(mocked, "artists")
        stats(mocked, "recordings")
    mocked.get("https://www.wikidata.org/w/api.php", payload=fx("wikidata_p18"))
    mocked.get("https://commons.wikimedia.org/w/api.php", payload=fx("commons_imageinfo"))


TOP_FOR_ARTIST = [  # shape of /popularity/top-recordings-for-artist (token only)
    {"artist_mbids": [RADIOHEAD], "artist_name": "Radiohead",
     "artists": [{"artist_credit_name": "Radiohead", "artist_mbid": RADIOHEAD, "join_phrase": ""}],
     "recording_mbid": "9e2ad5bc-c6f9-40d2-a36f-3122ee2072a3", "recording_name": "Karma Police",
     "release_name": "OK Computer", "total_listen_count": 3890683, "total_user_count": 250000},
    {"artist_mbids": [RADIOHEAD], "artist_name": "Radiohead",
     "artists": [{"artist_credit_name": "Radiohead", "artist_mbid": RADIOHEAD, "join_phrase": ""}],
     "recording_mbid": LET_DOWN, "recording_name": "Let Down", "release_name": "OK Computer",
     "total_listen_count": 2049719, "total_user_count": 210514},
]


async def test_artist_card_for_a_user(cards, mocked):
    _artist_routes(mocked, user=True)
    card = await cards.artist(RADIOHEAD, username=USER, token=None)
    embed = build_embed(card)
    assert embed.title == "Radiohead" and embed.url == links.lb_artist(RADIOHEAD)
    assert description_lines(embed)[0] == "Group · United Kingdom · 1991–present"
    # all-time totals from LB popularity, like every card (not the LB-only listeners stat)
    assert "**134,659,628** listens · **461,120** listeners" in embed.description
    assert embed.fields[-1].name == "Top listeners on ListenBrainz"
    assert f"listens by **{USER}** · #1 of" in embed.description
    top = embed.fields[0]
    assert top.name == f"Top tracks for {USER}"
    assert top.value.split("\n")[0].startswith(f"1. [Radiohead]({links.lb_artist(RADIOHEAD)}) - [Let Down](")
    # 9 MB JPEG original: the full-size upload is the thumbnail (Discord scales it)
    assert embed.thumbnail.url == "https://upload.wikimedia.org/wikipedia/commons/a/a1/RadioheadO2211125_composite.jpg"


async def test_artist_card_popular_tracks_with_token(cards, mocked):
    _artist_routes(mocked, user=False)
    mocked.get(f"{LB}/popularity/top-recordings-for-artist/{RADIOHEAD}", payload=TOP_FOR_ARTIST)
    card = await cards.artist(RADIOHEAD, username=None, token="invoker-token")
    embed = build_embed(card)
    assert card.top_tracks_global and not card.needs_token
    top = embed.fields[0]
    assert top.name == "Top tracks"
    assert top.value.split("\n")[0] == (
        f"1. [Radiohead]({links.lb_artist(RADIOHEAD)}) - "
        f"[Karma Police]({links.lb_track('9e2ad5bc-c6f9-40d2-a36f-3122ee2072a3')}) - *3,890,683 listens*")
    (req,) = mocked.requests[("GET", f"{LB}/popularity/top-recordings-for-artist/{RADIOHEAD}")]
    assert req.kwargs["headers"]["Authorization"] == "Token invoker-token"


async def test_artist_card_without_token(cards, mocked):
    _artist_routes(mocked, user=False)
    mocked.get(f"{LB}/popularity/top-recordings-for-artist/{RADIOHEAD}", status=401, payload=UNAUTHORIZED)
    card = await cards.artist(RADIOHEAD, username=None, token=None)
    embed = build_embed(card)
    assert card.needs_token and not card.top_tracks
    assert [f.name for f in embed.fields] == ["Top listeners on ListenBrainz"]
    assert embed.footer.text == "Popular tracks need /login"
    assert "**461,120** listeners" in embed.description  # keyless global stats stay


# --- no results / not linked -----------------------------------------------------------------------


async def test_no_results(cards, mocked):
    mocked.get(f"{LB}/stats/sitewide/recordings", payload=fx("lb_sitewide_recordings"))
    mocked.get(f"{MB}/recording", payload={"count": 0, "recordings": []})
    mocked.get("https://labs.api.listenbrainz.org/acr-lookup/json", payload=[])
    mocked.get(f"{MB}/recording", payload={"count": 0, "recordings": []})
    with pytest.raises(UserError) as err:
        await render(cards, "track", "Nobody - Nothing At All Zzz", username=None, invoker_token=None)
    assert err.value.message == 'No track found for "Nobody - Nothing At All Zzz".'


async def test_no_results_artist(cards, mocked):
    mocked.get(f"{MB}/artist", payload={"count": 0, "artists": []})
    with pytest.raises(UserError) as err:
        await render(cards, "artist", "qqqzzzxxx", username=None, invoker_token=None)
    assert err.value.message == 'No artist found for "qqqzzzxxx".'


async def test_no_query_needs_a_user(cards):
    with pytest.raises(UserError):
        await render(cards, "track", None, username=None, invoker_token=None)


async def test_search_reply_has_menu_and_links(cards, mocked):
    mocked.get(f"{MB}/artist", payload=fx("mb_search_artist"))
    mocked.post(f"{LB}/popularity/artist", payload=fx("lb_popularity_artist_radiohead"))  # ranking
    _artist_routes(mocked, user=False)
    mocked.get(f"{LB}/popularity/top-recordings-for-artist/{RADIOHEAD}", status=401, payload=UNAUTHORIZED)
    reply = await render(cards, "artist", "radiohead", username=None, invoker_token=None, owner_id=1)
    select, *buttons = reply.view.children
    assert select.placeholder == "Other matches" and len(select.options) == search.MENU_SIZE
    assert select.options[0].default and select.options[0].label == "Radiohead"
    assert [(b.label, b.url) for b in buttons] == [("ListenBrainz", links.lb_artist(RADIOHEAD)),
                                                   ("MusicBrainz", links.mb_artist(RADIOHEAD))]
    reply.view.stop()


# --- artist images ---------------------------------------------------------------------------------


async def test_artist_image_hit_is_cached(services, mocked):
    mocked.get(f"{LB}/metadata/artist/", payload=fx("lb_metadata_artist"))
    mocked.get("https://www.wikidata.org/w/api.php", payload=fx("wikidata_p18"))
    mocked.get("https://commons.wikimedia.org/w/api.php", payload=fx("commons_imageinfo"))
    image = await art.artist_image(services.http, RADIOHEAD)
    assert image is not None
    assert image.thumb_url == ("https://thumb.wikimedia.org/wikipedia/commons/thumb/a/a1/"
                               "RadioheadO2211125_composite.jpg/250px-RadioheadO2211125_composite.jpg")
    assert image.large_url.endswith("/1280px-RadioheadO2211125_composite.jpg")
    calls = mocked.call_count
    assert await art.artist_image(services.http, RADIOHEAD) == image
    assert mocked.call_count == calls


async def test_artist_image_miss_is_cached(services, mocked):
    meta = fx("lb_metadata_artist")
    meta[0]["rels"].pop("wikidata")
    mocked.get(f"{LB}/metadata/artist/", payload=meta)
    assert await art.artist_image(services.http, RADIOHEAD) is None
    calls = mocked.call_count
    assert await art.artist_image(services.http, RADIOHEAD) is None
    assert mocked.call_count == calls


async def test_artist_image_from_musicbrainz_when_lb_has_no_metadata(services, mocked):
    services.http.limiter("musicbrainz.org").policy.min_interval = 0
    mocked.get(f"{LB}/metadata/artist/", payload=[])
    mocked.get(f"{MB}/artist/{RADIOHEAD}", payload={"id": RADIOHEAD, "relations": [
        {"type": "wikidata", "url": {"resource": "https://www.wikidata.org/wiki/Q44190"}}]})
    mocked.get("https://www.wikidata.org/w/api.php", payload=fx("wikidata_p18"))
    mocked.get("https://commons.wikimedia.org/w/api.php", payload=fx("commons_imageinfo"))
    image = await art.artist_image(services.http, RADIOHEAD)
    assert image is not None and image.full_url.startswith("https://upload.wikimedia.org/")


async def test_artist_image_failure_is_not_cached(services, mocked):
    mocked.get(f"{LB}/metadata/artist/", status=500, payload={"code": 500, "error": "oops"})
    services.http.limiter("musicbrainz.org").policy.min_interval = 0
    mocked.get(f"{MB}/artist/{RADIOHEAD}", status=503, payload={"error": "busy"})
    assert await art.artist_image(services.http, RADIOHEAD) is None
    _artist_routes_image_only(mocked)
    assert await art.artist_image(services.http, RADIOHEAD) is not None


def _artist_routes_image_only(mocked) -> None:
    mocked.get(f"{LB}/metadata/artist/", payload=fx("lb_metadata_artist"))
    mocked.get("https://www.wikidata.org/w/api.php", payload=fx("wikidata_p18"))
    mocked.get("https://commons.wikimedia.org/w/api.php", payload=fx("commons_imageinfo"))


def _info(**over: Any) -> dict[str, Any]:
    base = "https://upload.wikimedia.org/wikipedia/commons/a/ab/X.jpg"
    return {"url": base + "?utm_source=x", "width": 4000, "size": 3_000_000, "mime": "image/jpeg",
            "thumburl": "https://upload.wikimedia.org/wikipedia/commons/thumb/a/ab/X.jpg/250px-X.jpg?utm=1", **over}


def test_commons_image_sizes():
    img = art._commons_image(_info())
    assert img.full_url == "https://upload.wikimedia.org/wikipedia/commons/a/ab/X.jpg"
    assert img.large_url.endswith("/1280px-X.jpg") and img.thumb_url.endswith("/250px-X.jpg")
    big = art._commons_image(_info(size=30_000_000))
    assert big.full_url.endswith("/1920px-X.jpg")
    tiff = art._commons_image(_info(mime="image/tiff", url="https://upload.wikimedia.org/x/X.tif",
                                    thumburl="https://upload.wikimedia.org/thumb/x/X.tif/250px-X.tif.jpg"))
    assert tiff.full_url.endswith("/1920px-X.tif.jpg") and tiff.large_url.endswith("/1280px-X.tif.jpg")
    small = art._commons_image(_info(width=800))
    assert small.large_url == small.full_url == "https://upload.wikimedia.org/wikipedia/commons/a/ab/X.jpg"
    assert art._commons_image({"width": 10}) is None


def test_two_links_helpers_for_card_heading():
    """Multi-artist credits: one link per artist, join phrases kept."""
    from lbzbot.lb.models import ArtistCredit
    card = search.TrackCard(
        mbid=LET_DOWN, title="Get Lucky", artist="Daft Punk feat. Pharrell Williams",
        credits=(ArtistCredit("Daft Punk", "056e4f3e-d505-4dad-8ec1-d04f521cbb56", " feat. "),
                 ArtistCredit("Pharrell Williams", "149f91ef-1287-46da-9a8e-87fee02f1471")))
    assert search.track_heading(card) == (
        f"**[Daft Punk]({links.lb_artist('056e4f3e-d505-4dad-8ec1-d04f521cbb56')}) feat. "
        f"[Pharrell Williams]({links.lb_artist('149f91ef-1287-46da-9a8e-87fee02f1471')}) - "
        f"[Get Lucky]({links.lb_track(LET_DOWN)})**")


def test_top_tracks_field_never_empty_for_long_linked_lines():
    """Search links of a long Japanese title make one linked line longer than a field (1,024)."""
    import discord

    from lbzbot.cogs.search import TopTrack, top_tracks_field

    title = "猫" * 64
    tracks = [TopTrack((), "ずっと真夜中でいいのに。", title, None, 1000 - i) for i in range(5)]
    embed = discord.Embed()
    top_tracks_field(embed, tracks, True, None)
    (field,) = embed.fields
    assert field.value and len(field.value) <= 1024
    first = field.value.split("\n")[0]
    assert first.startswith("1. ") and title in first and "*1,000 listens*" in first
    embed = discord.Embed()
    top_tracks_field(embed, [], True, None)
    assert not embed.fields  # no empty field


async def test_card_menu_reads_the_invoker_token_at_pick_time(cards, mocked):
    mocked.get(f"{MB}/artist", payload=fx("mb_search_artist"))
    mocked.post(f"{LB}/popularity/artist", payload=fx("lb_popularity_artist_radiohead"))
    _artist_routes(mocked, user=False)
    mocked.get(f"{LB}/popularity/top-recordings-for-artist/{RADIOHEAD}", payload=TOP_FOR_ARTIST)
    current: list[str | None] = ["token-at-send"]

    async def source() -> str | None:
        return current[0]

    reply = await render(cards, "artist", "radiohead", username=None, invoker_token="token-at-send", owner_id=1,
                         token_source=source)
    seen: list[str | None] = []

    async def card(cand, *, username, token):
        seen.append(token)
        return reply.card

    cards.card = card  # type: ignore[method-assign]
    current[0] = None  # the invoker ran /logout
    await reply.view.select(1)
    assert seen == [None]
    reply.view.stop()
