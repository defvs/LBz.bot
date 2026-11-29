"""/track /album /artist: query parsing, ranking, cards built from recorded responses, artist images,
the no-results and no-token cases.

Fixtures in tests/fixtures/search/ are trimmed live responses (see record.py there): Radiohead,
OK Computer and Let Down, for the user Dilucas. The token-only `top-recordings-for-artist` payload is
written inline in the same shape (the recorder has no token).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from stylus import art, links
from stylus.cogs import search
from stylus.cogs.search import (
    Cards,
    build_embed,
    cross_field_query,
    group_recordings,
    match_rank,
    parse_ref,
    rank_artists,
    rank_release_groups,
    render,
    split_query,
    suggestions,
)
from stylus.errors import UserError
from stylus.http import TTLCache
from stylus.lb.models import StatRecording
from stylus.library import Library
from stylus.mb.client import MBArtist, MBRecording, MBReleaseGroup

FIXTURES = Path(__file__).parent / "fixtures" / "search"
LB = "https://api.listenbrainz.org/1"
MB = "https://musicbrainz.org/ws/2"
RADIOHEAD = "a74b1b7f-71a5-4011-9441-d0b5e4122711"
OK_COMPUTER = "b1392450-e666-3926-a536-22c65f834433"
OK_COMPUTER_RELEASE = "30702389-5c67-4438-9ea0-2351c8de0f1d"
LET_DOWN = "47b02a82-c3bf-4647-b894-dd1c8f608e7f"
USER = "Dilucas"
UNAUTHORIZED = {"code": 401, "error": "You need to provide an Authorization header."}


def fx(name: str) -> Any:
    return json.loads((FIXTURES / f"{name}.json").read_text())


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
    (f"mbid:{LET_DOWN}", LET_DOWN),
    (LET_DOWN.upper(), LET_DOWN),
    (f"https://musicbrainz.org/recording/{LET_DOWN}", LET_DOWN),
    (f"https://listenbrainz.org/album/{OK_COMPUTER}/", OK_COMPUTER),
    ("let down", None),
    ("mbid:not-a-uuid", None),
])
def test_parse_ref(query, expected):
    assert parse_ref(query) == expected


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
    assert lines[1] == f"{artist_link} - [OK Computer]({links.lb_album(OK_COMPUTER)})"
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


def _album_routes(mocked, *, user: bool) -> None:
    mocked.get(f"{LB}/metadata/release_group/", payload=fx("lb_metadata_release_group"))
    mocked.get(f"{LB}/stats/release-group/{OK_COMPUTER}/listeners", payload=fx("lb_release_group_listeners"))
    if user:
        stats(mocked, "release-groups")
        stats(mocked, "recordings")
    mocked.get(f"{MB}/release/{OK_COMPUTER_RELEASE}", payload=fx("mb_release_ok_computer"))


async def test_album_card_for_a_user(cards, mocked):
    _album_routes(mocked, user=True)
    card = await cards.album(OK_COMPUTER, username=USER, token=None)
    embed = build_embed(card)
    lines = description_lines(embed)
    assert lines[0] == f"**[Radiohead]({links.lb_artist(RADIOHEAD)}) - [OK Computer]({links.lb_album(OK_COMPUTER)})**"
    assert lines[1] == "Album · Released 1997-05-21 · 12 tracks · 53:36"
    listeners = fx("lb_release_group_listeners")["payload"]
    assert f"**{listeners['total_listen_count']:,}** listens" in embed.description
    assert f"listens by **{USER}**" in embed.description
    top, who = embed.fields
    assert top.name == f"Top tracks for {USER}"
    assert top.value.split("\n")[0] == (f"1. [Radiohead]({links.lb_artist(RADIOHEAD)}) - "
                                        f"[Let Down]({links.lb_track(LET_DOWN)}) - *3,282 listens*")
    assert who.name == "Top listeners" and who.value.startswith("1. [")
    assert "/login" not in (embed.footer.text or "")


async def test_album_card_popular_tracks_without_a_user(cards, mocked):
    _album_routes(mocked, user=False)
    mocked.post(f"{LB}/popularity/recording", payload=fx("lb_popularity_ok_computer"))
    card = await cards.album(OK_COMPUTER, username=None, token=None)
    embed = build_embed(card)
    assert card.top_tracks_global and not card.needs_token
    counts = [t.listens for t in card.top_tracks]
    assert counts == sorted(counts, reverse=True) and len(counts) == search.TOP_N
    assert embed.fields[0].name == "Top tracks"
    assert embed.author.name is None and embed.footer.text is None


async def test_album_card_popular_tracks_refused(cards, mocked):
    _album_routes(mocked, user=False)
    mocked.post(f"{LB}/popularity/recording", status=401, payload=UNAUTHORIZED)
    card = await cards.album(OK_COMPUTER, username=None, token=None)
    embed = build_embed(card)
    assert card.needs_token and not card.top_tracks
    assert [f.name for f in embed.fields] == ["Top listeners"]
    assert embed.footer.text == "Popular tracks need /login"
    assert "12 tracks" in embed.description


# --- artist card -----------------------------------------------------------------------------------


def _artist_routes(mocked, *, user: bool) -> None:
    for _ in range(2):  # the card and the artist image read the same LB metadata (one request when cached)
        mocked.get(f"{LB}/metadata/artist/", payload=fx("lb_metadata_artist"))
    mocked.get(f"{LB}/stats/artist/{RADIOHEAD}/listeners", payload=fx("lb_artist_listeners"))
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
    assert [f.name for f in embed.fields] == ["Top listeners"]
    assert embed.footer.text == "Popular tracks need /login"
    assert "listeners" in embed.description  # keyless global stats stay


# --- no results / not linked -----------------------------------------------------------------------


async def test_no_results(cards, mocked):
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
    from stylus.lb.models import ArtistCredit
    card = search.TrackCard(
        mbid=LET_DOWN, title="Get Lucky", artist="Daft Punk feat. Pharrell Williams",
        credits=(ArtistCredit("Daft Punk", "056e4f3e-d505-4dad-8ec1-d04f521cbb56", " feat. "),
                 ArtistCredit("Pharrell Williams", "149f91ef-1287-46da-9a8e-87fee02f1471")))
    assert search.track_heading(card) == (
        f"**[Daft Punk]({links.lb_artist('056e4f3e-d505-4dad-8ec1-d04f521cbb56')}) feat. "
        f"[Pharrell Williams]({links.lb_artist('149f91ef-1287-46da-9a8e-87fee02f1471')}) - "
        f"[Get Lucky]({links.lb_track(LET_DOWN)})**")
