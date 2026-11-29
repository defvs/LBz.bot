"""Typed ListenBrainz results. Parsers are tolerant: missing keys become None / empty."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any


class StatsRange(StrEnum):
    """Every `range` value ListenBrainz stats accept."""

    THIS_WEEK = "this_week"
    WEEK = "week"
    THIS_MONTH = "this_month"
    MONTH = "month"
    QUARTER = "quarter"
    HALF_YEARLY = "half_yearly"
    THIS_YEAR = "this_year"
    YEAR = "year"
    ALL_TIME = "all_time"

    @property
    def label(self) -> str:
        return RANGE_LABELS[self]


RANGE_LABELS: dict[StatsRange, str] = {
    StatsRange.THIS_WEEK: "this week",
    StatsRange.WEEK: "last week",
    StatsRange.THIS_MONTH: "this month",
    StatsRange.MONTH: "last month",
    StatsRange.QUARTER: "last quarter",
    StatsRange.HALF_YEARLY: "last half year",
    StatsRange.THIS_YEAR: "this year",
    StatsRange.YEAR: "last year",
    StatsRange.ALL_TIME: "all time",
}


class Feedback:
    """Recording feedback scores used by LB."""

    LOVE = 1
    NEUTRAL = 0
    HATE = -1


def _ts(value: Any) -> datetime | None:
    if value in (None, 0, ""):
        return None
    try:
        return datetime.fromtimestamp(int(value), tz=UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _int(value: Any) -> int | None:
    try:
        return int(value) if value is not None and value != "" else None
    except (TypeError, ValueError):
        return None


def _str(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    return s or None


def _tags(tag_block: Any, key: str) -> tuple[str, ...]:
    """Tag names from an LB metadata `tag` block, most-voted first."""
    if not isinstance(tag_block, dict):
        return ()
    items = tag_block.get(key) or []
    seen: dict[str, int] = {}
    for t in items:
        name = _str(t.get("tag")) if isinstance(t, dict) else None
        if name:
            seen[name] = max(seen.get(name, 0), _int(t.get("count")) or 0)
    return tuple(sorted(seen, key=lambda n: -seen[n]))


@dataclass(frozen=True, slots=True)
class ArtistCredit:
    name: str
    mbid: str | None = None
    join_phrase: str = ""

    @classmethod
    def parse_list(cls, items: Any) -> tuple[ArtistCredit, ...]:
        out = []
        for a in items or []:
            if not isinstance(a, dict):
                continue
            name = _str(a.get("artist_credit_name") or a.get("name") or a.get("artist_name"))
            if name:
                out.append(cls(name, _str(a.get("artist_mbid") or a.get("mbid")), a.get("join_phrase") or ""))
        return tuple(out)


@dataclass(frozen=True, slots=True)
class Track:
    """A track as submitted in a listen, with whatever MBIDs LB (or our own lookup) mapped."""

    artist_name: str
    title: str
    release_name: str | None = None
    recording_mbid: str | None = None
    release_mbid: str | None = None
    release_group_mbid: str | None = None
    artist_mbids: tuple[str, ...] = ()
    artists: tuple[ArtistCredit, ...] = ()
    caa_id: int | None = None
    caa_release_mbid: str | None = None
    recording_msid: str | None = None
    duration_ms: int | None = None
    submission_client: str | None = None
    mapped: bool = False  # LB's mbid_mapping was present

    @property
    def artist_mbid(self) -> str | None:
        """The first credited artist's MBID."""
        if self.artists and self.artists[0].mbid:
            return self.artists[0].mbid
        return self.artist_mbids[0] if self.artist_mbids else None

    @property
    def has_mbids(self) -> bool:
        return bool(self.recording_mbid or self.release_mbid or self.release_group_mbid or self.artist_mbids)

    @classmethod
    def from_track_metadata(cls, tm: dict[str, Any], recording_msid: str | None = None) -> Track:
        ai = tm.get("additional_info") or {}
        mp = tm.get("mbid_mapping") or {}
        artist_mbids = mp.get("artist_mbids") or ai.get("artist_mbids") or []
        return cls(
            artist_name=_str(tm.get("artist_name")) or "",
            title=_str(tm.get("track_name")) or "",
            release_name=_str(tm.get("release_name")),
            recording_mbid=_str(mp.get("recording_mbid") or ai.get("recording_mbid")),
            release_mbid=_str(mp.get("release_mbid") or ai.get("release_mbid")),
            release_group_mbid=_str(mp.get("release_group_mbid") or ai.get("release_group_mbid")),
            artist_mbids=tuple(m for m in artist_mbids if m),
            artists=ArtistCredit.parse_list(mp.get("artists")),
            caa_id=_int(mp.get("caa_id")),
            caa_release_mbid=_str(mp.get("caa_release_mbid")),
            recording_msid=_str(recording_msid or ai.get("recording_msid")),
            duration_ms=_int(ai.get("duration_ms")) or (_int(ai.get("duration")) or 0) * 1000 or None,
            submission_client=_str(ai.get("submission_client")),
            mapped=bool(mp),
        )

    def merged(self, **mbids: Any) -> Track:
        """Fill MBID fields that are empty with the given values (never overwrites)."""
        changes = {k: v for k, v in mbids.items() if v and not getattr(self, k)}
        return replace(self, **changes) if changes else self


