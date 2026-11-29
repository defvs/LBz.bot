import copy
import time

import pytest

from stylus.cogs.nowplaying import FeedbackView, build_now_playing_embed, fetch_now_playing, render_lb
from stylus.errors import UserError
from stylus.lb.client import API_ROOT as LB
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


def mock_user(mocked, *, playing: dict | None = None, listens: dict | None = None, score: int = 0, user="rob"):
    mocked.get(f"{LB}/user/{user}/playing-now", payload=playing or load("lb_playing_now_idle"))
    mocked.get(f"{LB}/user/{user}/listens", payload=listens or load("lb_listens_rob"))
    mocked.get(f"{LB}/user/{user}/listen-count", payload=load("lb_listen_count_rob"))
    fb = copy.deepcopy(load("lb_feedback_for_recordings"))
    fb["feedback"][0]["score"] = score
    mocked.get(f"{LB}/feedback/user/{user}/get-feedback-for-recordings", payload=fb)


ROY = "[Röyksopp](https://listenbrainz.org/artist/1c70a3fc-fa3c-4be1-8b55-c3192db8a884/)"


async def test_last_listen_mapped(services, mocked):
    mock_user(mocked)
    data = await fetch_now_playing(services, "rob")
    e = build_now_playing_embed(data, avatar_url="https://cdn/a.png").to_dict()
    assert "title" not in e and "url" not in e
    lines = e["description"].split("\n")
    assert lines[0] == f"**{ROY} - [Some Resolve](https://listenbrainz.org/track/{SOME_RESOLVE}/)**"
    assert lines[1] == f"{ROY} - [Profound Mysteries II](https://listenbrainz.org/album/1d98b0bc-5832-49d2-a93e-463032631a2f/)"
    assert lines[2] == ""
    assert lines[3].startswith(f"Previous: {ROY} feat. [Susanne Sundfør](https://listenbrainz.org/artist/")
    assert lines[3].endswith(" - [Tell Him](https://listenbrainz.org/track/46f0b53f-6731-457c-93e7-57cff0e5b0c2/)")
    assert e["author"] == {"name": "rob", "url": "https://listenbrainz.org/user/rob/", "icon_url": "https://cdn/a.png"}
    assert e["footer"]["text"] == "Last listen · 220,287 listens"
    assert e["timestamp"].startswith("2026-02-18")
    assert e["thumbnail"]["url"] == "https://coverartarchive.org/release/f1418001-7f1e-46af-bfdb-95faeded8841/32916450708"
    assert not data.needs_token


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
        "**[Carbon Based Lifeforms](https://listenbrainz.org/search/?search_term=Carbon%20Based%20Lifeforms&search_type=artist)"
        " - [Vla](https://listenbrainz.org/search/?search_term=Carbon%20Based%20Lifeforms%20Vla&search_type=track)**\n"
        "[Carbon Based Lifeforms](")
    assert f"Previous: {ROY} - [Some Resolve]" in e.description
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
    # names stay as submitted; the credited artist is linked where it appears
    assert e.description.startswith(
        f"**[royksopp](https://listenbrainz.org/artist/1c70a3fc-fa3c-4be1-8b55-c3192db8a884/)"
        f" - [some resolve](https://listenbrainz.org/track/{SOME_RESOLVE}/)**\n")
    assert " - [Profound Mysteries II](https://listenbrainz.org/album/1d98b0bc" in e.description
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
    assert f"Previous: {ROY} feat. [Susanne Sundfør]" in e.description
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
    embed, view, _ = await render_lb(services, "rob", owner_id=42, owner_token="tok")
    assert isinstance(view, FeedbackView) and view.owner_id == 42
    assert [b.label for b in view.children] == ["Love", "Hate"]
    assert view.love.style.name == "success" and view.hate.style.name == "secondary"
