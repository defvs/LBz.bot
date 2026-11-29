from datetime import UTC, datetime

import discord

from lbzbot import embeds
from lbzbot.art import CoverArt
from lbzbot.errors import TokenRequired, UserError
from lbzbot.http import HttpError, NotFound, RateLimited, ServiceUnavailable


def test_artist_title():
    assert embeds.artist_title("A", "B") == "A - B"
    assert embeds.artist_title("", "B") == "B"
    assert embeds.artist_title("A", None) == "A"


def test_sanitize_and_link():
    assert embeds.sanitize("*a_b*") == r"\*a\_b\*"
    assert embeds.sanitize("[x]") == r"\[x\]"
    assert embeds.sanitize("# big") == r"\# big"
    assert embeds.link("A [B]", "https://x/y(1)") == r"[A \[B\]](https://x/y%281%29)"
    assert embeds.link("plain", None) == "plain"


def test_plural_truncate_timestamp_footer():
    assert embeds.plural(1, "listen") == "1 listen"
    assert embeds.plural(12345, "listen") == "12,345 listens"
    assert embeds.truncate("abcdef", 4) == "abc…"
    assert embeds.timestamp(datetime(2026, 1, 1, tzinfo=UTC), "f") == "<t:1767225600:f>"
    assert embeds.footer_text("Now playing", None, "", "3 listens") == "Now playing · 3 listens"


def test_apply_cover_single_switch(monkeypatch):
    cover = CoverArt("t", "https://l", "https://f")
    e = embeds.apply_cover(discord.Embed(), cover)
    assert e.thumbnail.url == "https://f"
    monkeypatch.setattr(embeds, "COVER_MODE", "large")
    assert embeds.apply_cover(discord.Embed(), cover).thumbnail.url == "https://l"
    assert embeds.apply_cover(discord.Embed(), None).thumbnail.url is None


def test_fit_enforces_limits():
    e = discord.Embed(title="t" * 300, description="d" * 7000)
    for i in range(30):
        e.add_field(name="n" * 300, value="v" * 2000)
    embeds.fit(e)
    assert len(e.title) == 256 and 0 < len(e.fields) <= 25
    assert all(len(f.value) <= 1024 and len(f.name) <= 256 for f in e.fields)
    assert len(e) <= 6000
    small = discord.Embed(description="x")
    for i in range(30):
        small.add_field(name=str(i), value="v")
    assert len(embeds.fit(small).fields) == 25


def test_author_links_profile():
    e = embeds.set_lb_author(discord.Embed(), "rob", icon_url="https://i")
    assert e.author.url == "https://listenbrainz.org/user/rob/" and e.author.icon_url == "https://i"


def test_error_for():
    assert embeds.error_for(UserError("Nope.")).description == "Nope."
    assert "/login" in embeds.error_for(TokenRequired()).description
    assert embeds.error_for(NotFound(404, "x")).colour == embeds.ERROR_COLOUR
    e = embeds.error_for(ServiceUnavailable(503, "x", "https://musicbrainz.org/ws/2/artist"))
    assert e.description.startswith("MusicBrainz") and e.footer.text == "Error 503"
    # the host that failed is named, for 404s too
    assert embeds.error_for(NotFound(404, "x", "https://musicbrainz.org/ws/2/release/x")).description == (
        "Not found on MusicBrainz.")
    assert embeds.error_for(NotFound(404, "x", "https://api.listenbrainz.org/1/user/x")).description == (
        "Not found on ListenBrainz.")
    # a 4xx is a rejected request, not an outage to retry
    e = embeds.error_for(HttpError(400, "bad query", "https://musicbrainz.org/ws/2/recording"))
    assert e.description == "MusicBrainz rejected the request." and e.footer.text == "Error 400"
    assert "did not respond" in embeds.error_for(ServiceUnavailable(0, "timeout", "https://coverartarchive.org/x")
                                                 ).description
    assert embeds.error_for(RateLimited(429, "x", "https://musicbrainz.org/ws/2/x")).description.startswith(
        "MusicBrainz is rate limiting")


# --- linked names --------------------------------------------------------------------------------

from lbzbot.lb.models import (ArtistCredit, ArtistCreditMeta, RecordingMetadata, StatArtist,  # noqa: E402
                              StatRecording, StatReleaseGroup, Track)
from lbzbot.mb.client import MBRecording, MBReleaseGroup  # noqa: E402

LB = "https://listenbrainz.org"
DUO = (ArtistCredit("Röyksopp", "a1", " feat. "), ArtistCredit("Susanne Sundfør", "a2"))
DUO_LINKED = f"[Röyksopp]({LB}/artist/a1/) feat. [Susanne Sundfør]({LB}/artist/a2/)"