@dataclass(frozen=True, slots=True)
class Listen:
    track: Track
    user_name: str
    listened_at: datetime | None = None
    inserted_at: datetime | None = None
    playing_now: bool = False

    @classmethod
    def parse(cls, data: dict[str, Any], playing_now: bool = False) -> Listen:
        return cls(
            track=Track.from_track_metadata(data.get("track_metadata") or {}, data.get("recording_msid")),
            user_name=_str(data.get("user_name")) or "",
            listened_at=_ts(data.get("listened_at")),
            inserted_at=_ts(data.get("inserted_at")),
            playing_now=bool(data.get("playing_now") or playing_now),
        )


@dataclass(frozen=True, slots=True)
class ListensPage:
    listens: tuple[Listen, ...]
    latest_listen_ts: int | None = None
    oldest_listen_ts: int | None = None

    @classmethod
    def parse(cls, payload: dict[str, Any]) -> ListensPage:
        return cls(
            listens=tuple(Listen.parse(item) for item in payload.get("listens") or []),
            latest_listen_ts=_int(payload.get("latest_listen_ts")),
            oldest_listen_ts=_int(payload.get("oldest_listen_ts")),
        )


# --- user statistics ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StatArtist:
    name: str
    mbid: str | None
    listen_count: int

    @classmethod
    def parse(cls, d: dict[str, Any]) -> StatArtist:
        mbids = d.get("artist_mbids") or []
        return cls(
            name=_str(d.get("artist_name")) or "",
            mbid=_str(d.get("artist_mbid")) or (mbids[0] if mbids else None),
            listen_count=_int(d.get("listen_count")) or 0,
        )


@dataclass(frozen=True, slots=True)
class StatReleaseGroup:
    artist_name: str
    name: str
    release_group_mbid: str | None
    listen_count: int
    artist_mbids: tuple[str, ...] = ()
    artists: tuple[ArtistCredit, ...] = ()
    caa_id: int | None = None
    caa_release_mbid: str | None = None

    @property
    def artist_mbid(self) -> str | None:
        return self.artist_mbids[0] if self.artist_mbids else None

    @classmethod
    def parse(cls, d: dict[str, Any]) -> StatReleaseGroup:
        return cls(
            artist_name=_str(d.get("artist_name")) or "",
            name=_str(d.get("release_group_name") or d.get("release_name")) or "",
            release_group_mbid=_str(d.get("release_group_mbid")),
            listen_count=_int(d.get("listen_count")) or 0,
            artist_mbids=tuple(d.get("artist_mbids") or ()),
            artists=ArtistCredit.parse_list(d.get("artists")),
            caa_id=_int(d.get("caa_id")),
            caa_release_mbid=_str(d.get("caa_release_mbid")),
        )


@dataclass(frozen=True, slots=True)
class StatRecording:
    artist_name: str
    title: str
    recording_mbid: str | None
    listen_count: int
    release_name: str | None = None
    release_mbid: str | None = None
    artist_mbids: tuple[str, ...] = ()
    artists: tuple[ArtistCredit, ...] = ()
    caa_id: int | None = None
    caa_release_mbid: str | None = None

    @property
    def artist_mbid(self) -> str | None:
        return self.artist_mbids[0] if self.artist_mbids else None

    @classmethod
    def parse(cls, d: dict[str, Any]) -> StatRecording:
        return cls(
            artist_name=_str(d.get("artist_name")) or "",
            title=_str(d.get("track_name") or d.get("recording_name")) or "",
            recording_mbid=_str(d.get("recording_mbid")),
            listen_count=_int(d.get("listen_count") or d.get("total_listen_count")) or 0,
            release_name=_str(d.get("release_name")),
            release_mbid=_str(d.get("release_mbid")),
            artist_mbids=tuple(d.get("artist_mbids") or ()),
            artists=ArtistCredit.parse_list(d.get("artists")),
            caa_id=_int(d.get("caa_id")),
            caa_release_mbid=_str(d.get("caa_release_mbid")),
        )


@dataclass(frozen=True, slots=True)
class StatsPage[T]:
    """One page of a user's top-N statistic. `total_count` is the number of distinct entities in the range."""

    items: tuple[T, ...]
    total_count: int
    offset: int
    range: StatsRange
    user_name: str
    from_ts: int | None = None
    to_ts: int | None = None
    last_updated: int | None = None

    @property
    def empty(self) -> bool:
        return not self.items


