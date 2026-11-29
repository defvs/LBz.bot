from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from multidict import CIMultiDict

from stylus.http import HttpClient
from cryptography.fernet import Fernet

from stylus.db import Database
from stylus.services import Services

FIXTURES = Path(__file__).parent / "fixtures"


def load(name: str) -> Any:
    return json.loads((FIXTURES / f"{name}.json").read_text())


def url(pattern: str) -> re.Pattern[str]:
    """Regex matching a URL that starts with `pattern` (query string allowed)."""
    return re.compile("^" + re.escape(pattern) + r"(\?.*)?$")


class _FakeResponse:
    def __init__(self, status: int, body: str, headers: dict[str, str]) -> None:
        self.status = status
        self.headers = CIMultiDict(headers)
        self._body = body

    async def json(self, content_type: Any = None) -> Any:
        return json.loads(self._body)

    async def text(self) -> str:
        return self._body

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


class MockHTTP:
    """Minimal aiohttp session stand-in. Routes are matched in order and used once each
    (register a route twice for two calls). Unmatched requests fail the test."""

    def __init__(self) -> None:
        self.routes: list[tuple[str, re.Pattern[str], int, str, dict[str, str], BaseException | None]] = []
        self.requests: dict[tuple[str, str], list[SimpleNamespace]] = {}
        self.closed = False

    def add(self, method: str, pattern: re.Pattern[str] | str, *, status: int = 200, payload: Any = None,
            body: str | None = None, headers: dict[str, str] | None = None,
            raises: BaseException | None = None) -> None:
        """`raises`: the request fails with this exception (a timeout, a reset) instead of answering."""
        if isinstance(pattern, str):
            pattern = url(pattern)
        text = body if body is not None else ("" if payload is None else json.dumps(payload))
        self.routes.append((method, pattern, status, text, headers or {}, raises))

    def get(self, pattern: Any, **kw: Any) -> None:
        self.add("GET", pattern, **kw)

    def post(self, pattern: Any, **kw: Any) -> None:
        self.add("POST", pattern, **kw)

    def head(self, pattern: Any, **kw: Any) -> None:
        self.add("HEAD", pattern, **kw)

    def request(self, method: str, target: str, **kwargs: Any) -> _FakeResponse:
        params = kwargs.get("params")
        full = target + ("?" + "&".join(f"{k}={v}" for k, v in params.items()) if params else "")
        self.requests.setdefault((method, target), []).append(SimpleNamespace(kwargs=kwargs))
        for i, (m, pattern, status, text, headers, raises) in enumerate(self.routes):
            if m == method and pattern.match(full):
                del self.routes[i]
                if raises is not None:
                    raise raises
                return _FakeResponse(status, text, headers)
        raise AssertionError(f"no mock for {method} {full}")

    def head_request(self, target: str, **kwargs: Any) -> _FakeResponse:
        return self.request("HEAD", target, **kwargs)

    @property
    def call_count(self) -> int:
        return sum(len(v) for v in self.requests.values())

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def mocked(monkeypatch):
    fake = MockHTTP()
    session = SimpleNamespace(request=fake.request, head=fake.head_request, closed=False, close=fake.close)
    monkeypatch.setattr(HttpClient, "session", property(lambda self: session))
    yield fake


@pytest.fixture
async def services():
    s = Services.create()
    s.http.max_retries = 0
    yield s
    await s.close()


@pytest.fixture
def secret_key() -> str:
    return Fernet.generate_key().decode()


@pytest.fixture
async def db(tmp_path, secret_key):
    d = await Database(tmp_path / "stylus.db", secret_key).connect()
    yield d
    await d.close()


def fake_user(user_id: int, name: str = "someone") -> Any:
    return SimpleNamespace(id=user_id, display_name=name,
                           display_avatar=SimpleNamespace(url=f"https://cdn.discordapp.com/avatars/{user_id}/a.png"))
