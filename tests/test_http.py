import asyncio
import time

import pytest

from stylus.http import HostPolicy, HttpClient, NotFound, RateLimited, ServiceUnavailable
from tests.conftest import url

U = "https://api.listenbrainz.org/1/x"


@pytest.fixture
async def http():
    h = HttpClient(contact="test@example.org")
    yield h
    await h.close()


def test_user_agent():
    assert HttpClient(contact="me@x").user_agent.startswith("Stylus/") and "me@x" in HttpClient(contact="me@x").user_agent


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
