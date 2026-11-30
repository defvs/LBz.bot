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
  commands to this guild for instant updates), `LBZBOT_LOG_LEVEL` (default INFO), `LBZBOT_CONTACT` (email or URL in the
  User-Agent `LBz.bot/<version> ( contact )`; LB and MB require contact info, a warning is logged without it).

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
  db.py            sqlite: users, meta, sync_state, listen_counts, guild_visits (below)
  history.py       which artist / album / track keys one listen counts for; reading counts (own, server top)
  sync.py          history sync: first import, /resync, catch-up on use; Pacer for LB requests
  progress.py      import progress message (ephemeral, edited) and the before/after command hooks
  guilds.py        server members by ID (query_members, REST fallback), cached; channel visibility filter;
                   GuildVisits: servers where linked users ran commands (for servers without the bot)
  accounts.py      resolve the target LB user of a command (see below)
  views.py         pagination view (buttons), shared by list commands
  cogs/account.py  /login (modal asking for the LB token, validated via /1/validate-token), /logout, /resync
  cogs/nowplaying.py  /lb
  cogs/stats.py    /topartists /topalbums /toptracks (+ /recent)
  cogs/search.py   /artist /album /track, /glartist /glalbum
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
- MB search can hang while lookups still answer: searches wait 6 s per attempt with one retry, and a command makes
  no second search once one failed (error: "MusicBrainz search is not responding…"; autocomplete picks skip search).
- LB tokens are stored Fernet-encrypted; never logged.

## Listen history sync

LB has no per-user count for one item, and its all-time stats list only the top 1,000 items and are rebuilt
about twice a month. So linked users get exact counts kept by the bot (counts only, never raw listens).

- Tables: `sync_state(lb_user PK casefolded, lb_username, gen, listens, newest_ts, synced_at, job, job_gen,
  job_total, job_done, job_cursor, job_newest, resync_at)` and `listen_counts(lb_user, gen, kind, key, listens,
  own)`, PK (lb_user, gen, kind, key). kind: 0 artist, 1 album (release group), 2 track (recording). key:
  `m:<mbid>` or `n:<norm(artist)>\x1f<norm(title)>` (`n:<norm(name)>` for artists). `own` = listens that are the
  item itself (MBID keys; name keys of listens without an MBID of that kind).
- Keys (history.py): MBIDs only from LB's `mbid_mapping` with artists (a mapping holding only the player's
  recording MBID counts by name). A credit of several artists counts for each. An item counts its MBID's
  listens plus the listens without an MBID under its name and under each credited artist alone; without a
  listen of its MBID, all listens of its name (the name fallback of `Library.find`).
- Import (/login, /resync, a linked user's first command): `/1/user/{u}/listens` backwards with `max_ts`,
  1,000 per request, one at a time; each page commits its counts with the cursor (resumes after a restart),
  then a forward pass for listens that arrived meanwhile. It writes generation `gen + 1` and swaps at the end,
  so /resync keeps the old counts usable. /resync has a one-day cooldown.
- Catch-up: when a linked user runs a command, listens after `newest_ts` (`min_ts`, paging forward from each
  page's newest listen). Commands showing counts wait up to 1.5 s, then it goes on in the background. No timer.
- Politeness: background requests go through `sync.Pacer`: one per second bot-wide, and none while LB's last
  `X-RateLimit-Remaining` is below 15 (waits for the reset). At most 2 imports at once, one sync per user.
  Failed pages are retried after 5, 15, 60, 120 and 300 s, then the import pauses until the user's next command.
- /logout, or a re-link to another LB name: the old name's counts are deleted unless another Discord user
  still links it.
- Server top listeners (/artist, /album, /track in a server), ranked by synced count (users without a finished
  import are left out):
  - With the bot in the server: linked users looked up by ID (`guild.query_members(user_ids=...)`, which needs
    no members intent; REST `fetch_member` as fallback), kept if they can view the channel.
  - Without the bot (user install; Discord gives no member list): the linked users who ran a command in that
    server in the last 90 days, the invoker always included. Table `guild_visits(guild_id, discord_id,
    seen_at, name)`, PK (guild_id, discord_id); `name` is their display name there. The pre-command hook
    records every linked user's command in a server (with or without the bot) in the background, at most
    once an hour per (server, user) unless the name changed; a failed write is logged, never fails the
    command. A visit is only read for its own server. /logout and a re-link to another LB name delete the
    user's visits; visits older than 90 days are pruned (on a write, at most once a day). The section is
    titled with the server's name, or "Top listeners in this server" when the partial server Discord sends
    to a user install has none.
  - In DMs and group DMs, and in /glartist and /glalbum: LB's own top listeners (`top_listeners_field`).
