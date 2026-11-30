import asyncio
import time

import pytest

from lbzbot.http import HostPolicy, HttpClient, NotFound, RateLimited, ServiceUnavailable
from tests.conftest import url

U = "https://api.listenbrainz.org/1/x"


@pytest.fixture
async def http():
    h = HttpClient(contact="test@example.org")
    yield h
    await h.close()


def test_user_agent():
    assert HttpClient(contact="me@x").user_agent.startswith("LBz.bot/") and "me@x" in HttpClient(contact="me@x").user_agent


async def test_retry_on_429_with_retry_after(http, mocked):
    mocked.get(url(U), status=429, headers={"Retry-After": "0"}, payload={"code": 429, "error": "slow down"})
    mocked.get(url(U), payload={"ok": 1})
    assert await http.get_json(U) == {"ok": 1}


async def test_gives_up_after_retries(http, mocked):
    http.max_retries = 1
    for _ in range(2):
        mocked.get(url(U), status=503, headers={"Retry-After": "0"})
    with pytest.raises(ServiceUnavailable):
        await http.get_json(U)
    mocked.get(url(U), status=429, headers={"Retry-After": "60"})
    with pytest.raises(RateLimited):  # too long to wait inside a command
        await http.get_json(U)


async def test_errors_and_204(http, mocked):
    mocked.get(url(U), status=404, payload={"code": 404, "error": "Cannot find user: x"})
    with pytest.raises(NotFound) as info:
        await http.get_json(U)
    assert info.value.message == "Cannot find user: x"
    mocked.get(url(U), status=204)
    assert await http.get_json(U) is None


async def test_cache_and_inflight_dedupe(http, mocked):
    mocked.get(url(U), payload={"n": 1})
    a, b = await asyncio.gather(http.get_json(U, cache_ttl=60), http.get_json(U, cache_ttl=60))
    assert a == b == {"n": 1}
    assert await http.get_json(U, cache_ttl=60) == {"n": 1}  # served from cache: only one mocked response
    assert mocked.call_count == 1


async def test_token_not_shared_in_cache(http, mocked):
    mocked.get(url(U), payload={"who": "a"})
    mocked.get(url(U), payload={"who": "b"})
    assert (await http.get_json(U, token="a", cache_ttl=60))["who"] == "a"
    assert (await http.get_json(U, token="b", cache_ttl=60))["who"] == "b"


async def test_window_limit():
    http = HttpClient(host_policies={"example.org": HostPolicy(window_max=2, window_secs=0.3)})
    lim = http.limiter("api.example.org")
    start = time.monotonic()
    for _ in range(3):
        await lim.acquire()
    assert time.monotonic() - start >= 0.28
    await http.close()


async def test_rate_limit_headers_block_host():
    http = HttpClient()
    lim = http.limiter("api.listenbrainz.org")
    lim.update({"X-RateLimit-Remaining": "0", "X-RateLimit-Reset-In": "0.2"})
    start = time.monotonic()
    await lim.acquire()
    assert time.monotonic() - start >= 0.25
    await http.close()


async def test_read_timeout_retried_once_without_blocking_the_host(http, mocked):
    http.max_retries = 3
    mocked.get(url(U), raises=asyncio.TimeoutError())
    mocked.get(url(U), payload={"ok": 1})
    assert await http.get_json(U) == {"ok": 1}
    assert http.limiter("api.listenbrainz.org").blocked_until < time.monotonic()  # not paused like a reset
    for _ in range(2):
        mocked.get(url(U), raises=asyncio.TimeoutError())
    with pytest.raises(ServiceUnavailable):  # one retry only, not max_retries
        await http.get_json(U)
    assert mocked.call_count == 4
    assert http.limiter("api.listenbrainz.org").blocked_until < time.monotonic()


async def test_connection_reset_pauses_the_host(http, mocked):
    import aiohttp

    http.max_retries = 0
    mocked.get(url(U), raises=aiohttp.ClientConnectionError("reset"))
    with pytest.raises(ServiceUnavailable):
        await http.get_json(U)
    assert http.limiter("api.listenbrainz.org").blocked_until > time.monotonic()


async def test_host_retries_for_busy_503_honour_retry_after(mocked):
    mb = "https://musicbrainz.org/ws/2/artist"
    http = HttpClient(host_policies={"musicbrainz.org": HostPolicy(min_interval=0.05, retries=3)})
    for _ in range(3):
        mocked.get(url(mb), status=503, headers={"Retry-After": "0.1"}, payload={"error": "busy"})
    mocked.get(url(mb), payload={"ok": 1})
    start = time.monotonic()
    assert await http.get_json(mb) == {"ok": 1}  # 3 retries for this host although the client default is 2
    assert time.monotonic() - start >= 0.3  # each Retry-After held the host
    await http.close()


async def test_client_without_retries_ignores_host_retries(mocked):
    mb = "https://musicbrainz.org/ws/2/artist"
    http = HttpClient(max_retries=0, host_policies={"musicbrainz.org": HostPolicy(retries=5)})
    mocked.get(url(mb), status=503, headers={"Retry-After": "0"})
    with pytest.raises(ServiceUnavailable):
        await http.get_json(mb)
    await http.close()


def test_ttl_cache_purges_expired_entries_on_set():
    from lbzbot.http import TTLCache

    c = TTLCache(max_size=100)
    for i in range(10):
        c.set(f"old{i}", "x" * 1000, -1)  # already expired
    c.set("new", 1, 60)
    assert len(c) == 1 and c.get("new") == 1


def test_ttl_cache_bounded_by_size():
    from lbzbot.http import TTLCache

    c = TTLCache(max_size=100, max_bytes=1000)
    for i in range(5):
        c.set(f"k{i}", i, 60, size=300)
    assert len(c) == 3 and c.bytes == 900 and c.get("k0") is not c.get("k4")
    assert [k for k in ("k0", "k1", "k2", "k3", "k4") if c.get(k) == int(k[1])] == ["k2", "k3", "k4"]
    c.set("huge", 0, 60, size=5000)  # larger than the whole budget: not kept
    assert len(c) == 3 and c.bytes == 900
    c.set("k4", 4, 60, size=100)  # replacing an entry frees its old size
    assert c.bytes == 700


async def test_musicbrainz_search_fails_fast_with_one_retry(http, mocked):
    from lbzbot.embeds import error_for
    from lbzbot.http import SearchUnavailable
    from lbzbot.mb.client import SEARCH_TIMEOUT, MusicBrainzClient

    http.max_retries = 3
    mb = MusicBrainzClient(http)
    search = "https://musicbrainz.org/ws/2/artist"
    mocked.get(url(search), raises=asyncio.TimeoutError())
    mocked.get(url(search), raises=asyncio.TimeoutError())
    with pytest.raises(SearchUnavailable) as err:
        await mb.search_artists("aran")
    calls = mocked.requests[("GET", search)]
    assert len(calls) == 2 and all(c.kwargs["timeout"].total == SEARCH_TIMEOUT for c in calls)
    assert error_for(err.value).description.startswith("MusicBrainz search is not responding.")
    for _ in range(2):
        mocked.get(url(search), status=503, headers={"Retry-After": "0"}, payload={"error": "busy"})
    with pytest.raises(SearchUnavailable):  # one retry, not the host's five for lookups
        await mb.search_artists("aran ")
    assert len(mocked.requests[("GET", search)]) == 4
