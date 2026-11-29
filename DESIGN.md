# LBz.bot — design

A ListenBrainz Discord bot in the style of .fmbot. Slash commands only (no message content intent).
Codename: LBz.bot. Repo: /workspace/lbzbot (local git, branch `main`).

## Requirements (from the owner)

1. `/lb` — currently playing (falls back to the last listen). The most important command.
2. Statistics: top artists, tracks (recordings), albums (release groups), over every range ListenBrainz offers.
3. Search: track / album / artist.
4. Every output is a Discord embed, with links to the ListenBrainz pages (MusicBrainz where LB has no page).
5. Tracks and albums are always written `Artist - Title` / `Artist - Album`.
6. Low-res cover art from LB / MB / CAA in the embed, full-res on click.
7. Users connect their ListenBrainz account with their LB user token (from https://listenbrainz.org/settings/).
8. Runs as a docker container (compose.yaml).

## Stack

- Python 3.13, discord.py 2.x (`app_commands`, cogs), aiohttp, aiosqlite, cryptography (Fernet).
- Tests: pytest + pytest-asyncio; HTTP mocked from recorded fixtures in `tests/fixtures/`;
  live API tests marked `@pytest.mark.live` (opt-in: `pytest -m live`).
- Entry point: `python -m lbzbot`.
- Config from env: `DISCORD_TOKEN` (required), `LBZBOT_DB_PATH` (default `./lbzbot.db`, `/data/lbzbot.db` in docker),
  `LBZBOT_SECRET_KEY` (Fernet key, required; encrypts LB tokens at rest), `LBZBOT_DEV_GUILD_ID` (optional: also sync
  commands to this guild for instant updates), `LBZBOT_LOG_LEVEL` (default INFO), `LBZBOT_CONTACT` (optional, goes in
  the MusicBrainz User-Agent).

## Layout

```
lbzbot/
  __main__.py      entry: load config, run bot
  config.py        env config (dataclass)
  bot.py           Bot subclass: shared http session + clients + db; loads every cog in lbzbot/cogs; syncs commands
  http.py          shared aiohttp session, User-Agent, per-host rate limiting (MB: 1 req/s), retries, small TTL cache
  lb/client.py     ListenBrainz API client (typed results from lb/models.py)
  lb/models.py     dataclasses: Listen, Track, Artist, ReleaseGroup, Recording, StatsPage, ...
  mb/client.py     MusicBrainz ws/2 client: search + lookups
  art.py           cover art resolution -> CoverArt(thumb_url, full_url)
  links.py         URL builders for LB / MB pages
  embeds.py        shared embed helpers: colour, author line, `artist_title()`, apply_cover(), truncation, error embeds
  db.py            sqlite: users(discord_id PK, lb_username, token_enc, linked_at)
  accounts.py      resolve the target LB user of a command (see below)
  views.py         pagination view (buttons), shared by list commands
  cogs/account.py  /login (modal asking for the LB token, validated via /1/validate-token), /logout
  cogs/nowplaying.py  /lb
  cogs/stats.py    /topartists /topalbums /toptracks (+ /recent)
  cogs/search.py   /artist /album /track
tests/
docs/research/     research notes (API shapes, fmbot/BrainzBot embed styles, Discord specifics)
```

## Conventions (all cogs)

- Every user-facing reply is an embed (errors too). Use helpers in `embeds.py`; never build ad-hoc colours/footers.
- Target user resolution (`accounts.resolve_target`): optional `user` (Discord member) and `username` (LB name)
  options on every per-user command. Order: `username` > `user`'s linked account > invoker's linked account. If none,
  an error embed pointing to `/login` (or the `username` option).
- Names: `embeds.artist_title(artist, title)` -> `Artist - Title`. Used for tracks and albums everywhere.
- Links: every artist/album/track name that has an MBID links to its LB page (`links.py`); without an MBID, fall back
  to the best available page (LB search or MB search) — never a dead link.
- Cover art: `art.py` returns both a small and a full-size URL; `embeds.apply_cover(embed, cover)` is the only place
  that decides how they go into the embed (so the "low res shown, full res on click" choice lives in one spot).
- Commands must `defer()` before network work when it can exceed ~2 s, and must work as a user-installed app too
  (guild + user installs, guild/DM/private-channel contexts).
- UI text: facts only. No taglines, no narration, no filler emoji. Short footers.
- Discord limits respected everywhere (embed 6000 chars, description 4096, field 1024, title 256, 25 fields).
- Lookups are cached briefly (TTL) to stay polite with LB/MB rate limits; MB is limited to 1 req/s globally.
- LB tokens are stored Fernet-encrypted; never logged.
