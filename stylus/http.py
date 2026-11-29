"""Shared HTTP layer: one aiohttp session, User-Agent, per-host rate limiting, retries, small TTL cache."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import socket
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode, urlsplit

import aiohttp

from stylus import __version__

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


def user_agent(contact: str | None = None) -> str:
    base = f"Stylus/{__version__}"
    return f"{base} ( {contact} )" if contact else base


@dataclass(slots=True)
class _HostLimiter:
    min_interval: float = 0.0
    next_at: float = 0.0
    blocked_until: float = 0.0
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def acquire(self) -> None:
        async with self._lock:
            now = time.monotonic()
            wait = max(self.next_at, self.blocked_until) - now
            if wait > 0:
                await asyncio.sleep(wait)
                now = time.monotonic()
            self.next_at = now + self.min_interval

    def block_for(self, seconds: float) -> None:
        self.blocked_until = max(self.blocked_until, time.monotonic() + seconds)

    def update(self, headers: Any) -> None:
        """Honour ListenBrainz-style X-RateLimit-Remaining / X-RateLimit-Reset-In headers."""
        remaining = _float(headers.get("X-RateLimit-Remaining"))
        reset_in = _float(headers.get("X-RateLimit-Reset-In"))
        if remaining is not None and reset_in is not None and remaining <= 1:
            self.block_for(reset_in + 0.1)


def _float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class TTLCache:
    """Small LRU cache with per-entry expiry."""

    def __init__(self, max_size: int = 1024) -> None:
        self.max_size = max_size
        self._data: OrderedDict[str, tuple[float, Any]] = OrderedDict()

    def get(self, key: str) -> Any:
        item = self._data.get(key)
        if item is None:
            return _MISS
        expires, value = item
        if expires < time.monotonic():
            del self._data[key]
            return _MISS
        self._data.move_to_end(key)
        return value

    def set(self, key: str, value: Any, ttl: float) -> None:
        self._data[key] = (time.monotonic() + ttl, value)
        self._data.move_to_end(key)
        while len(self._data) > self.max_size:
            self._data.popitem(last=False)

    def clear(self) -> None:
        self._data.clear()

    def __len__(self) -> int:
        return len(self._data)


_MISS = object()

# Per-host minimum spacing between requests. MusicBrainz asks for 1 req/s.
DEFAULT_HOST_INTERVALS: dict[str, float] = {
    "musicbrainz.org": 1.0,
}


class HttpClient:
    """Wraps one aiohttp session. All Stylus API clients go through `request()`."""

    def __init__(
        self,
        *,
        contact: str | None = None,
        session: aiohttp.ClientSession | None = None,
        force_ipv4: bool = False,
        max_retries: int = 2,
        timeout: float = 15.0,
        host_intervals: dict[str, float] | None = None,
    ) -> None:
        self.user_agent = user_agent(contact)
        self._session = session
        self._own_session = session is None
        self._force_ipv4 = force_ipv4
        self._timeout = timeout
        self.max_retries = max_retries
        self.cache = TTLCache()
        self._limiters: dict[str, _HostLimiter] = {}
        self._intervals = dict(DEFAULT_HOST_INTERVALS if host_intervals is None else host_intervals)
        self._inflight: dict[str, asyncio.Future[Any]] = {}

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
            interval = 0.0
            for suffix, value in self._intervals.items():
                if host == suffix or host.endswith("." + suffix):
                    interval = value
            lim = self._limiters[host] = _HostLimiter(min_interval=interval)
        return lim

    async def head_status(self, url: str, *, cache_ttl: float = 0.0) -> int:
        """Status code of a HEAD request without following redirects (0 on connection errors)."""
        key = "HEAD " + url
        if cache_ttl > 0:
            hit = self.cache.get(key)
            if hit is not _MISS:
                return hit
        await self.limiter(urlsplit(url).hostname or "").acquire()
        try:
            async with self.session.head(url, allow_redirects=False) as resp:
                status = resp.status
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return 0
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
    ) -> Any:
        """GET a JSON document. Returns None for 204 No Content."""
        return await self.request("GET", url, params=params, token=token, cache_ttl=cache_ttl)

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
                result = await self._send(method, url, params, json_body, token)
            except BaseException as exc:
                fut.set_exception(exc)
                fut.exception()  # mark retrieved
                raise
            else:
                fut.set_result(result)
                self.cache.set(key, result, cache_ttl)
                return result
            finally:
                self._inflight.pop(key, None)
        return await self._send(method, url, params, json_body, token)

    async def _send(
        self, method: str, url: str, params: dict[str, Any], json_body: Any, token: str | None
    ) -> Any:
        host = urlsplit(url).hostname or ""
        limiter = self.limiter(host)
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Token {token}"
        attempt = 0
        while True:
            await limiter.acquire()
            try:
                async with self.session.request(
                    method, url, params=params or None, json=json_body, headers=headers
                ) as resp:
                    limiter.update(resp.headers)
                    status = resp.status
                    if status == 204:
                        return None
                    if 200 <= status < 300:
                        return await resp.json(content_type=None)
                    body = await resp.text()
                    retry_after = _retry_after(resp.headers)
            except (aiohttp.ClientError, asyncio.TimeoutError, json.JSONDecodeError) as exc:
                if attempt < self.max_retries:
                    attempt += 1
                    await asyncio.sleep(0.5 * attempt)
                    continue
                raise ServiceUnavailable(0, f"{type(exc).__name__}: {exc}".strip(), _safe_url(url)) from exc

            message = _error_message(body) or f"HTTP {status}"
            if status == 429 and retry_after is not None:
                limiter.block_for(min(retry_after, MAX_RETRY_WAIT))
            if status in RETRY_STATUSES and attempt < self.max_retries:
                wait = retry_after if retry_after is not None else 0.5 * 2**attempt
                if wait <= MAX_RETRY_WAIT:
                    attempt += 1
                    log.debug("retrying %s %s after %s (%.1fs)", method, _safe_url(url), status, wait)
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
