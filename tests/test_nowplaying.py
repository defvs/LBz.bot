import copy
import time

import pytest

from lbzbot.cogs.nowplaying import FeedbackView, build_now_playing_embed, fetch_now_playing, render_lb, track_genres
from lbzbot.errors import UserError
from lbzbot.lb.client import API_ROOT as LB
from lbzbot.lb.models import RecordingMetadata
from tests.conftest import load

SOME_RESOLVE = "30d08f4c-d825-4ae1-b79c-44242cddd7c0"
FEEDBACK = f"{LB}/feedback/user/rob/get-feedback-for-recordings"


def playing_now(artist: str, title: str, release: str | None, user: str = "rob") -> dict:
    data = copy.deepcopy(load("lb_playing_now_unmapped"))
    listen = data["payload"]["listens"][0]
    listen["user_name"] = user
    listen["track_metadata"].update(artist_name=artist, track_name=title, release_name=release)
    listen["track_metadata"]["additional_info"]["duration_ms"] = 402390
    return data


def mock_user(mocked, *, playing: dict | None = None, listens: dict | None = None, score: int = 0, user="rob",
              metadata_status: int = 200):
    mocked.get(f"{LB}/user/{user}/playing-now", payload=playing or load("lb_playing_now_idle"))
    mocked.get(f"{LB}/user/{user}/listens", payload=listens or load("lb_listens_rob"))
    mocked.get(f"{LB}/user/{user}/listen-count", payload=load("lb_listen_count_rob"))
    fb = copy.deepcopy(load("lb_feedback_for_recordings"))
    fb["feedback"][0]["score"] = score
    mocked.get(f"{LB}/feedback/user/{user}/get-feedback-for-recordings", payload=fb)
    mocked.get(f"{LB}/metadata/recording/", status=metadata_status, payload=load("lb_metadata_recording"))


ROY = "[Röyksopp](https://listenbrainz.org/artist/1c70a3fc-fa3c-4be1-8b55-c3192db8a884/)"


async def test_last_listen_mapped(services, mocked):
    mock_user(mocked)
    data = await fetch_now_playing(services, "rob")
    e = build_now_playing_embed(data, avatar_url="https://cdn/a.png").to_dict()
    assert "title" not in e and "url" not in e
    lines = e["description"].split("\n")
    assert lines[0] == f"### [Some Resolve](https://listenbrainz.org/track/{SOME_RESOLVE}/)"
    assert lines[1] == f"**{ROY}** · *[Profound Mysteries II](https://listenbrainz.org/album/1d98b0bc-5832-49d2-a93e-463032631a2f/)*"
    assert lines[2] == "trip hop · electronic · downtempo"
    assert lines[3] == ""
    assert lines[4].startswith(f"-# Previous: {ROY} feat. [Susanne Sundfør](https://listenbrainz.org/artist/")
    assert lines[4].endswith(" - [Tell Him](https://listenbrainz.org/track/46f0b53f-6731-457c-93e7-57cff0e5b0c2/)")
    assert e["author"] == {"name": "rob", "url": "https://listenbrainz.org/user/rob/", "icon_url": "https://cdn/a.png"}
    assert e["footer"]["text"] == "Last listen · 220,287 listens"
    assert e["timestamp"].startswith("2026-02-18")
    assert e["thumbnail"]["url"] == "https://coverartarchive.org/release/f1418001-7f1e-46af-bfdb-95faeded8841/32916450708"
    assert not data.needs_token


async def test_no_genre_line_without_metadata(services, mocked):
    mock_user(mocked, metadata_status=500)  # the metadata request fails: only the genres are dropped
    lines = build_now_playing_embed(await fetch_now_playing(services, "rob")).description.split("\n")
    assert lines[1] == f"**{ROY}** · *[Profound Mysteries II](https://listenbrainz.org/album/1d98b0bc-5832-49d2-a93e-463032631a2f/)*" and lines[2] == ""


def _meta(**tags) -> RecordingMetadata:
    return RecordingMetadata.parse("x", {"tag": {k: [{"tag": n, "count": c, **({"genre_mbid": "g"} if g else {})}
                                                      for n, c, g in v] for k, v in tags.items()}})


def test_track_genres():
    assert track_genres(None) == ()
    meta = _meta(recording=[("trip hop", 1, True), ("seen live", 9, False)],
                 release_group=[("electronic", 4, True), ("trip hop", 2, True), ("ph_2_stars", 5, False),
                                ("downtempo", 1, True), ("ambient", 1, True)],
                 artist=[("pop", 9, True)])
    assert track_genres(meta) == ("trip hop", "electronic", "downtempo")
    assert track_genres(_meta(recording=[("english", 3, False)], artist=[("house", 1, True), ("edm", 2, True)])) \
        == ("edm", "house")


async def test_loved_in_footer(services, mocked):
    mock_user(mocked, score=1)
    e = build_now_playing_embed(await fetch_now_playing(services, "rob"))
    assert e.footer.text == "Last listen · 220,287 listens · Loved"


async def test_playing_unmapped_without_token(services, mocked):
    mock_user(mocked, playing=playing_now("Carbon Based Lifeforms", "Vla", "Vla"))
    data = await fetch_now_playing(services, "rob")
    e = build_now_playing_embed(data)
    assert data.playing and data.needs_token
    assert e.title is None
    assert e.description.startswith(
        "### [Vla](https://listenbrainz.org/search/?search_term=Carbon%20Based%20Lifeforms%20Vla&search_type=track)\n"
        "**[Carbon Based Lifeforms](https://listenbrainz.org/search/?search_term=Carbon%20Based%20Lifeforms&search_type=artist)**"
        " · *[Vla](https://listenbrainz.org/search/?")
    assert f"-# Previous: {ROY} - [Some Resolve]" in e.description
    assert e.footer.text == "Now playing · 220,287 listens" and e.timestamp is None
    assert e.thumbnail.url is None


