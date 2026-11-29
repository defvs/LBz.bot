# LBz.bot API research notes

Verified live on 2026-11-29 unless tagged `[docs]` (from official docs / LB source, not exercised live) or `[unverified]`.
Trimmed real responses are in `docs/research/samples/` (referenced as `samples/<file>`).
No LB user token was available during research, so everything behind a token (metadata/lookup, popularity, feedback POST,
validate-token success) is `[docs]`. Plan on a recorded-fixture refresh once a token exists (`pytest -m live`).

Base URL: `https://api.listenbrainz.org` (all `/1/...` paths). Always send a descriptive User-Agent
(`LBz.bot/<ver> (<contact>)`); MusicBrainz requires one.

---

## 1. ListenBrainz API

### 1.0 Auth, rate limits, errors

- `Authorization: Token <user token>`. Public (no token) and verified: `/1/user/{u}/listens|playing-now|listen-count`,
  `/1/stats/user/*`, `/1/stats/sitewide/*`, `/1/stats/{artist|release-group}/{mbid}/listeners`,
  `/1/metadata/recording|release_group|artist/`, `/1/feedback/*` GETs, `/1/search/users/`, `/1/art/*`.
- **Token REQUIRED (anti-scraper, 401 without):**
  - `/1/metadata/lookup/` GET+POST: `401 {"code":401,"error":"You need to provide an Authorization header."}`;
    bad token: `401 {"code":401,"error":"Invalid authorization token."}`.
  - ALL `/1/popularity/*` (top-recordings-for-artist, top-release-groups-for-artist, POST recording/artist/release/release-group):
    `401 {"code":401,"error":"Due to bad actors and AI scrapers ... you need to provide an Auth token for this endpoint. Sorry for this mess."}`
  - Any valid user token works. For lookups on users without a linked token (`username` option) the bot needs its own
    LB account token (env, e.g. `LBZBOT_LB_TOKEN`); otherwise degrade gracefully (no popularity counts, no playing-now mapping).
- `GET /1/validate-token` with `Authorization: Token <t>`:
  valid `{"code":200,"message":"Token valid.","valid":true,"user_name":"<MB username>"}`;
  invalid is **HTTP 200** `{"code":200,"message":"Token invalid.","valid":false}` (check `valid`, not status; verified with a bogus token);
  no token -> `400 {"code":400,"error":"You need to provide an Authorization token."}`. Store the returned `user_name` (canonical case).
- Rate limiting (verified): headers on every response incl. errors: `X-RateLimit-Limit: 30`, `X-RateLimit-Remaining`,
  `X-RateLimit-Reset` (unix), `X-RateLimit-Reset-In` (s, ~10). Unauthenticated limit = **30 requests / 10 s per client IP**; the 31st gets
  `429 {"code":429,"error":"You have exceeded your rate limit. See the X-RateLimit-* response headers ..."}`, `Remaining: 0`, no `Retry-After`
  (sleep `X-RateLimit-Reset-In`). Limits for authed requests `[unverified]`; docs say per token. Read the headers and throttle on `Remaining`.
- **Gotcha (hit it): a burst of ~60 parallel requests got my IPv6 address silently blocked by the whole MetaBrainz edge
  (api.listenbrainz.org, musicbrainz.org, coverartarchive.org: TLS EOF / curl exit 35, not a 429) for 15+ min while IPv4 kept working.**
  The bot must throttle client-side (token bucket well under 30/10 s), keep concurrency low, and treat connection resets as
  "blocked, back off", not retry-storm. Consider forcing IPv4 (`aiohttp.TCPConnector(family=socket.AF_INET)`) on the host.
- Error bodies are JSON `{"code": int, "error": str}` (`samples/error_bodies.json`):
  unknown user `404 "Cannot find user: <u>"` (every `/user/{u}/..` and `/stats/user/{u}/..`); bad range `400 "Invalid range: x"`;
  bad MBID `400 "<x> mbid format invalid."` / `"Release group mbid <x> is not valid."`; `max_ts`>=`min_ts` problems `400`.
- Usernames are case-insensitive (`MR_MONKEY` works). Percent-encode them fully (`quote(name, safe="")`): real names contain `/`, `&`, spaces, `@`, unicode.
  A space-containing lookalike (`mr%20monkey`) is a 404, not a fuzzy match. Use `/1/search/users/?search_term=` for "did you mean" (below).
- Constants (verified): default `count`=25, max=**1000** (larger silently clamped; `count=0` gives 0 rows). Applies to `/listens` and `/stats/user/*`.
  Response size at 1000 rows: listens ~1 MB / 1.3 s, stats ~95-250 KB / 0.35 s.

### 1.1 Recent listens

`GET /1/user/{user}/listens?count=N[&max_ts=T | &min_ts=T]` (`samples/lb_listens.json`)

