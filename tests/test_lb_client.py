import pytest

from stylus.errors import TokenRequired
from stylus.http import NotFound
from stylus.lb.client import API_ROOT as LB
from stylus.lb.models import StatsRange
from tests.conftest import load, url

SOME_RESOLVE = "30d08f4c-d825-4ae1-b79c-44242cddd7c0"
PROFOUND_II = "1d98b0bc-5832-49d2-a93e-463032631a2f"
ROYKSOPP = "1c70a3fc-fa3c-4be1-8b55-c3192db8a884"


async def test_listens_parse_mapping(services, mocked):
    mocked.get(url(f"{LB}/user/rob/listens"), payload=load("lb_listens_rob"))
    page = await services.lb.listens("rob", count=3)
    first = page.listens[0]
    t = first.track
    assert (t.artist_name, t.title, t.release_name) == ("Röyksopp", "Some Resolve", "Profound Mysteries II")
    assert t.recording_mbid == SOME_RESOLVE and t.release_group_mbid == PROFOUND_II
    assert t.caa_id == 32916450708 and t.caa_release_mbid == "f1418001-7f1e-46af-bfdb-95faeded8841"
    assert t.release_mbid == "e96c2e7b-94fd-4fbe-9c44-1a27d8664825"  # mapping wins over additional_info
    assert t.mapped and t.artist_mbid == ROYKSOPP and t.recording_msid
    assert first.listened_at.timestamp() == 1771414109 and not first.playing_now


async def test_playing_now_shapes(services, mocked):
    mocked.get(url(f"{LB}/user/rob/playing-now"), payload=load("lb_playing_now_idle"))
    assert await services.lb.playing_now("rob") is None
    mocked.get(url(f"{LB}/user/maladju/playing-now"), payload=load("lb_playing_now_unmapped"))
    listen = await services.lb.playing_now("maladju")
    assert listen.playing_now and listen.listened_at is None
    assert listen.track.recording_mbid is None and listen.track.recording_msid == "072c1519-ce5b-4163-bd36-11044f613dc2"
    assert listen.track.duration_ms == 2700000 and not listen.track.mapped


async def test_playing_now_with_client_mbids(services, mocked):
    data = load("lb_playing_now_with_mbids")
    user = data["payload"]["user_id"]
    mocked.get(url(f"{LB}/user/{user}/playing-now"), payload=data)
    t = (await services.lb.playing_now(user)).track
    assert t.recording_mbid == "a3c5307c-7c34-4ab3-a945-02bbbdd19258"
    assert t.release_group_mbid == "90059646-f8d5-3f1a-8315-0e511cae7f7f" and t.caa_id is None


async def test_unknown_user(services, mocked):
    mocked.get(url(f"{LB}/user/nobody/playing-now"), status=404, payload=load("lb_user_not_found"))
    with pytest.raises(NotFound, match="Cannot find user"):
        await services.lb.playing_now("nobody")


async def test_listen_count_and_username_quoting(services, mocked):
    mocked.get(url(f"{LB}/user/a%2Fb/listen-count"), payload=load("lb_listen_count_rob"))
    assert await services.lb.listen_count("a/b") == 220287


async def test_validate_token(services, mocked):
    mocked.get(url(f"{LB}/validate-token"), payload=load("lb_validate_token_invalid"))
    assert await services.lb.validate_token("x") is None
    mocked.get(url(f"{LB}/validate-token"), payload={"code": 200, "valid": True, "user_name": "rob"})
    assert await services.lb.validate_token("x") == "rob"


async def test_stats(services, mocked):
    mocked.get(url(f"{LB}/stats/user/rob/artists"), payload=load("lb_stats_artists"))
    mocked.get(url(f"{LB}/stats/user/rob/release-groups"), payload=load("lb_stats_release_groups"))
    mocked.get(url(f"{LB}/stats/user/rob/recordings"), payload=load("lb_stats_recordings"))
    artists = await services.lb.user_artists("rob", StatsRange.ALL_TIME, count=5)
    assert len(artists.items) == 5 and artists.total_count > 5 and artists.range is StatsRange.ALL_TIME
    assert artists.items[0].name and artists.items[0].listen_count > 0
    rgs = await services.lb.user_release_groups("rob", "all_time", count=5)
    assert rgs.items[0].name == "Filling Up the City Skies" and rgs.items[0].caa_id
    recs = await services.lb.user_recordings("rob", "all_time", count=5)
    assert recs.items[0].title and recs.items[0].recording_mbid and recs.total_count >= 5


async def test_stats_not_calculated(services, mocked):
    mocked.get(url(f"{LB}/stats/user/rob/artists"), status=204)
    assert await services.lb.user_artists("rob", "week") is None
    with pytest.raises(ValueError):
        await services.lb.user_artists("rob", "fortnight")


async def test_metadata(services, mocked):
    mocked.get(url(f"{LB}/metadata/recording/"), payload=load("lb_metadata_recording"))
    mocked.get(url(f"{LB}/metadata/release_group/"), payload=load("lb_metadata_release_group"))
    mocked.get(url(f"{LB}/metadata/artist/"), payload=load("lb_metadata_artist"))
    rec = (await services.lb.recording_metadata([SOME_RESOLVE]))[SOME_RESOLVE]
    assert rec.name == "Some Resolve" and rec.release_group_mbid == PROFOUND_II and rec.caa_id
    assert rec.artist.name == "Röyksopp" and rec.artist.mbids == (ROYKSOPP,) and rec.length_ms
    rg = (await services.lb.release_group_metadata([PROFOUND_II]))[PROFOUND_II]
    assert rg.name == "Profound Mysteries II" and rg.type == "Album" and rg.caa_release_mbid
    artist = (await services.lb.artist_metadata([ROYKSOPP]))[ROYKSOPP]
    assert artist.name == "Röyksopp" and artist.area == "Norway" and artist.tags and "wikidata" in artist.rels
    assert await services.lb.recording_metadata([]) == {}