async def test_playing_unmapped_with_invoker_token(services, mocked):
    mock_user(mocked, playing=playing_now("royksopp", "some resolve", None))
    mocked.get(f"{LB}/metadata/lookup/", payload={
        "artist_credit_name": "Röyksopp", "artist_mbids": ["1c70a3fc-fa3c-4be1-8b55-c3192db8a884"],
        "recording_mbid": SOME_RESOLVE, "recording_name": "Some Resolve",
        "release_mbid": "e96c2e7b-94fd-4fbe-9c44-1a27d8664825", "release_name": "Profound Mysteries II"})
    mocked.get(f"{LB}/metadata/recording/", payload=load("lb_metadata_recording"))
    data = await fetch_now_playing(services, "rob", token="invoker-token")
    e = build_now_playing_embed(data)
    assert not data.needs_token
    # names stay as submitted
    assert e.description.startswith(
        f"### [some resolve](https://listenbrainz.org/track/{SOME_RESOLVE}/)\n"
        f"**[royksopp](https://listenbrainz.org/artist/1c70a3fc-fa3c-4be1-8b55-c3192db8a884/)** · *[Profound Mysteries II](https://listenbrainz.org/album/1d98b0bc-5832-49d2-a93e-463032631a2f/)*\n")
    assert e.thumbnail.url.endswith("/32916450708")
    lookup = mocked.requests[("GET", f"{LB}/metadata/lookup/")][0]
    assert lookup.kwargs["headers"]["Authorization"] == "Token invoker-token"


async def test_playing_uses_submitted_listen_as_mapping_and_skips_it(services, mocked):
    listens = copy.deepcopy(load("lb_listens_rob"))
    listens["payload"]["listens"][0]["listened_at"] = int(time.time()) - 120  # same play, already submitted
    mock_user(mocked, playing=playing_now("Röyksopp", "Some Resolve", "Profound Mysteries II"), listens=listens)
    data = await fetch_now_playing(services, "rob")
    e = build_now_playing_embed(data)
    assert not data.needs_token and f"[Some Resolve](https://listenbrainz.org/track/{SOME_RESOLVE}/)" in e.description
    assert f"-# Previous: {ROY} feat. [Susanne Sundfør]" in e.description
    assert e.thumbnail.url.endswith("/32916450708")


async def test_unknown_user(services, mocked):
    mocked.get(f"{LB}/user/ghost/playing-now", status=404, payload=load("lb_user_not_found"))
    mocked.get(f"{LB}/user/ghost/listens", status=404, payload=load("lb_user_not_found"))
    mocked.get(f"{LB}/user/ghost/listen-count", status=404, payload=load("lb_user_not_found"))
    with pytest.raises(UserError, match="ListenBrainz user ghost was not found."):
        await fetch_now_playing(services, "ghost")


async def test_no_listens(services, mocked):
    mocked.get(f"{LB}/user/new/playing-now", payload={"payload": {"count": 0, "listens": [], "playing_now": True}})
    mocked.get(f"{LB}/user/new/listens", payload={"payload": {"count": 0, "listens": []}})
    mocked.get(f"{LB}/user/new/listen-count", payload={"payload": {"count": 0}})
    with pytest.raises(UserError, match="new has no listens yet."):
        await fetch_now_playing(services, "new")


async def test_buttons_only_with_owner_token(services, mocked):
    mock_user(mocked, score=1)
    embed, view, _ = await render_lb(services, "rob")
    assert view is None
    mock_user(mocked, score=1)
    services.http.cache.clear()
    embed, view, _ = await render_lb(services, "rob", owner_id=42, owner_token=_token("tok"))
    assert isinstance(view, FeedbackView) and view.owner_id == 42
    assert [b.label for b in view.children] == ["Love", "Hate"]
    assert view.love.style.name == "success" and view.hate.style.name == "secondary"


def _token(value: str | None):
    async def source() -> str | None:
        return value
    return source


async def test_feedback_reads_the_token_at_click_time(db):
    """A /lb message sent before /logout or a re-link must not keep using the old token."""
    from lbzbot import accounts

    await db.set_user(42, "rob", "old-token")
    source = accounts.token_source(db, await db.get_user(42))
    assert await source() == "old-token"
    await db.set_user(42, "rob", "new-token")  # /login again: the new token
    assert await source() == "new-token"
    await db.set_user(42, "someone_else", "other-token")  # re-linked to another account
    assert await source() is None
    await db.delete_user(42)  # /logout
    assert await source() is None


async def test_feedback_after_logout_disables_the_buttons(services, mocked):
    from types import SimpleNamespace

    from lbzbot.cogs.nowplaying import RELINK

    mock_user(mocked, score=1)
    _, view, _ = await render_lb(services, "rob", owner_id=42, owner_token=_token(None))
    sent: list[dict] = []

    async def record(**kw):
        sent.append(kw)

    async def defer(**kw):
        return None

    interaction = SimpleNamespace(response=SimpleNamespace(defer=defer), edit_original_response=record,
                                  followup=SimpleNamespace(send=record))
    await view._set(interaction, 1)  # no feedback request: none is mocked
    assert all(b.disabled for b in view.children) and view.is_finished()
    assert sent[-1]["ephemeral"] and sent[-1]["embed"].description == RELINK