- Newest first. `max_ts`: `listened_at < T`; `min_ts`: `listened_at > T`; use one. Next page: `max_ts = listens[-1].listened_at`.
- Docs: not for scraping whole history (use export API). Fine for recent pages.
- Envelope `{"payload":{"count","latest_listen_ts","oldest_listen_ts","user_id","listens":[...]}}`; the two `*_listen_ts` are the user's global extremes.
- Listen: `{inserted_at, listened_at, recording_msid, user_name, track_metadata}`.
  `track_metadata`:
  - `artist_name`, `track_name`, `release_name` : AS SUBMITTED by the scrobbler (can be messy).
  - `additional_info`: client data, unvalidated, any keys: `duration_ms|duration`, `submission_client(_version)`, `media_player`, `music_service(_name)`,
    `origin_url`, `spotify_id`, `isrc`, `tracknumber`, `recording_mbid`, `release_mbid`, `release_group_mbid`, `artist_mbids[]`, `track_mbid`, `work_mbids[]`, `artist_names[]`, `tags[]`.
  - `mbid_mapping` (server-resolved; **absent when LB found no match**): `recording_mbid`, `recording_name`, `release_mbid`, `release_group_mbid`,
    `artist_mbids[]`, `artists[{artist_mbid, artist_credit_name, join_phrase}]`, `caa_id` (int), `caa_release_mbid`, `url_rels[{type,url}]` (optional).
- `release_group_mbid` is present in current mappings (verified), so a listen alone gives artist + RG + CAA ids: link to `/album/{release_group_mbid}/`,
  cover `.../release/{caa_release_mbid}/{caa_id}-250.jpg`.
- Canonical display name: `"".join(a.artist_credit_name + a.join_phrase for a in mbid_mapping.artists)`; canonical title `mbid_mapping.recording_name`.
  Fallback: `artist_name` / `track_name`. (Required "Artist - Title" rule: use the canonical form when mapped, else raw.)
- `mbid_mapping.release_mbid` can differ from `additional_info.release_mbid`; `caa_release_mbid` can differ from `release_mbid` (cover borrowed from another release of the group). Always use `caa_release_mbid`+`caa_id` for covers.
- Mapping is asynchronous: a fresh scrobble can lack `mbid_mapping` for minutes. Not-found users 404; real user with no listens `count:0, listens:[]`.
- `GET /1/user/{user}/listen-count` -> `{"payload":{"count":147613}}` (live, not batch).

### 1.2 Playing now

`GET /1/user/{user}/playing-now` (`samples/lb_playing_now*.json`: 3 real shapes)

- Idle: HTTP 200 `{"payload":{"count":0,"listens":[],"playing_now":true,"user_id":"rob"}}`.
- Playing: `payload.count==1`, `payload.listens[0] = {"playing_now":true,"track_metadata":{artist_name,track_name,release_name?,additional_info},"user_name"}`.
  **No `listened_at`, no `inserted_at`, no `mbid_mapping`; msid is only `additional_info.recording_msid` (if present).** Verified on 3 live users.
- What `additional_info` can carry depends on the scrobbler (verified examples):
  - Pano Scrobbler (Android): only `duration_ms`, `recording_msid`, client name; `release_name` present. NO MBIDs.
  - Navidrome: `recording_mbid`, `release_mbid`, `release_group_mbid`, `artist_mbids[]`, `artist_names[]`, `duration_ms`, `tracknumber`. (file tags: usable, but client-supplied, can be wrong.)
  - multi-scrobbler (Plex): `release_mbid`, `track_mbid` (a MusicBrainz TRACK id, NOT a recording id), `release_artist_name(s)`, `artist_names[]`, `duration` (s), `music_service_name`. No recording_mbid.
- No timestamp: can't tell how long ago it started or whether it is stale; docs say playing-now is stored only temporarily and overwritten by the next scrobble. Show as "Now playing" without a progress bar. Treat `count==0` -> fall back to last listen.
- **Mapping a playing-now track to MBIDs / cover**, in order:
  1. If `additional_info.recording_mbid` (and `release_mbid`/`release_group_mbid`/`artist_mbids`) exist use them. Cover: `https://coverartarchive.org/release/{release_mbid}/front-250` (404 if no art). `track_mbid` is a different entity: ignore or resolve via MB.
  2. `GET /1/metadata/lookup/?artist_name=..&recording_name=..[&release_name=..][&metadata=true&inc=artist tag release]` with a token `[docs]`:
     returns `{artist_credit_name, artist_mbids[], recording_mbid, recording_name, release_mbid, release_name}`; with `metadata=true` also the recording-metadata block (see 1.6) holding `release.caa_id/caa_release_mbid/release_group_mbid`. Max combined string length `MAX_MAPPING_QUERY_LENGTH`. 200 even on no match. POST variant `{"recordings":[{artist_name,recording_name,release_name?}]}` for batches (no `metadata`/`inc`).
  3. Once a `recording_mbid` is known: `GET /1/metadata/recording/?recording_mbids=<id>&inc=artist tag release` (no token): gives `release.{caa_id,caa_release_mbid,release_group_mbid,name,year}` + canonical artist credit.
  4. Cheap hit: the user's own last listen if it is the same track (repeat plays) already has `mbid_mapping`.
  5. Last resort: MB recording search (section 4), 1 req/s; cover via release-group front URL.
  Cache by `(artist_name, track_name, release_name)` for hours; mappings rarely change.
- `POST /1/playing-now/delete` (auth) clears it `[docs]`; not needed.

### 1.3 User stats

