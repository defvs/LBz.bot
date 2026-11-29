from lbzbot import art
from lbzbot.lb.models import Track
from tests.conftest import url


def test_caa_id_builds_direct_urls():
    c = art.cover_for(caa_id=123, caa_release_mbid="rel", release_group_mbid="rg")
    assert c == art.CoverArt(
        thumb_url="https://coverartarchive.org/release/rel/123-250.jpg",
        large_url="https://coverartarchive.org/release/rel/123-1200.jpg",
        full_url="https://coverartarchive.org/release/rel/123",
    )


def test_priority_release_then_release_group():
    assert art.cover_for(release_mbid="rel", release_group_mbid="rg").full_url == (
        "https://coverartarchive.org/release/rel/front")
    assert art.cover_for(release_group_mbid="rg").thumb_url == "https://coverartarchive.org/release-group/rg/front-250"
    assert art.cover_for() is None


def test_cover_of_reads_attributes():
    t = Track("A", "B", caa_id=5, caa_release_mbid="r")
    assert art.cover_of(t).full_url == "https://coverartarchive.org/release/r/5"


async def test_resolve_falls_back_to_release_group(services, mocked):
    mocked.head(url("https://coverartarchive.org/release/rel/front"), status=404)
    mocked.head(url("https://coverartarchive.org/release-group/rg/front"), status=307)
    c = await art.resolve_cover(services.http, release_mbid="rel", release_group_mbid="rg")
    assert c.full_url == "https://coverartarchive.org/release-group/rg/front"


async def test_resolve_none_when_no_art(services, mocked):
    mocked.head(url("https://coverartarchive.org/release-group/rg/front"), status=404)
    assert await art.resolve_cover(services.http, release_group_mbid="rg") is None


async def test_resolve_trusts_caa_id_without_request(services, mocked):
    c = await art.resolve_cover(services.http, caa_id=1, caa_release_mbid="r")
    assert c.full_url.endswith("/release/r/1")