async def test_listeners_and_popularity(services, mocked):
    mocked.get(url(f"{LB}/stats/artist/{ROYKSOPP}/listeners"), payload=load("lb_artist_listeners"))
    mocked.get(url(f"{LB}/stats/release-group/{PROFOUND_II}/listeners"), payload=load("lb_release_group_listeners"))
    mocked.post(url(f"{LB}/popularity/recording"), payload=load("lb_popularity_recording"))
    mocked.get(url(f"{LB}/popularity/top-release-groups-for-artist/{ROYKSOPP}"),
               payload=load("lb_top_release_groups_for_artist"))
    a = await services.lb.artist_listeners(ROYKSOPP)
    assert a.name == "Röyksopp" and a.total_user_count > 0 and a.listeners[0].listen_count > 0
    rg = await services.lb.release_group_listeners(PROFOUND_II)
    assert rg.name == "Profound Mysteries II" and rg.caa_id and rg.artist_name == "Röyksopp"
    pop = await services.lb.recording_popularity([SOME_RESOLVE])
    assert pop[SOME_RESOLVE].total_listen_count > 0
    top = await services.lb.top_release_groups_for_artist(ROYKSOPP)
    assert len(top) == 3 and top[0].name and top[0].total_listen_count > 0


async def test_token_gated(services, mocked):
    with pytest.raises(TokenRequired):
        await services.lb.lookup_metadata("A", "B", token=None)
    mocked.get(url(f"{LB}/popularity/top-recordings-for-artist/{ROYKSOPP}"), status=401,
               payload={"code": 401, "error": "you need to provide an Auth token"})
    with pytest.raises(TokenRequired):
        await services.lb.top_recordings_for_artist(ROYKSOPP)
    mocked.get(url(f"{LB}/metadata/lookup/"), payload={
        "artist_credit_name": "Röyksopp", "artist_mbids": [ROYKSOPP], "recording_mbid": SOME_RESOLVE,
        "recording_name": "Some Resolve", "release_mbid": "r", "release_name": "Profound Mysteries II"})
    found = await services.lb.lookup_metadata("royksopp", "some resolve", token="t")
    assert found.recording_mbid == SOME_RESOLVE and found.artist_mbids == (ROYKSOPP,)


async def test_feedback(services, mocked):
    mocked.get(url(f"{LB}/feedback/user/rob/get-feedback-for-recordings"), payload=load("lb_feedback_for_recordings"))
    assert await services.lb.feedback_for_recordings("rob", mbids=[SOME_RESOLVE]) == {SOME_RESOLVE: 0}
    assert await services.lb.feedback_for_recordings("rob") == {}
    mocked.post(url(f"{LB}/feedback/recording-feedback"), payload={"status": "ok"})
    await services.lb.submit_feedback("tok", 1, recording_mbid=SOME_RESOLVE)
    (key, calls), = [(k, v) for k, v in mocked.requests.items() if k[0] == "POST"]
    assert calls[0].kwargs["json"] == {"score": 1, "recording_mbid": SOME_RESOLVE}
    assert calls[0].kwargs["headers"]["Authorization"] == "Token tok"
    with pytest.raises(ValueError):
        await services.lb.submit_feedback("tok", 2, recording_mbid="x")


async def test_mb_search(services, mocked):
    from stylus.mb.client import MB_ROOT
    mocked.get(url(f"{MB_ROOT}/artist"), payload=load("mb_search_artist"))
    mocked.get(url(f"{MB_ROOT}/release-group"), payload=load("mb_search_release_group"))
    mocked.get(url(f"{MB_ROOT}/recording"), payload=load("mb_search_recording"))
    services.http.limiter("musicbrainz.org").policy.min_interval = 0
    artists = await services.mb.search_artists("royksopp", limit=3)
    assert artists[0].name == "Röyksopp" and artists[0].mbid == ROYKSOPP
    rgs = await services.mb.search_release_groups("Profound Mysteries II", limit=3)
    assert rgs[0].title == "Profound Mysteries II" and rgs[0].artist_credit == "Röyksopp"
    recs = await services.mb.search_recordings("Some Resolve", artist="Röyksopp", limit=3)
    assert recs[0].title == "Some Resolve" and recs[0].artist_mbid == ROYKSOPP and recs[0].releases


async def test_artist_top_list_kept_parsed_and_cut(services, mocked):
    item = {"artist_mbids": [ROYKSOPP], "artist_name": "Röyksopp", "recording_mbid": SOME_RESOLVE,
            "recording_name": "Some Resolve", "total_listen_count": 10, "total_user_count": 2}
    mocked.get(url(f"{LB}/popularity/top-recordings-for-artist/{ROYKSOPP}"), payload=[item] * 100)
    top = await services.lb.top_recordings_for_artist(ROYKSOPP, token="t")
    assert len(top) == 25
    assert await services.lb.top_recordings_for_artist(ROYKSOPP, token="t") == top  # no second request
    assert len(services.http.cache) == 0  # the raw body is not in the HTTP cache