`GET /1/stats/user/{user}/{artists|releases|release-groups|recordings}?range=R&count=N&offset=O`
(`samples/lb_stats_{artists,releases,release_groups,recordings}_this_month.json`)

**Valid `range` values (verified; docs constant `ALLOWED_STATISTICS_RANGE`; default `all_time`):**

| range | meaning (UTC calendar-aligned, NOT rolling) | from..to on 2026-11-29 |
|---|---|---|
| `this_week` | current Mon-Sun week | 11-23 .. 11-30 |
| `this_month` | current calendar month | 11-01 .. 12-01 |
| `this_year` | current calendar year | 2026-01-01 .. 2027-01-01 |
| `week` | last COMPLETED week | 11-16 .. 11-23 |
| `month` | last completed month | 10-01 .. 11-01 |
| `quarter` | last completed calendar quarter | 07-01 .. 10-01 |
| `half_yearly` | last completed half-year | 2026-01-01 .. 07-01 |
| `year` | last completed calendar year | 2025 .. 2026-01-01 |
| `all_time` | everything (from_ts 1009843200 = 2002-01-01) | .. last compute time |

- Rejected with 400 (verified): `half_year last_week last_month last_year today yesterday day this_day 7days 30days month_to_date year_to_date`.
  No rolling windows. The LB web UI itself only exposes this_week, this_month, this_year, week ("Last Week"), month ("Last Month"), year ("Last Year"), all_time;
  the API additionally has `quarter` and `half_yearly`. Offer all 9 in the bot; suggested labels: This week / This month / This year / Last week / Last month / Last quarter / Last half-year / Last year / All time.
- Envelope: `{"payload":{<list>, "count"(this page), "offset", "range", "from_ts", "to_ts", "last_updated", "user_id", "total_artist_count"|"total_release_count"|"total_release_group_count"|"total_recording_count"}}`; list keys `artists | releases | release_groups | recordings`.
- Paging: `count` max 1000, `offset`. Docs: only top 1000 all_time recordings are computed `[docs]`.
- **204 No Content with an EMPTY body** when no stats computed yet (new account / nothing listened): never `.json()` a 204. Also handle `count==0`.
- **Staleness (verified 2026-11-29):** `this_*`, `week`, `month` updated within ~24 h; `all_time` was 35 days old (Oct 25), `year`/`quarter`/`half_yearly` 1-2.5 months old. Docs: stats are rebuilt from dumps on the 1st/15th (+ daily incrementals), deleted listens drop out on the 2nd/16th, imported/back-dated history needs up to 2 weeks. `listen-count` is live and will not match stats. Show `last_updated` in the footer.
- Fields per entry and how often they are missing (measured on 8 real users, count=1000, all_time):
  - `artists[]`: `artist_name`, `listen_count`, `artist_mbid` (missing ~0-6%; "artist_mbid" can also be absent for unmapped). No artist credit list, no image, no CAA ids.
  - `release_groups[]`: `release_group_name`, `artist_name`, `listen_count`, `release_group_mbid`, `artist_mbids[]`, `artists[{artist_credit_name,artist_mbid,join_phrase}]`, `caa_id`, `caa_release_mbid`.
    Missing in practice: `release_group_mbid`/`artist_mbids`/`artists` 0-30% (one user 539 groups, all unmapped ones lack them), `caa_id`/`caa_release_mbid` 1-60% (release exists but no CAA art) -> must handle every optional.
  - `releases[]`: `release_name`, `artist_name`, `listen_count`, `release_mbid`, `artist_mbids`, `artists`, `caa_id`, `caa_release_mbid` (same optionality). Use `release-groups` for "top albums" (merges editions).
  - `recordings[]`: `track_name`, `artist_name`, `listen_count`, `recording_mbid` (missing 1-10%), `release_name` (rarely missing), `release_mbid`, `artist_mbids`, `artists`, `caa_id`, `caa_release_mbid`. No `release_group_mbid` here: for an album link use `/release/{release_mbid}/` or resolve.
  - Names always exist; entries lacking MBIDs get the plain-text name + fallback link (section 2).
- Other user stats `[docs]`, not needed for MVP: `listening-activity?range=` (list of `{from_ts,to_ts,time_range,listen_count}`; verified 200), `daily-activity`, `artist-activity`, `era-activity`, `genre-activity`, `artist-evolution-activity`, `artist-map`, `year-in-music/{year}`.
- Sitewide (verified artists): `GET /1/stats/sitewide/{artists|releases|release-groups|recordings}?range=&count=` same shape (+`total_*_count`); plus listening-activity, artist-activity, era-activity, artist-map.

### 1.4 Per-entity listen counts

- `GET /1/stats/artist/{artist_mbid}/listeners?range=R` (`samples/lb_artist_listeners.json`) no auth:
  `{"payload":{artist_mbid,artist_name,from_ts,to_ts,last_updated,range,total_listen_count,total_user_count,listeners:[{user_name,listen_count}]}}`
  Carbon Based Lifeforms: total_listen_count 354385, total_user_count 4633. **`listeners` holds only the top ~9-10 users** (9 returned).