# --- metadata -----------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ArtistCreditMeta:
    """Artist credit block of LB metadata responses."""

    name: str
    artists: tuple[ArtistCredit, ...] = ()
    credit_id: int | None = None

    @property
    def mbids(self) -> tuple[str, ...]:
        return tuple(a.mbid for a in self.artists if a.mbid)

    @classmethod
    def parse(cls, d: Any) -> ArtistCreditMeta:
        d = d if isinstance(d, dict) else {}
        return cls(
            name=_str(d.get("name")) or "",
            artists=ArtistCredit.parse_list(d.get("artists")),
            credit_id=_int(d.get("artist_credit_id")),
        )


@dataclass(frozen=True, slots=True)
class MetadataLookup:
    """Result of mapping free-text (artist, recording[, release]) to MBIDs."""

    artist_credit_name: str
    recording_name: str
    recording_mbid: str | None
    artist_mbids: tuple[str, ...] = ()
    release_name: str | None = None
    release_mbid: str | None = None
    release_group_mbid: str | None = None
    caa_id: int | None = None
    caa_release_mbid: str | None = None

    @classmethod
    def parse(cls, d: dict[str, Any]) -> MetadataLookup | None:
        if not d or not d.get("recording_mbid"):
            return None
        rel = (d.get("metadata") or {}).get("release") or {}
        return cls(
            artist_credit_name=_str(d.get("artist_credit_name")) or "",
            recording_name=_str(d.get("recording_name")) or "",
            recording_mbid=_str(d.get("recording_mbid")),
            artist_mbids=tuple(d.get("artist_mbids") or ()),
            release_name=_str(d.get("release_name")),
            release_mbid=_str(d.get("release_mbid")),
            release_group_mbid=_str(d.get("release_group_mbid") or rel.get("release_group_mbid")),
            caa_id=_int(d.get("caa_id") or rel.get("caa_id")),
            caa_release_mbid=_str(d.get("caa_release_mbid") or rel.get("caa_release_mbid")),
        )


