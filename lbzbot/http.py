"""Shared HTTP layer: one aiohttp session, User-Agent, per-host rate limiting, retries, small TTL cache."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import socket
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode, urlsplit

import aiohttp

from lbzbot import __version__

log = logging.getLogger(__name__)

RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_RETRY_WAIT = 10.0  # seconds; longer waits fail fast instead of stalling a command


class HttpError(Exception):
    """A request failed. `status` is the HTTP status, or 0 for connection errors / timeouts."""

    def __init__(self, status: int, message: str, url: str = "") -> None:
        super().__init__(f"{status} {message}" if status else message)
        self.status = status
        self.message = message
        self.url = url


class NotFound(HttpError):
    """404."""


class Unauthorized(HttpError):
    """401 / 403 (missing or invalid token)."""


class RateLimited(HttpError):
    """429 after all retries."""


class ServiceUnavailable(HttpError):
    """5xx after all retries, connection error or timeout."""


class SearchUnavailable(ServiceUnavailable):
    """A search service (MusicBrainz search) failed or timed out after its one retry."""


def user_agent(contact: str | None = None) -> str:
    base = f"LBz.bot/{__version__}"
    return f"{base} ( {contact} )" if contact else base


@dataclass(slots=True)
class HostPolicy:
    """Client-side limits for one host: minimum spacing, a sliding window, and max parallel requests."""

    min_interval: float = 0.0
    window_max: int = 0  # 0 = no window limit
    window_secs: float = 10.0
    concurrency: int = 8
    retries: int | None = None  # retries after a 429 / 5xx (None: the client's default; a client with 0 never retries)


@dataclass(slots=True)
class _HostLimiter:
    policy: HostPolicy = field(default_factory=HostPolicy)
    next_at: float = 0.0
    blocked_until: float = 0.0
    remaining: float | None = None  # X-RateLimit-Remaining of the last response
    reset_at: float = 0.0  # monotonic time that window resets (X-RateLimit-Reset-In)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _sent: deque[float] = field(default_factory=deque)
    _sem: asyncio.Semaphore | None = None

    @property
    def semaphore(self) -> asyncio.Semaphore:
        if self._sem is None:
            self._sem = asyncio.Semaphore(self.policy.concurrency)
        return self._sem

    async def acquire(self) -> None:
        async with self._lock:
            while True:
                now = time.monotonic()
                wait = max(self.next_at, self.blocked_until) - now
                p = self.policy
                if p.window_max:
                    while self._sent and self._sent[0] <= now - p.window_secs:
                        self._sent.popleft()
                    if len(self._sent) >= p.window_max:
                        wait = max(wait, self._sent[0] + p.window_secs - now)
                if wait <= 0:
                    break
                await asyncio.sleep(wait)
            self.next_at = now + self.policy.min_interval
            if self.policy.window_max:
                self._sent.append(now)

    def block_for(self, seconds: float) -> None:
        self.blocked_until = max(self.blocked_until, time.monotonic() + seconds)

    def update(self, headers: Any) -> None:
        """Honour ListenBrainz-style X-RateLimit-Remaining / X-RateLimit-Reset-In headers."""
        remaining = _float(headers.get("X-RateLimit-Remaining"))
        reset_in = _float(headers.get("X-RateLimit-Reset-In"))
        if remaining is not None and reset_in is not None:
            self.remaining, self.reset_at = remaining, time.monotonic() + reset_in
            if remaining <= 1:
                self.block_for(reset_in + 0.1)

    def free_slots(self) -> int | None:
        """Requests left in our own sliding window (`HostPolicy.window_max`); None without a window."""
        p = self.policy
        if not p.window_max:
            return None
        cutoff = time.monotonic() - p.window_secs
        return p.window_max - sum(1 for t in self._sent if t > cutoff)

    def window_left(self) -> tuple[float | None, float]:
        """(requests left in the server's current window, seconds until it resets), from the last response;
        (None, 0) when unknown or the window has passed."""
        wait = self.reset_at - time.monotonic()
        return (self.remaining, wait) if self.remaining is not None and wait > 0 else (None, 0.0)


def _float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class TTLCache:
    """Small LRU cache with per-entry expiry, bounded by entry count and (optionally) by total size."""

    def __init__(self, max_size: int = 1024, *, max_bytes: int | None = None) -> None:
        self.max_size = max_size
        self.max_bytes = max_bytes
        self.bytes = 0
        self._data: OrderedDict[str, tuple[float, Any, int]] = OrderedDict()

    def get(self, key: str) -> Any:
        item = self._data.get(key)
        if item is None:
            return _MISS
        expires, value, _size = item
        if expires < time.monotonic():
            self._drop(key)
            return _MISS
        self._data.move_to_end(key)
        return value

    def set(self, key: str, value: Any, ttl: float, *, size: int = 0) -> None:
        """`size`: the entry's weight against `max_bytes` (e.g. the response body length)."""
        if self.max_bytes is not None and size > self.max_bytes:
            self._drop(key)
            return
        now = time.monotonic()
        self._drop(key)
        self._data[key] = (now + ttl, value, size)
        self.bytes += size
        self.purge(now)
        while len(self._data) > self.max_size or (self.max_bytes is not None and self.bytes > self.max_bytes):
            self._drop(next(iter(self._data)))

    def purge(self, now: float | None = None) -> None:
        """Drop expired entries (on every set, so stale bodies don't sit in memory until evicted)."""
        now = time.monotonic() if now is None else now
        for key in [k for k, (expires, _, _) in self._data.items() if expires < now]:
            self._drop(key)

    def _drop(self, key: str) -> None:
        item = self._data.pop(key, None)
        if item is not None:
            self.bytes -= item[2]

    def clear(self) -> None:
        self._data.clear()
        self.bytes = 0

    def __len__(self) -> int:
        return len(self._data)


_MISS = object()

# Per-host limits (matched on the host or any subdomain). MusicBrainz asks for 1 req/s per IP. ListenBrainz's
# docs ask each app for at most one call per second; its server enforces 30 req/10 s per IP (X-RateLimit-*
# headers, honoured in `_HostLimiter.update`) and the MetaBrainz edge drops IPs that burst. So LB gets 10 per
# 10 s: one per second on average, while a command's few parallel requests still go out at once.
DEFAULT_HOST_POLICIES: dict[str, HostPolicy] = {
    # MB sheds load with `503 Retry-After: 1` (zone "global") even at 1 req/s: retry those a few more times
    "musicbrainz.org": HostPolicy(min_interval=1.0, concurrency=2, retries=5),
    "listenbrainz.org": HostPolicy(window_max=10, window_secs=10.0, concurrency=4),
    "coverartarchive.org": HostPolicy(window_max=20, window_secs=10.0, concurrency=4),
    # Wikimedia asks API clients to keep requests serial-ish (artist images: Wikidata P18 -> Commons)
    "wikidata.org": HostPolicy(concurrency=2),
    "wikimedia.org": HostPolicy(concurrency=2),
}
CONNECTION_BACKOFF = (2.0, 5.0)  # seconds to pause a host after a connection error / reset
CONNECTION_COOLDOWN = 15.0  # pause after the last retry failed
# Response cache budget, counted in JSON text (parsed objects take a few times more): keeps the bot's RSS
# bounded whatever users search for. Larger single bodies are not cached.
CACHE_MAX_BYTES = 24 * 1024 * 1024


class HttpClient:
    """Wraps one aiohttp session. All LBz.bot API clients go through `request()`."""

    def __init__(
        self,
        *,
        contact: str | None = None,
        session: aiohttp.ClientSession | None = None,
        force_ipv4: bool = False,
        max_retries: int = 2,
        timeout: float = 15.0,
        host_policies: dict[str, HostPolicy] | None = None,
    ) -> None:
        self.user_agent = user_agent(contact)
        self._session = session
        self._own_session = session is None
        self._force_ipv4 = force_ipv4
        self._timeout = timeout
        self.max_retries = max_retries
        self.cache = TTLCache(max_bytes=CACHE_MAX_BYTES)
        self._limiters: dict[str, _HostLimiter] = {}
        self._policies = dict(DEFAULT_HOST_POLICIES if host_policies is None else host_policies)
        self._inflight: dict[str, asyncio.Future[Any]] = {}
        self.trace: list[dict[str, Any]] | None = None  # set to [] to record every request sent (dev tools)

    @property
    def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(
                limit=50, ttl_dns_cache=300, family=socket.AF_INET if self._force_ipv4 else 0
            )
            self._session = aiohttp.ClientSession(
                connector=connector,
                timeout=aiohttp.ClientTimeout(total=self._timeout),
                headers={"User-Agent": self.user_agent},
            )
            self._own_session = True
        return self._session

    async def close(self) -> None:
        if self._session is not None and self._own_session and not self._session.closed:
            await self._session.close()

    async def __aenter__(self) -> HttpClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    def limiter(self, host: str) -> _HostLimiter:
        lim = self._limiters.get(host)
        if lim is None:
            policy = HostPolicy()
            for suffix, value in self._policies.items():
                if host == suffix or host.endswith("." + suffix):
                    policy = value
            lim = self._limiters[host] = _HostLimiter(policy=policy)
        return lim

    def _record(self, method: str, url: str, status: int, started: float, sent: float) -> None:
        """Trace one request: `wait` is time spent in the host limiter, `ms` until the response headers."""
        if self.trace is not None:
            now = time.monotonic()
            self.trace.append({"method": method, "url": _safe_url(url), "status": status, "at": started,
                               "wait_ms": round((sent - started) * 1000), "ms": round((now - sent) * 1000)})

    async def head_status(self, url: str, *, cache_ttl: float = 0.0) -> int:
        """Status code of a HEAD request without following redirects (0 on connection errors)."""
        key = "HEAD " + url
        if cache_ttl > 0:
            hit = self.cache.get(key)
            if hit is not _MISS:
                return hit
        limiter = self.limiter(urlsplit(url).hostname or "")
        started = time.monotonic()
        try:
            async with limiter.semaphore:
                await limiter.acquire()
                sent = time.monotonic()
                async with self.session.head(url, allow_redirects=False) as resp:
                    status = resp.status
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return 0
        self._record("HEAD", url, status, started, sent)
        if cache_ttl > 0 and status in (200, 301, 302, 303, 307, 308, 404):
            self.cache.set(key, status, cache_ttl)
        return status

    async def get_json(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        token: str | None = None,
        cache_ttl: float = 0.0,
        timeout: float | None = None,
        retries: int | None = None,
    ) -> Any:
        """GET a JSON document. Returns None for 204 No Content. `timeout` (seconds per attempt) and `retries`
        override the client's and the host's defaults for this request."""
        return await self.request("GET", url, params=params, token=token, cache_ttl=cache_ttl, timeout=timeout,
                                  retries=retries)

    async def post_json(
        self,
        url: str,
        *,
        json_body: Any = None,
        token: str | None = None,
        cache_ttl: float = 0.0,
    ) -> Any:
        return await self.request("POST", url, json_body=json_body, token=token, cache_ttl=cache_ttl)

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        token: str | None = None,
        cache_ttl: float = 0.0,
        timeout: float | None = None,
        retries: int | None = None,
    ) -> Any:
        params = {k: v for k, v in (params or {}).items() if v is not None}
        key = _cache_key(method, url, params, json_body, token)
        if cache_ttl > 0:
            hit = self.cache.get(key)
            if hit is not _MISS:
                return hit
            pending = self._inflight.get(key)
            if pending is not None:
                return await asyncio.shield(pending)
            fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
            self._inflight[key] = fut
            try:
                result, size = await self._send(method, url, params, json_body, token, timeout, retries)
            except BaseException as exc:
                fut.set_exception(exc)
                fut.exception()  # mark retrieved
                raise
            else:
                fut.set_result(result)
                self.cache.set(key, result, cache_ttl, size=size)
                return result
            finally:
                self._inflight.pop(key, None)
        return (await self._send(method, url, params, json_body, token, timeout, retries))[0]

    async def _send(
        self, method: str, url: str, params: dict[str, Any], json_body: Any, token: str | None,
        timeout: float | None = None, retries: int | None = None,
    ) -> tuple[Any, int]:
        """(parsed JSON body, body length)."""
        host = urlsplit(url).hostname or ""
        limiter = self.limiter(host)
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Token {token}"
        if retries is None:
            retries = self.max_retries if limiter.policy.retries is None or not self.max_retries \
                else limiter.policy.retries
        else:  # a per-request override never exceeds the client's own cap (a client with 0 never retries)
            retries = min(retries, self.max_retries)
        per_attempt = aiohttp.ClientTimeout(total=timeout) if timeout else None
        attempt = timeouts = 0
        while True:
            started = sent = time.monotonic()
            status = 0
            try:
                async with limiter.semaphore:
                    await limiter.acquire()
                    sent = time.monotonic()
                    async with self.session.request(
                        method, url, params=params or None, json=json_body, headers=headers,
                        **({"timeout": per_attempt} if per_attempt else {}),
                    ) as resp:
                        limiter.update(resp.headers)
                        status = resp.status
                        self._record(method, url, status, started, sent)
                        if status == 204:
                            return None, 0
                        if 200 <= status < 300:
                            text = await resp.text()
                            return (json.loads(text) if text else None), len(text)
                        body = await resp.text()
                        retry_after = _retry_after(resp.headers)
            except (aiohttp.ClientError, asyncio.TimeoutError, json.JSONDecodeError) as exc:
                if not status:
                    self._record(method, url, 0, started, sent)
                if isinstance(exc, (asyncio.TimeoutError, json.JSONDecodeError)):
                    # a slow or garbled answer is not the edge dropping us: retry once, leave the host open
                    if timeouts < min(1, self.max_retries):
                        timeouts += 1
                        continue
                    log.warning("%s too slow: %s", host, type(exc).__name__)
                    raise ServiceUnavailable(0, f"{type(exc).__name__}: {exc}".strip(), _safe_url(url)) from exc
                # a reset or TLS failure can mean the edge is dropping us: pause the host, don't storm it
                if attempt < min(retries, self.max_retries):  # extra policy retries are for 503s only
                    limiter.block_for(CONNECTION_BACKOFF[min(attempt, len(CONNECTION_BACKOFF) - 1)])
                    attempt += 1
                    continue
                limiter.block_for(CONNECTION_COOLDOWN)
                log.warning("%s unreachable: %s", host, type(exc).__name__)
                raise ServiceUnavailable(0, f"{type(exc).__name__}: {exc}".strip(), _safe_url(url)) from exc

            message = _error_message(body) or f"HTTP {status}"
            if status in RETRY_STATUSES and retry_after is not None:
                # the server said when to come back: hold every request to this host until then
                limiter.block_for(min(retry_after, MAX_RETRY_WAIT))
            if status in RETRY_STATUSES and attempt < retries:
                wait = retry_after if retry_after is not None else 0.5 * 2**attempt
                if wait <= MAX_RETRY_WAIT:
                    attempt += 1
                    log.debug("retrying %s %s after %s (%.1fs)", method, _safe_url(url), status, wait)
                    if retry_after is None:
                        await asyncio.sleep(wait)
                    continue
            raise _error_for(status, message, _safe_url(url))


def _retry_after(headers: Any) -> float | None:
    value = _float(headers.get("Retry-After"))
    if value is None:
        value = _float(headers.get("X-RateLimit-Reset-In"))
    return value


def _error_message(body: str) -> str:
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return ""
    if isinstance(data, dict):
        return str(data.get("error") or data.get("message") or "")
    return ""


def _error_for(status: int, message: str, url: str) -> HttpError:
    if status == 404:
        return NotFound(status, message, url)
    if status in (401, 403):
        return Unauthorized(status, message, url)
    if status == 429:
        return RateLimited(status, message, url)
    if status >= 500:
        return ServiceUnavailable(status, message, url)
    return HttpError(status, message, url)


def _safe_url(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}{parts.path}"


def _cache_key(method: str, url: str, params: dict[str, Any], body: Any, token: str | None) -> str:
    key = f"{method} {url}?{urlencode(sorted(params.items()), doseq=True)}"
    if body is not None:
        key += " " + json.dumps(body, sort_keys=True)
    if token:
        key += " t:" + hashlib.sha256(token.encode()).hexdigest()[:16]
    return key