- `GET /1/stats/release-group/{rg_mbid}/listeners?range=R` (`samples/lb_release_group_listeners.json`): same + `release_group_name, artist_name, artist_mbids, caa_id, caa_release_mbid, release_group_mbid`.
  **One keyless call gives global plays + listeners + cover ids for an album page.** (VLA: 2006 listens, 277 users.)
- Unknown/uncomputed entity: `204` empty body; malformed MBID `400`.
- `/1/popularity/*` (token) `[docs]`: `POST /1/popularity/recording|artist|release|release-group` bodies `{"recording_mbids":[..]}` / `{"artist_mbids":..}` / `{"release_mbids":..}` / `{"release_group_mbids":..}` (up to 1000 ids), response is a list in input order `[{<entity>_mbid,total_listen_count,total_user_count}]` with `null` counts when unknown. `GET /1/popularity/top-recordings-for-artist/{artist_mbid}` -> `[{artist_mbids,artist_name,caa_id,caa_release_mbid,length,recording_mbid,recording_name,release_color{red,green,blue},release_mbid,release_name,total_listen_count,total_user_count}]`;
  `GET /1/popularity/top-release-groups-for-artist/{artist_mbid}` -> `[{artist{..},release{caa_id,caa_release_mbid,date,name,type},release_group{..},release_group_mbid,release_color,tag,total_listen_count,total_user_count}]`.
  Use: global listens+listeners on track embeds (no keyless way for recordings), "top tracks" on `/artist`, popularity ranking of MB search duplicates.
- **One user's play count for a given artist/album/track: no endpoint exists.** Practical ways:
  (a) page the user's `all_time` stats (`/stats/user/{u}/artists|release-groups|recordings?range=all_time&count=1000&offset=..`), find the MBID, cache ~10 min (monthly-stale!);
  (b) top-listeners list above only if the user happens to be in the top ~10;
  (c) otherwise omit. Never count by scanning `/listens`. State "all-time as of <last_updated>" in the footer.

### 1.5 Feedback (love/hate)

- Read, no auth: `GET /1/feedback/user/{user}/get-feedback?score=1|-1&count=&offset=&metadata=true|false` (`samples/lb_feedback_user.json`; verified)
  -> `{"count","feedback":[{created, recording_mbid, recording_msid, score, track_metadata, user_id}], "offset","total_count"?}`. `score` 1 love, -1 hate. `metadata=true` fills `track_metadata` (artist_name, track_name, release_name, mbid_mapping). `recording_mbid` may be null (msid-only entries) - then use `track_metadata`.
- Per-recordings: `GET /1/feedback/user/{user}/get-feedback-for-recordings?recording_mbids=a,b&recording_msids=c` (<= ~75 ids per GET, else 502) or `POST` same path `{"recording_msids":[..],"recording_mbids":[..]}`. Missing feedback -> score `0` row. **Quirk (verified): the deprecated `recordings=` param treats ids as msids; an MBID passed that way returns score 0 under `recording_msid`.** Use `recording_mbids=`.
- All users on a recording: `GET /1/feedback/recording/{recording_mbid}/get-feedback-mbid` (verified, ~2 s; slow) and `.../recording/{msid}/get-feedback`.
- Submit (auth) `[docs]`: `POST /1/feedback/recording-feedback`, header `Authorization: Token ..`, `Content-Type: application/json`, body `{"recording_mbid":"<uuid>","score":1}` (or `recording_msid`); score 1/-1/0 (0 removes); one item per request. 200 ok / 400 / 401. For the currently playing track the msid is in `additional_info.recording_msid` (if the scrobbler sent playing-now with `return_msid`), otherwise obtain the MBID via 1.2.

### 1.6 Metadata endpoints

All accept comma separated MBID lists; `inc` is a SPACE-separated subset of `artist`, `tag`, `release` (send `+`/`%20`). 0.1-0.3 s. No auth.
- `GET /1/metadata/recording/?recording_mbids=a,b&inc=artist tag release` (`samples/lb_metadata_recording.json`) -> dict keyed by recording MBID:
  - `recording {name, length (ms), first_release_date, isrcs[], rels[], url_rels[{type,url}]}`
  - `artist {artist_credit_id, name, artists:[{artist_mbid,name,join_phrase,area,begin_year,type,rels{<type>:<url>}}]}` (`rels` has `wikidata`, `official homepage`, `streaming`, `free streaming`, `youtube`, `social network` ...: ONE url per type, so a second `free streaming` link overwrites the first)
  - `release {mbid, name, year, album_artist_name, caa_id, caa_release_mbid, release_group_mbid}`
  - `tag {recording[], artist[], release_group[]}` entries `{tag, count, genre_mbid?, artist_mbid?}`.
  Unknown MBID -> `200 {}`; malformed -> 400.