@dataclass(frozen=True, slots=True)
class RecordingMetadata:
    mbid: str
    name: str
    artist: ArtistCreditMeta
    length_ms: int | None = None
    first_release_date: str | None = None
    release_name: str | None = None
    release_mbid: str | None = None
    release_group_mbid: str | None = None
    release_year: int | None = None
    caa_id: int | None = None
    caa_release_mbid: str | None = None
    tags: tuple[str, ...] = ()
    artist_tags: tuple[str, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def parse(cls, mbid: str, d: dict[str, Any]) -> RecordingMetadata:
        rec = d.get("recording") or {}
        rel = d.get("release") or {}
        tag = d.get("tag") or {}
        return cls(
            mbid=mbid,
            name=_str(rec.get("name")) or "",
            artist=ArtistCreditMeta.parse(d.get("artist")),
            length_ms=_int(rec.get("length")),
            first_release_date=_str(rec.get("first_release_date")),
            release_name=_str(rel.get("name")),
            release_mbid=_str(rel.get("mbid")),
            release_group_mbid=_str(rel.get("release_group_mbid")),
            release_year=_int(rel.get("year")),
            caa_id=_int(rel.get("caa_id")),
            caa_release_mbid=_str(rel.get("caa_release_mbid")),
            tags=_tags(tag, "recording"),
            artist_tags=_tags(tag, "artist"),
            raw=d,
        )


@dataclass(frozen=True, slots=True)
class ReleaseGroupMetadata:
    mbid: str
    name: str
    artist: ArtistCreditMeta
    type: str | None = None
    date: str | None = None
    caa_id: int | None = None
    caa_release_mbid: str | None = None
    tags: tuple[str, ...] = ()
    artist_tags: tuple[str, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def parse(cls, mbid: str, d: dict[str, Any]) -> ReleaseGroupMetadata:
        rg = d.get("release_group") or d.get("release") or {}
        tag = d.get("tag") or {}
        return cls(
            mbid=mbid,
            name=_str(rg.get("name")) or "",
            artist=ArtistCreditMeta.parse(d.get("artist")),
            type=_str(rg.get("type")),
            date=_str(rg.get("date")),
            caa_id=_int(rg.get("caa_id")),
            caa_release_mbid=_str(rg.get("caa_release_mbid")),
            tags=_tags(tag, "release_group"),
            artist_tags=_tags(tag, "artist"),
            raw=d,
        )


@dataclass(frozen=True, slots=True)
class ArtistMetadata:
    mbid: str
    name: str
    type: str | None = None
    area: str | None = None
    begin_year: int | None = None
    end_year: int | None = None
    rels: dict[str, str] = field(default_factory=dict)  # link type -> url
    tags: tuple[str, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def parse(cls, d: dict[str, Any]) -> ArtistMetadata:
        return cls(
            mbid=_str(d.get("artist_mbid") or d.get("mbid")) or "",
            name=_str(d.get("name")) or "",
            type=_str(d.get("type")),
            area=_str(d.get("area")),
            begin_year=_int(d.get("begin_year")),
            end_year=_int(d.get("end_year")),
            rels={str(k): str(v) for k, v in (d.get("rels") or {}).items()} if isinstance(d.get("rels"), dict) else {},
            tags=_tags(d.get("tag"), "artist"),
            raw=d,
        )


# --- entity listeners / popularity ------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Listener:
    user_name: str
    listen_count: int


@dataclass(frozen=True, slots=True)
class EntityListeners:
    """Top listeners of an artist or release group over a range."""

    mbid: str
    name: str
    listeners: tuple[Listener, ...]
    total_listen_count: int
    total_user_count: int
    range: str
    artist_name: str | None = None
    caa_id: int | None = None
    caa_release_mbid: str | None = None

    @classmethod
    def parse(cls, p: dict[str, Any]) -> EntityListeners:
        return cls(
            mbid=_str(p.get("release_group_mbid") or p.get("artist_mbid")) or "",
            name=_str(p.get("release_group_name") or p.get("artist_name")) or "",
            listeners=tuple(
                Listener(_str(x.get("user_name")) or "", _int(x.get("listen_count")) or 0)
                for x in p.get("listeners") or []
            ),
            total_listen_count=_int(p.get("total_listen_count")) or 0,
            total_user_count=_int(p.get("total_user_count")) or 0,
            range=_str(p.get("range")) or "",
            artist_name=_str(p.get("artist_name")),
            caa_id=_int(p.get("caa_id")),
            caa_release_mbid=_str(p.get("caa_release_mbid")),
        )


@dataclass(frozen=True, slots=True)
class Popularity:
    """Global listen and listener counts of one entity."""

    mbid: str
    total_listen_count: int | None
    total_user_count: int | None

    @classmethod
    def parse(cls, d: dict[str, Any], key: str) -> Popularity:
        return cls(
            mbid=_str(d.get(key)) or "",
            total_listen_count=_int(d.get("total_listen_count")),
            total_user_count=_int(d.get("total_user_count")),
        )


@dataclass(frozen=True, slots=True)
class PopularReleaseGroup:
    """Item of /popularity/top-release-groups-for-artist."""

    release_group_mbid: str
    name: str
    artist: ArtistCreditMeta
    total_listen_count: int
    total_user_count: int
    type: str | None = None
    date: str | None = None
    caa_id: int | None = None
    caa_release_mbid: str | None = None

    @classmethod
    def parse(cls, d: dict[str, Any]) -> PopularReleaseGroup:
        rg = d.get("release_group") or d.get("release") or {}
        return cls(
            release_group_mbid=_str(d.get("release_group_mbid")) or "",
            name=_str(rg.get("name")) or "",
            artist=ArtistCreditMeta.parse(d.get("artist")),
            total_listen_count=_int(d.get("total_listen_count")) or 0,
            total_user_count=_int(d.get("total_user_count")) or 0,
            type=_str(rg.get("type")),
            date=_str(rg.get("date")),
            caa_id=_int(rg.get("caa_id")),
            caa_release_mbid=_str(rg.get("caa_release_mbid")),
        )


@dataclass(frozen=True, slots=True)
class PopularRecording:
    """Item of /popularity/top-recordings-for-artist."""

    recording_mbid: str
    title: str
    artist_name: str
    total_listen_count: int
    total_user_count: int
    artist_mbids: tuple[str, ...] = ()
    release_name: str | None = None
    release_mbid: str | None = None
    length_ms: int | None = None
    caa_id: int | None = None
    caa_release_mbid: str | None = None
    artists: tuple[ArtistCredit, ...] = ()

    @classmethod
    def parse(cls, d: dict[str, Any]) -> PopularRecording:
        return cls(
            recording_mbid=_str(d.get("recording_mbid")) or "",
            title=_str(d.get("recording_name") or d.get("track_name")) or "",
            artist_name=_str(d.get("artist_name")) or "",
            total_listen_count=_int(d.get("total_listen_count")) or 0,
            total_user_count=_int(d.get("total_user_count")) or 0,
            artist_mbids=tuple(d.get("artist_mbids") or ()),
            release_name=_str(d.get("release_name")),
            release_mbid=_str(d.get("release_mbid")),
            length_ms=_int(d.get("length")),
            caa_id=_int(d.get("caa_id")),
            caa_release_mbid=_str(d.get("caa_release_mbid")),
            artists=ArtistCredit.parse_list(d.get("artists")),
        )
