"""Shared clients, created once per process (bot or dev tool)."""

from __future__ import annotations

from dataclasses import dataclass

from stylus.http import HttpClient
from stylus.lb.client import ListenBrainzClient
from stylus.mb.client import MusicBrainzClient


@dataclass(slots=True)
class Services:
    http: HttpClient
    lb: ListenBrainzClient
    mb: MusicBrainzClient

    @classmethod
    def create(cls, *, contact: str | None = None, lb_token: str | None = None,
               force_ipv4: bool = False) -> Services:
        http = HttpClient(contact=contact, force_ipv4=force_ipv4)
        return cls(http=http, lb=ListenBrainzClient(http, token=lb_token), mb=MusicBrainzClient(http))

    async def close(self) -> None:
        await self.http.close()