- `GET /1/metadata/release_group/?release_group_mbids=a&inc=artist tag release` (`samples/lb_metadata_release_group.json`) -> keyed by RG MBID: `artist{..}`, `release{caa_id,caa_release_mbid,date,name,type,rels}`, `release_group{..}`, `tag`.
- `GET /1/metadata/artist/?artist_mbids=a,b` (`samples/lb_metadata_artist.json`) -> **array**: `[{artist_mbid, mbid, name, type, area, begin_year, rels{...}, tag?}]`.
- `POST /1/metadata/recording/` `{"recording_mbids":[..],"inc":"artist tag"}` for long lists.
- `GET /1/search/users/?search_term=abc` -> `{"users":[{"user_name":..}]}` (verified; fuzzy substring, ~10 results). Useful for "user not found, did you mean".
- **LB has no text-search API for artists/albums/tracks.** The LB website's own search page calls `https://musicbrainz.org/ws/2/{artist|release-group|recording}?query=..&fmt=json` directly from the browser (verified in LB frontend source). Use MB (section 4).
- LB also renders SVG cover-art grids (`GET /1/art/grid-stats/{user}/{range}/{dim}/{layout}/{size}`, `/1/art/artist-grid/{artist_mbid}/{dim}/{layout}/{size}`; verified `image/svg+xml`, 11 KB, 0.2 s, references archive.org thumbs). SVG is NOT usable in Discord embeds; skip (could be rasterised server-side later).

---

## 2. ListenBrainz website URL scheme

The site is a React SPA behind a server that returns **HTTP 200 for any path** (even `/zzzz/`, bad MBIDs, unknown users), so a 200 proves nothing.
Validity can be read from the server-rendered OpenGraph tags (`og:title` is the entity name for real pages, generic "ListenBrainz" otherwise).
Canonical routes taken from LB's own link builders (frontend `utils.tsx`, `EntityPages.tsx`, `userRoutes.tsx`) and checked with OG tags:

| thing | URL | notes |
|---|---|---|
| user profile (listens) | `https://listenbrainz.org/user/{user}/` | `{user}` percent-encoded. No trailing slash -> 308 to slash form (use slash). |
| user stats | `https://listenbrainz.org/user/{user}/stats/?range={range}` | index; `range` one of this_week this_month this_year week month year all_time (**UI rejects `quarter` and `half_yearly`**: it rewrites to `week`; for those ranges link to the plain `/stats/`). |
| top artists/albums/tracks charts | `.../user/{user}/stats/top-artists/?range={r}&page={n}` ; `top-albums/` ; `top-tracks/` | same range list; `page` 1-based (verified in source). |
| artist | `https://listenbrainz.org/artist/{artist_mbid}/` | OG: `Carbon Based Lifeforms`, "350K listens - 21 albums". |
| album | `https://listenbrainz.org/album/{release_GROUP_mbid}/` | **takes a release-GROUP MBID**; a release MBID there renders a generic page. OG image = `coverartarchive.org/release-group/{rg}/front-500`. |
| release | `https://listenbrainz.org/release/{release_mbid}/` | client-only page (generic OG), exists in router. |
| track | `https://listenbrainz.org/track/{recording_mbid}/` | takes a RECORDING MBID. `/recording/{mbid}` and `/release-group/{mbid}` are client redirects to `/track/` and `/album/` (work, but link directly). |
| search (fallback) | `https://listenbrainz.org/search/?search_term={q}&search_type={artist\|album\|track\|playlist\|user}` | `search_type` missing/invalid -> `artist`. Results are MusicBrainz lookups client-side. Verified 200. |
| user feedback | `https://listenbrainz.org/user/{user}/taste/` | loves/hates tab `[unverified query params]` |

Fallbacks when an MBID is missing (never emit a dead link): artist/album/track without MBID -> LB search URL above with `search_type` and `search_term="{artist} {title}"`;
or MB search `https://musicbrainz.org/search?query={q}&type={artist|release_group|recording}&method=indexed`. Prefer the LB search link (consistent with the other links).
Use a release link (`/release/{release_mbid}/`) when only a release MBID exists (stats `recordings[]` rows).
Per-user play counts are not on any entity page.

---

## 3. Cover Art Archive (CAA)