def test_linked_track_and_album_from_track():
    t = Track("Röyksopp feat. Susanne Sundfør", "Tell Him", release_name="Profound Mysteries", recording_mbid="r1",
              release_group_mbid="g1", artists=DUO)
    assert embeds.linked_artists(t) == DUO_LINKED
    assert embeds.linked_track(t) == f"{DUO_LINKED} - [Tell Him]({LB}/track/r1/)"
    assert embeds.linked_track(t, bold=True) == f"**{DUO_LINKED} - [Tell Him]({LB}/track/r1/)**"
    assert embeds.linked_album(t) == f"{DUO_LINKED} - [Profound Mysteries]({LB}/album/g1/)"
    assert embeds.linked_album(Track("A", "B")) == ""


def test_linked_artists_keeps_submitted_name():
    # credits are placed where they appear in the submitted name (case/accent-insensitive)
    t = Track("royksopp, Susanne Sundfor", "x", artists=DUO)
    assert embeds.linked_artists(t) == f"[royksopp]({LB}/artist/a1/), [Susanne Sundfor]({LB}/artist/a2/)"
    # a credit that cannot be placed: one credited artist links the whole name, several fall back to search
    assert embeds.linked_artists(Track("RYX", "x", artists=(ArtistCredit("Röyksopp", "a1"),))) == f"[RYX]({LB}/artist/a1/)"
    assert embeds.linked_artists(Track("X & Y", "x", artists=DUO)).startswith(f"[X & Y]({LB}/search/?search_term=X%20%26%20Y")
    # no credits: one MBID links the artist page, none links the search
    assert embeds.linked_artists(Track("Solo", "x", artist_mbids=("m",))) == f"[Solo]({LB}/artist/m/)"
    assert embeds.linked_artists(Track("A_B", "x")) == rf"[A\_B]({LB}/search/?search_term=A_B&search_type=artist)"
    # short names only match whole words
    assert embeds.linked_artists(Track("A & Alpha", "x", artists=(ArtistCredit("A", "m"), ArtistCredit("Alpha", "n")))) \
        == f"[A]({LB}/artist/m/) & [Alpha]({LB}/artist/n/)"


def test_linked_names_from_stats_mb_and_metadata():
    rec = StatRecording("Röyksopp feat. Susanne Sundfør", "Tell Him", "r1", 3, release_name="P", release_mbid="rel",
                        artists=DUO)
    assert embeds.linked_track(rec) == f"{DUO_LINKED} - [Tell Him]({LB}/track/r1/)"
    assert embeds.linked_album(rec) == f"{DUO_LINKED} - [P]({LB}/release/rel/)"
    rg = StatReleaseGroup("Röyksopp", "P", "g1", 3, artist_mbids=("a1",))
    assert embeds.linked_album(rg) == f"[Röyksopp]({LB}/artist/a1/) - [P]({LB}/album/g1/)"
    assert embeds.linked_artists(StatArtist("Röyksopp", "a1", 3)) == f"[Röyksopp]({LB}/artist/a1/)"
    credit = [{"name": "Röyksopp", "joinphrase": " feat. ", "artist": {"id": "a1", "name": "Röyksopp"}},
              {"name": "Susanne Sundfør", "artist": {"id": "a2", "name": "Susanne Sundfør"}}]
    mbr = MBRecording.parse({"id": "r1", "title": "Tell Him", "artist-credit": credit})
    assert mbr.artist_credit == "Röyksopp feat. Susanne Sundfør" and mbr.artists == DUO
    assert embeds.linked_track(mbr) == f"{DUO_LINKED} - [Tell Him]({LB}/track/r1/)"
    mbg = MBReleaseGroup.parse({"id": "g1", "title": "P", "artist-credit": credit})
    assert embeds.linked_album(mbg) == f"{DUO_LINKED} - [P]({LB}/album/g1/)"
    meta = RecordingMetadata("r1", "Tell Him", ArtistCreditMeta("Röyksopp feat. Susanne Sundfør", DUO),
                             release_name="P", release_group_mbid="g1")
    assert embeds.linked_track(meta) == f"{DUO_LINKED} - [Tell Him]({LB}/track/r1/)"
    assert embeds.linked_album(meta) == f"{DUO_LINKED} - [P]({LB}/album/g1/)"
    assert embeds.linked_track_title(meta) == f"[Tell Him]({LB}/track/r1/)"
    assert embeds.linked_album_title(rg) == f"[P]({LB}/album/g1/)"