Inputs LB gives you: `caa_release_mbid` + `caa_id` (stats entries, listens' `mbid_mapping`, metadata). Use those; they pick the release that actually has art.

URL forms (all verified; host `coverartarchive.org`):

| form | result |
|---|---|
| `/release/{caa_release_mbid}/{caa_id}-250.jpg` | 250 px thumb, e.g. 18-41 KB |
| `/release/{caa_release_mbid}/{caa_id}-500.jpg` | 500 px thumb, 52-85 KB |
| `/release/{caa_release_mbid}/{caa_id}-1200.jpg` | 1200 px thumb, ~54-270 KB (**if the original is smaller it just returns a recompressed ~original size**: a 550 px original gave a 550 px "1200") |
| `/release/{caa_release_mbid}/{caa_id}.jpg` | ORIGINAL, can be huge (below) |
| `/release/{release_mbid}/front-250 | front-500 | front-1200` | front cover of that release; 404 `text/html` if none |
| `/release/{release_mbid}/front` | original front |
| `/release-group/{rg_mbid}/front-250|500|1200` | front art of the RG's chosen release (MB picks); 404 if none |
| `/release/{release_mbid}` (JSON `Accept` not needed) | index: `{"images":[{id,front,back,types,approved,image,thumbnails{250,500,1200,small,large}}],"release":..}` (`samples/caa_release_index.json`) |

- **GOTCHA: any size suffix other than exactly 250 / 500 / 1200 silently returns the ORIGINAL full-size image** (`front-300` and `front-small` both returned the 175 KB original in my test; for big covers that is megabytes). Never build other suffixes.
- Redirect chain (always, no redirect-free form exists): `coverartarchive.org/...` **307** -> `https://archive.org/download/mbid-{release}/mbid-{release}-{caa_id}_thumb{250|500|1200}.jpg` (originals: `...-{caa_id}.jpg`) **302** -> datanode `https://dnNNNNNN.ca.archive.org/0/items/mbid-{release}/...` (or `iaNNNNNN.us.archive.org/NN/items/...`) **200**. 3 requests, `Access-Control-Allow-Origin: *`, `Content-Type: image/jpeg` (png originals are served as `image/png`).
  Latency measured from this VM: 1.1-1.9 s total for the full chain (archive.org dominates; CAA hop ~0.08 s). Going straight to `archive.org/download/mbid-{r}/mbid-{r}-{caa_id}_thumb250.jpg` saves one hop (1 redirect, ~1.06 s) but binds the bot to archive.org naming; the datanode URL is node-specific and changes, so never persist it. 404s are served by CAA with a `text/html` body.
- **Originals can be huge (verified Content-Length of `/{caa_id}.jpg`):** Radiohead Kid A 16.9 MB, OK Computer 13.9 MB (PNG), Daft Punk Discovery 13.1 MB, To Pimp a Butterfly 9.7 MB, Future Nostalgia 7.0 MB, Tame Impala Currents 4.5 MB; typical albums 0.1-1.8 MB. Same OK Computer cover: 250 px = 41 KB, 500 px = 85 KB, 1200 px = 268 KB.
- Discord compat `[unverified]`: Discord's media proxy normally follows redirects for embed images, but I could not test it here. Test the 3-hop CAA URL in a real embed before relying on it; if flaky, resolve server-side once (HEAD with redirects off to get the archive.org URL) and cache.
- Recommendation: embed thumbnail = `-250.jpg` (or `-500.jpg` for the big image of `/lb`), "full-res on click" = link to `-1200.jpg` (<= ~300 KB), not the original. Offer the original only as an explicit link if wanted.
- Cover for a release-group-only entity with no caa ids (e.g. MB search hit): `release-group/{rg}/front-500`; treat 404 as "no art" and cache the miss.
- Release lookup `cover-art-archive` block (MB, `inc` not needed): `{"front":true,"back":false,"artwork":true,"count":1,"darkened":false}` tells art exists without fetching; release-groups have no such flag.
- Releases without front art: stats rows have no `caa_id`; do not construct URLs then.

---

## 4. MusicBrainz ws/2

Base `https://musicbrainz.org/ws/2/`, always `fmt=json` (else XML). Samples: `samples/mb_search_*.json`, `samples/mb_lookup_*.json`.

- **Rules:** custom `User-Agent: LBz.bot/0.1 ( contact )` required (generic UAs get blocked); **1 request/second average per IP**, serialise all MB calls through one limiter. Observed headers `x-ratelimit-limit: 400`, `x-ratelimit-zone: global` (zone-wide shedding). Under load MB returns **`503 {"error":"The MusicBrainz web server is currently busy. Please try again later."}` with `Retry-After: 1`** even at 1 req/s (hit 4 of ~35 calls in testing, query-independent) -> retry after `Retry-After` up to 3 times. Search latency 0.1-0.2 s.
- Search: `GET /ws/2/{artist|release-group|recording}?query=<lucene>&fmt=json&limit=N&offset=O` (limit max 100; response `{created,count,offset,<plural>:[{...,"score":0-100}]}`).
  - Always send the query through a URL-encoder (`params={"query": q}`).
  - Quote phrases and use fields to avoid junk. Verified results:
    - artist: `artist:"portishead"` or bare `portishead` -> fine (`name, id, type, country, disambiguation, life-span, area, score`).
    - release-group: `releasegroup:"ok computer" AND artist:"radiohead"` -> exactly 1 hit; bare `ok computer` ranks a single by "Lemaitre & RebMoe" equal (100) to Radiohead's album. Extra fields: `primarytype:album`, `secondarytype`, `status:official` (matches via releases).
    - recording: **free text searches only the title**: `radiohead creep` returns covers/tributes ("Radiohead-Creep" by Candy Apple Red). Use `recording:"creep" AND artist:"radiohead"`. Still many duplicates (live versions, compilations, 100-score ties): fetch `limit=25`, drop `video:true`, drop disambiguations containing "live"/"remix"/"demo" unless the user typed them, dedupe on (artist credit, title), prefer entries whose first release has `status` Official and `primary-type` Album/Single. If a token exists, rank candidates with `POST /1/popularity/recording`.
    - `dismax=true` (escapes Lucene syntax, searches default fields): was NOT better for recordings.
  - Unescaped Lucene specials in user text: `AC/DC`, `foo (bar` worked (MB tolerated them) but escape `\ + - && || ! ( ) { } [ ] ^ " ~ * ? : /` or wrap the term in quotes after stripping `"` to be safe.
  - Useful result fields:
    - artist: `id, name, sort-name, type, country, area.name, disambiguation, life-span.begin, score, aliases[]`.
    - release-group: `id, title, primary-type, secondary-types[], first-release-date, artist-credit[{name,joinphrase,artist{id,name}}], count (releases), score`.
    - recording: `id, title, length, first-release-date, disambiguation, video, artist-credit[], releases[{id,title,status,release-group{id,primary-type},date,country}], isrcs, score`.
  - **Artist credit text:** `"".join(c["name"] + c.get("joinphrase","") for c in x["artist-credit"])` (`name` is the credited name, `artist.name` the canonical; `joinphrase` is absent when empty).
  - **No cover-art info in search results.** Get the cover by RG/release MBID (section 3), or via LB `/1/metadata/release_group/` / `/1/stats/release-group/{id}/listeners` (give `caa_id`+`caa_release_mbid`, keyless, no MB rate cost).
  - `first-release-date` is partial (`1997`, `1997-05`, `1997-05-21`); show year only.
- Lookups: `GET /ws/2/{entity}/{mbid}?inc=a+b&fmt=json`:
  - `artist/{id}?inc=url-rels+tags+genres` -> `relations[]` each `{type, url{resource}}` (types seen: `wikidata`, `official homepage`, `bandcamp`, `social network`, `streaming`, `youtube`, `image`?) + `tags[]/genres[]{name,count}`, `life-span`, `area`, `begin-area`, `disambiguation`.
  - `release-group/{id}?inc=artist-credits+releases+tags+genres` -> `title, primary-type, secondary-types, first-release-date, artist-credit, releases[{id,title,status,date,country}]`.
  - `recording/{id}?inc=artist-credits+releases+release-groups+tags+isrcs` -> `title, length, first-release-date, artist-credit, releases, tags`.
  - `release/{id}?inc=artist-credits+release-groups` -> `date, status, country, barcode, cover-art-archive{front,back,count,artwork,darkened}, release-group{id,primary-type}`.
  - `inc` entities are joined with `+`. Browse: `release-group?artist={mbid}&type=album&limit=100`. Lists are capped (25 default).
- Prefer LB metadata endpoints over MB lookups where they overlap (no 1 req/s limit, include CAA ids and tags).

---

## 5. Artist images

LB, MB and CAA host no artist photos. Two keyless chains that work (verified end to end):

**A. Wikidata -> Wikimedia Commons (free licences; attribution may be required)**
1. Wikidata QID: from `GET /1/metadata/artist/?artist_mbids=<mbid>` -> `[0].rels.wikidata` (`https://www.wikidata.org/wiki/Q44190`), or MB `artist/<mbid>?inc=url-rels` relation `type == "wikidata"` (`url.resource`). LB path is free of MB rate limits. Not every artist has one.
2. Image filename: `GET https://www.wikidata.org/w/api.php?action=wbgetclaims&entity=Q44190&property=P18&format=json` ->
   `claims.P18[0].mainsnak.datavalue.value` = `"RadioheadO2211125 composite.jpg"` (`samples/wikidata_p18_radiohead.json`). P18 absent -> no image. Pick `rank: preferred` if present, else first. 0.2 s.
3. Thumbnail URL (no API call needed, deterministic): `f = name.replace(" ", "_")`; `h = md5(f.encode()).hexdigest()`;
   `https://upload.wikimedia.org/wikipedia/commons/thumb/{h[0]}/{h[:2]}/{quote(f)}/{W}px-{quote(f)}` -> `.../thumb/a/a1/RadioheadO2211125_composite.jpg/500px-RadioheadO2211125_composite.jpg` -> 200, 35 KB, 0.08 s, no redirect.
   Alternative (one extra redirect hop, no hashing): `https://commons.wikimedia.org/wiki/Special:FilePath/{quote(name)}?width=500` -> 302 -> 301 -> `thumb.wikimedia.org/...` (0.4 s).
   **Only standard widths work: 250, 330, 500, 960, 1280, 1920 ... `600px-` returned `400`.** Without a width you get the full original (that file is 9.2 MB, 5940x2160).
4. Aspect/licence: P18 images are arbitrary (the Radiohead one is a 2.75:1 panorama: Discord crops thumbnails). Optional attribution/licence: `https://commons.wikimedia.org/w/api.php?action=query&prop=imageinfo&iiprop=url|size|extmetadata&iiurlwidth=500&titles=File:<name>&format=json` (`extmetadata.LicenseShortName`, `Artist`; here `CC BY 4.0`). Use the page `https://commons.wikimedia.org/wiki/File:<name>` as attribution link.
   Wikimedia asks for a descriptive User-Agent on these hosts too.
5. Worked example: Radiohead `a74b1b7f-71a5-4011-9441-d0b5e4122711` -> `Q44190` -> `RadioheadO2211125 composite.jpg` -> `https://upload.wikimedia.org/wikipedia/commons/thumb/a/a1/RadioheadO2211125_composite.jpg/500px-RadioheadO2211125_composite.jpg`. Carbon Based Lifeforms: `Q2556934` -> `Cbl51.PNG`.

**B. Deezer public API (no key; better square photos; ToS grey area for a bot, use as fallback)**
- By id when MusicBrainz/LB has a Deezer URL: LB `metadata/artist rels["free streaming"]` or MB url-rel `https://www.deezer.com/artist/431316` -> `GET https://api.deezer.com/artist/431316` -> `picture_small|medium|big|xl` = `cdn-images.dzcdn.net/images/artist/<hash>/{56|250|500|1000}x...-000000-80-0-0.jpg` (`samples/deezer_artist.json`; 0.12 s, CDN 0.03 s, direct 200).
- By name (less safe): `GET https://api.deezer.com/search/artist?q=radiohead&limit=2` (verified; wrong artist possible, e.g. tribute acts: verify `name` equals the MB name).
- Caveat: LB `rels` is `{type: single url}`, so `free streaming` may hold another service than Deezer; check the host.
- TheAudioDB test key (`/api/v1/json/2/artist-mb.php?i=<mbid>`) returned `{"Message":"Not found"}` for Radiohead: skip. fanart.tv / Spotify need keys.
- Cache resolved URLs per artist MBID for days (also cache negatives).

---

## 6. Recommendations for the bot

1. Treat `mbid_mapping` as the source of truth for listens and stats `artists[]/artist_mbids`; every MBID/caa field is optional. Model all of them `| None` and test with an unmapped entry.
2. `/lb`: call `playing-now`; if `count==0` use `listens?count=1`. Playing-now has NO mbid_mapping and no timestamp: map via `additional_info.recording_mbid` -> `/1/metadata/recording/`, else `/1/metadata/lookup/` (needs a token) -> else MB search; cache by artist+track+release.
3. Get a bot-owned LB token (env `LBZBOT_LB_TOKEN`) for token-gated endpoints (`metadata/lookup`, `popularity/*`); use users' own tokens for their feedback writes. Never log tokens; `validate-token` returns 200 with `valid:false` on bad tokens.
4. Stats `range`: expose all 9 values (this_week, this_month, this_year, week, month, quarter, half_yearly, year, all_time) with "This/Last" labels; they are calendar-aligned, there is no rolling 7/30 days. Default `all_time`? (LB default) - consider `this_week`/`month` since all_time is ~monthly stale.
5. Handle `204` (empty body) and `count==0` for stats; show a plain "no stats yet" embed. Footer: `last_updated`. Warn nothing else.
6. Albums = stats `release-groups` (link `/album/{release_group_mbid}/`); tracks = `recordings` (`/track/{recording_mbid}/`); artists `/artist/{artist_mbid}/`. `recordings[]` rows carry `release_mbid` only, so link the album part via `/release/{release_mbid}/`.
7. Missing MBID -> LB search link `https://listenbrainz.org/search/?search_term=<artist title>&search_type=<artist|album|track>`; the LB site returns 200 for everything, so never "check" links by status code.
8. Display name: join `artists[].artist_credit_name + join_phrase`, fall back to `artist_name`; title from `recording_name`/`release_group_name`/`track_name`; always `Artist - Title`.
9. Search: MB only (no LB search API). Use fielded Lucene (`recording:"x" AND artist:"y"`, `releasegroup:"x" AND artist:"y"`, `artist:"x"`), quote/escape input, `limit=25`, filter/dedupe recordings, ranking by popularity when a token exists. One global 1 req/s limiter, retry 503 honouring `Retry-After`, send `LBz.bot/x ( contact )` UA.
10. Throttle LB client-side (30 req/10 s unauth, read `X-RateLimit-Remaining/-Reset-In`), keep concurrency small, back off on connection resets (an IP got blocked by a burst), consider IPv4-only. Cache: stats 5-10 min, metadata/lookups hours, CAA/Wikimedia misses days.
11. Covers: thumbnail `https://coverartarchive.org/release/{caa_release_mbid}/{caa_id}-250.jpg` (500 for the large `/lb` image), full-res link `...-1200.jpg`. NEVER use unlisted suffixes (`front-300`, `front-small`) or `{caa_id}.jpg`/`front` in an embed: they return the original (up to 17 MB). 3-hop redirect, ~1.2 s: test that Discord renders it, else resolve server-side once and cache. If no `caa_id`: `release-group/{rg}/front-250`, 404 = no art (cache).
12. Album/track page data without MB: `/1/stats/release-group/{rg}/listeners` (global plays/listeners + caa ids, keyless), `/1/metadata/recording|release_group|artist/` (tags, year, area, links, no rate limit issue). Global recording plays need `POST /1/popularity/recording` (token).
13. "Your plays of X" has no endpoint: look X up in the user's cached all_time top-1000 pages, otherwise omit; never scan listens.
14. Artist images: LB metadata `rels.wikidata` -> Wikidata P18 -> `upload.wikimedia.org/.../thumb/{h0}/{h0h1}/{file}/500px-{file}` (standard widths only; no redirect); Deezer artist id from `rels["free streaming"]` as a square-photo fallback; none -> no image. Link attribution to the Commons file page.
15. Tests: record fixtures from `samples/` (listens, three playing-now shapes, stats incl. optional-field cases, 204/404/429/503 bodies in `error_bodies.json`); `@pytest.mark.live` for token-gated ones once a token is available.
