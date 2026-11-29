# fmbot and BrainzBot: UX reference for LBz.bot

Sources read (shallow clones in `docs/research/_src/`, git-ignored):

- fmbot: `https://github.com/fmbot-discord/fmbot` (NOT `fmbot-org/fmbot`, which 404s). C#/.NET, NetCord. Read at HEAD (Nov 2026).
- BrainzBot: `https://github.com/coopw1/BrainzBot`. discord.js v14, MongoDB. Last commit 2025-12-15.
- fm.bot docs pages are client-rendered and returned 404 shells to curl; the source and `Resources/Locales/en.json` are the authority.

Paths below are relative to `_src/fmbot/src/FMBot.Bot/` unless noted. Every string in section 1 is copied from `Resources/Locales/en.json` or the builder code, with `{{x}}` as the placeholder.

## 0. Read this first

1. **Current fmbot no longer uses classic embeds.** Nearly everything is Discord Components V2: one `ComponentContainer` (a card with an accent colour stripe) holding `TextDisplay`, `Separator`, `Section` (text + thumbnail on the right), `ActionRow` blocks. There is no embed author, title, footer, fields or timestamp. The equivalents are:
   - container accent colour = embed colour
   - first TextDisplay with `###`/`##` header = embed title / author
   - `-# small text` TextDisplay at the bottom = embed footer
   - `Section` with thumbnail = embed thumbnail
   - Separator = blank line / divider
2. LBz.bot requirement 4 says "every output is a Discord embed". Recommendation: use classic embeds (`discord.Embed`) with the mapping above. They work with a `content`-less message plus buttons, have a real footer and timestamp, and render the same everywhere. discord.py LayoutView (CV2) is an option, but CV2 messages cannot carry `content` or `embeds`, so do not mix. Section 3 is written as classic embeds.
3. fmbot writes tracks as `**Track** by **Artist**` (or `**Artist** - **Track**` in top lists). LBz.bot must write `Artist - Title` / `Artist - Album` everywhere, so do not copy the "by" wording.
4. Last.fm-only features (love, WhoKnows, crowns, Spotify/Apple data, supporter tiers, billboard) are out of scope; they are listed only where they shape layout.

### 0.1 fmbot visual vocabulary

| Element | Markdown | Where |
|---|---|---|
| Card title | `### [Title](url)` (top lists, recent) or `## [Name](url)` (info commands) | first text block |
| Small text / footer | `-# text` (Discord subtext) | every footer, hints, secondary lines |
| Entry separator | `·` between footer items, ` • ` between artist and album, ` - ` between name and play count, ` — ` (em dash) between stats | see below |
| Plays | `*N plays*` italic in lists; `**N** plays` bold in info cards; `1 play` singular | `shared.plays_one/_other` |
| Numbers | thousands separators via user number format (`12,345`) | everywhere |
| Link rule | `MarkdownLink(text, url)` returns plain escaped text when the url is invalid or the name contains `[`/`<`/newlines/emoji/markdown-breaking chars, never a broken link | `FMBot.Domain/Extensions/DiscordStringExtensions.cs` |
| Escaping | `Sanitize()` backslash-escapes `* _ ~ \` > |` etc. and line-start `#`, `-`, `1.` | same file |
| Timestamps | `<t:UNIX:R>` (relative), `<t:UNIX:t>` (time), `<t:UNIX:f>` (date+time), `<t:UNIX:D>` (date) | recent, fm, info |
| Colours | Last.fm red `#BA0000` (lists, default), warning orange `#FFAE42` (errors, empty states), success green `#32CD32`, info blue `#448AFF`; `fm`/info cards use a colour sampled from the cover (fallback red) | `Resources/DiscordConstants.cs` |
| Counts footer | `Page {{page}}/{{pages}} - {{count}} different artists` | lists |
| Buttons | first / prev / next / last / jump as custom emoji, style Secondary; no labels | `Services/StringService.cs` `GetPaginationActionRow` |

---

## 1. fmbot, reconstructed

### 1a. Now playing (`/fm`, text `.fm`)

Files: `SlashCommands/PlaySlashCommands.cs` (command, options), `Builders/PlayBuilders.cs:303` `NowPlayingAsync`, `Services/UserService.cs:1127` `GetFooterAsync` / `:1209` `CreateFooter`, `Services/TemplateService.cs`, `Models/TemplateOptions/TemplateOption.cs`, `FMBot.Domain/Extensions/DiscordStringExtensions.cs:87` `TrackToLinkedString`.

Command: `/fm [user] [embed-type]`. `user` is a user autocomplete; `embed-type` overrides the stored setting for one call. Works in guilds, DMs and as a user-install app. A per-channel cooldown can exist (server setting): an ephemeral `This channel has a {{n}} second cooldown on /fm. Please wait for this to expire before using this command again.`

**Modes** (`FMBot.Domain/Models/FmEmbedType.cs`, chosen in `/mode` / settings select menu; guild and channel settings can force one):

| Enum | UI name | Description in settings | Shape |
|---|---|---|---|
| `EmbedMini` = 0 | "Embed" | "Last track (default)" | CV2 card, thumbnail, one track. **Default.** |
| `EmbedFull` = 1 | "Embed full" | "Two last tracks" | card, current + previous |
| `EmbedTiny` = 4 | "Embed tiny" | "Last track, extra compact embed" | card, no thumbnail, no user header |
| `TextFull` = 2 | "Text full" | "Two last tracks" | plain message |
| `TextMini` = 3 | "Text" | "Last track" | plain message |
| `TextOneLine` = 5 | "Text one-line" | "One-line with last track. Disables footer options and album" | one line |

Data flow: fetch the 2 most recent items from Last.fm (`recentTracks[0]` = current or last, `[1]` = previous). `NowPlaying == true` on `[0]` means currently playing; otherwise it is "last played".

**Header line (all card modes)** is the first line of the text block, in small text:

- playing: `-# Now playing for {{user}}` (`fm.nowPlayingFor`)
- not playing: `-# Last played <t:UNIX:R> for {{user}}` (`fm.lastPlayedFor`)
- `{{user}}` = `[DisplayName](lastfm user url) ⭐` (a role icon suffix for supporters only); when looking at someone else: `{{user}}, requested by {{requester}}` (`shared.requestedByTitle`).
- With `smallText` on (default) the whole line is prefixed `-# `.

**Track block** (`TrackToLinkedString`):

```
### [Track name](track url)        <- bigTrackName=true  (EmbedMini, current track of EmbedFull)
**[Track name](track url)**         <- bigTrackName=false (EmbedTiny, previous track)
**Artist** • *Album*                <- album part omitted when no album
```

Code (`DiscordStringExtensions.cs:87`):

```csharp
description.AppendLine($"### {MarkdownLink(track.TrackName, track.TrackUrl)}");   // or "**...**"
description.Append($"**{Sanitize(track.ArtistName)}**");
if (!string.IsNullOrWhiteSpace(track.AlbumName))
    description.Append($" • *{Sanitize(track.AlbumName)}*");
```

**EmbedMini** (default), top to bottom:

1. `Section` (thumbnail = album cover on the right): text `-# Now playing for {{user}}\n### [Track](url)\n**Artist** • *Album*`. No cover: same text without the section.
2. Footer text display (small text), only if the footer has content (see below).
3. Optional "also playing" line (server members playing the same track).
4. Optional buttons (user-configured, max N): link buttons (Last.fm track/album/artist/library, Spotify, Apple Music, RYM) or interaction buttons (preview, lyrics, album cover, album tracks, artist tracks). One button is folded into a `Section` accessory next to the footer text; several go in an `ActionRow`.
5. Accent colour: sampled from the cover (`GetAccentColorWithAlbum`), or Last.fm red / role colour / custom per user setting.

**EmbedFull**: as Mini, then `Separator`, then:

```
-# Previous:
**[Previous track](url)**
**Artist** • *Album*
```

then `Separator` and the footer.

**EmbedTiny**: no header, no thumbnail: `**[Track](url)**\n**Artist** • *Album*` then footer. Accent colour only if the user customised it.

**TextMini** (`TrackToString`): 

```
**Track**
By **Artist** | *Album*
{footer}
```

**TextFull** (needs a previous track):

```
*{{user}}'s now playing:*          (or "*{{user}}'s last played track:*")
**Track**
By **Artist** | *Album*

*Previous:*
**Previous track**
By **Artist** | *Album*
{footer}
```

**TextOneLine**: `**{{user}}** is listening to **{{track}}** by **{{artist}}**` (`fm.textOneLine`, mentions stripped).

**Footer** (the part that shows play counts etc.). The user picks any of ~30 options (`FMBot.Domain/Models/FmFooterOption.cs`, bit flags). **Default is only `TotalScrobbles`**, so the stock footer is a single line `-# 12,345 total scrobbles`. Items and strings (`footer.*` in en.json; order = `FooterOrder` in `TemplateOption.cs`):

| Option | Order | String |
|---|---|---|
| Loved (shown only if loved) | 10 | `❤️ Loved track` |
| Artist plays | 20 | `{{n}} artist scrobbles` (`1 artist scrobble`) |
| Album plays | | `{{n}} album scrobbles` |
| Track plays | | `{{n}} track scrobbles` |
| Total scrobbles | 50 | `{{n}} total scrobbles` |
| Artist plays last week | 60 | `{{n}} artist plays this week` (also `album`/`track`, and `this month`) |
| Artist country | | country name from MusicBrainz |
| Artist birthday | | `🎂 today` / `🎂 {{date}}` / `🎂 tomorrow (turns {{age}})` ... |
| Artist genres | | genre list, joined with ` - `, on its own line above the other items |
| Track duration | 310 | `🕒 3:45` (clock emoji chosen by minutes) |
| BPM | | `{{value}} bpm` |
| Server rank/listeners, crown, global rank | | `WhoKnows #{{rank}}`, `{{n}} album listeners`, `👑 {{user}} ({{n}} plays)` |
| Discovery / last listened dates (supporter) | | `Artist discovered {{date}}`, `Track last listened {{date}}` |

Layout rule (`UserService.CreateFooter`): items are joined with ` · ` into lines of at most 70 characters (new line when exceeded), every line prefixed `-# `; genres go on the first line when there are more than 2 items, otherwise on the last. Items that return null are skipped.

If the last play is older than 2 hours and the track is not playing, an extra line `Spotify not tracking properly? Check '.outofsync'` is appended (`shared.outOfSyncHint`).

**Not shown in fm:** no author, no timestamp (relative time is in the header), no fields, no album title as link by default (only with RYM on).

---

### 1b. Recent tracks (`/recent [user] [artist]`)

`Builders/PlayBuilders.cs:926` `RecentAsync`, `Services/StringService.cs:26` `TrackToLinkedStringWithTimestamp`.

CV2 paginator, **6 tracks per page** (`ChunkBy(6)`), up to 479 cached plays (non-supporters). Structure of one page:

```
### Recent tracks for [{{user}}](lastfm user url)       <- recent.title; supporter icon suffix
---------------------------------------------------      <- Separator before every entry
**[Track](track url)** by **Artist**
-# <t:UNIX:t> • *Album*                                   <- played in last 20h: time only
---------------------------------------------------
**[Track](track url)** by **Artist**
-# <t:UNIX:f> • *Album*                                   <- older: date + time
---------------------------------------------------
...
-# 1/80 - {{user}} has 12,345 scrobbles                   <- page/pages - recent.userScrobbles
[first][prev][next][last][jump]                           <- non-supporters: [prev][next] only
```

Now-playing entry (when track 0 is playing): the small-text line starts with an animated custom emoji `<a:now_scrobbling:...>` instead of the time. Album part is `*Album*` after ` • ` only when an album exists. Optional images mode: `Section` with the cover as thumbnail.

Code:

```csharp
description.AppendLine($"**{MarkdownLink(Truncate(track.TrackName, 200), track.TrackUrl)}** by **{Sanitize(track.ArtistName)}**");
description.Append("-# ");
... "<t:{dateValue}:{format}>"  // format = "t" if within 20h else "f"
... " • " ... "*" + album + "*"
```

Artist filter adds a line under the page counter: `-# Filtering all plays to artist **[{{artist}}]({{url}})**`.

Empty: orange container, text `No recent tracks found.` (`recent.noResults`); with artist filter `No recent tracks found for this artist.`

---

### 1c. Top artists / albums / tracks

`SlashCommands/TopSlashCommands.cs` (`/top artists|albums|tracks|genres|countries`), `Builders/ArtistBuilders.cs:1455` `TopArtistsAsync`, `AlbumBuilders.cs:1669`, `TrackBuilders.cs:1692`, `Services/StringService.cs:471` `BuildContainerPaginator`, `FMBot.Core/TimePeriodParser.cs`.

Options: `time-period` (autocomplete, free text), `user`, `billboard` (bool), `mode` (embed/image), `size`, `private` (ephemeral), plus `released`/`decade`/`hide-singles` for albums. **Default period: weekly** (all-time when a release filter is used).

**Page layout** (all three):

```
### Top {{period}} artists for {{user}}               <- accent #BA0000
------------------------------------------------      <- Separator
1. **[Artist](url)** - *42 plays*
2. **[Artist](url)** - *37 plays*
...  (10 per page)
------------------------------------------------
-# Page 1/20 - 200 different artists
[first][prev][next][last][jump]
```

Line templates (exact):

```csharp
// artists
$"**{MarkdownLink(artist.ArtistName, artist.ArtistUrl)}** - *{LocalizeCount("shared.plays", artist.UserPlaycount)}*"
// albums
$"**{album.ArtistName}** - **{albumName}** - *{plays}*"        // albumName = MarkdownLink(album, url)
// tracks
$"**{Sanitize(track.ArtistName)}** - **{MarkdownLink(track.TrackName, track.TrackUrl)}** - *{plays}*"
```

Ranking: `{counter}. ` plain Markdown ordered list, counter continues across pages (page 2 starts at `11.`). No medals, no zero-padding. Billboard mode swaps `{n}.` for up/down/new emoji arrows and adds a footer line describing the comparison period.

Titles (`artist.top.title`, `album.topAlbumsTitleSelf`, `track.topTracksTitle`): `Top {{period}} artists|albums|tracks for {{user}}`. Someone else's list: `Top {{period}} albums for {{user}}, requested by {{requester}}` (for artists the `{{user}}` slot itself becomes `{{user}}, requested by {{requester}}`). `{{user}}` is the invoker's name as a link to their Last.fm library page for that period (`/library/artists?from=..&to=..`).

**Period wording.** `PeriodLabel()` returns an adjective that slots into "Top ___ artists" (`shared.period.*`):

| Input accepted (free text) | Label in title | Alt label ("last ___") |
|---|---|---|
| `weekly`/`week`/`w`... (default) | `weekly` | `last week` |
| `monthly`/`month`/`m` | `monthly` | `last month` |
| `quarterly`/`quarter`/`q` | `quarterly` | `last quarter` |
| `half`/`half-yearly`/`h` | `half-yearly` | `last half year` |
| `yearly`/`year`/`y` | `yearly` | `last year` |
| `overall`/`alltime`/`at`/`a` | `overall` | `alltime` |
| `2yearly`/`two-year` | `two-year` (Last.fm has none; fmbot synthesises it) | |
| `1d`..`6d`, `today`, `yesterday`, `24h` (daily periods, only where plays are stored locally) | `24h`, `2-day`..`6-day`, `yesterday`, `day` | `last 2 days` |
| a 4-digit year | `2024` | `year 2024` |
| a month name | `March` (+ year if given: `March 2025`) | `month March` |
| `from:2024-01-01 to:2024-03-01` style custom ranges | description text | |

So titles read `Top weekly artists for Alice`, `Top overall albums for Alice`, `Top 2024 tracks for Alice`. Alt labels are used in sentences ("... in the last month").

Footer (`-# ` small text, one or more lines):

- normal: `Page {{page}}/{{pages}}`
- artists always, albums/tracks when the total differs from the requested amount: `Page {{page}}/{{pages}} - {{count}} different artists` (`1 different artist`)
- album filters: `Filtering to albums released in {{year}}`, `Filtering out singles`
- 25 % random hint on some pages: `View as billboard by adding 'billboard' or 'bb'` (do not copy: filler).

Page sizes (`FMBot.Domain/Constants.cs`): default 10, small 5, large 16 (option `size`). List depth 400 (1000 for large). Guard: if an album page's links would exceed ~2700 chars the links are dropped to keep the 4096 limit.

Pagination UI: five secondary-style icon buttons, no labels: first, previous, next, last, jump-to-page (opens a modal). Components time out after inactivity and are disabled (`ActionOnStop.DisableInput`). A single page shows no buttons. Only the invoker can press; others get `Hey, this button is not for you. At least you tried.` (ephemeral).

Thumbnails: none on text lists. Image mode (`mode: image`) renders a PNG collage instead; skip.

Empty states (orange, text only):

- artists: `Sorry, you or the user you're searching for don't have any top artists in the [selected time period]({{url}}).`
- albums: `Sorry, you or the user you're searching for don't have any top albums in the [selected time period]({{url}}).`
- albums after filter: `No albums played in this time period.`
- too few artists: `Sorry, you or the user you're searching for don't have enough top artists in the selected time period.\n\nPlease try again later or try a different time period.`

Plays-by-period caveat (Last.fm limitation, not relevant to LB): `Showing alltime plays. Periods over two months ago need your full history cached in the bot ...`.

---

### 1d. Artist / album / track info

Commands: `/artist [artist]`, `/album [album]`, `/track [track]` (plus `artistplays`, `albumplays`, `trackplays`, `cover`, `artisttracks`, `artistalbums`, `albumtracks`, `trackdetails`, ... which are drill-downs). Source: `Builders/ArtistBuilders.cs:122`, `AlbumBuilders.cs:105`, `TrackBuilders.cs:118`.

**No argument = currently playing.** Search services (`TrackService.SearchTrack`, same for album/artist) resolve in this order:

1. reply-referenced bot message (text commands only),
2. explicit text; `Artist | Title` (pipe separator) pins both parts, otherwise free text goes to Last.fm search (`artist.search`, `track.search`...); also accepts a Spotify/Apple link; the words `random` and `featured` are special,
3. empty: fetch the user's 1 most recent scrobble (updating their plays first) and use that artist/album/track, whether playing or last played.

If the user has no scrobbles, the "no scrobbles" error (1e) is returned. Not found: ``Track `{{track}}` by `{{artist}}` could not be found, please check your search values and try again.`` or, when only free text was given, `Track could not be found, please check your search values and try again.\n\nYou can also enter the exact value with the | separator. Example: `artist name | track name`.` (orange). Album: same with `Album`. Artist: ``Artist `{{artist}}` could not be found, please check your search values and try again.``

#### Artist card (CV2 container, accent colour from artist image)

```
[Section: thumbnail = artist image (Spotify)]
  ## [Artist](lastfm url)
  **{{disambiguation}}** from **{{location}}** {{flag}}     or   Artist from **{{location}}** {{flag}}
  Born: <t:..:D> {{birthday}}      (person)   /  Started: <t:..:D>   (group)
  Died: <t:..:D>                   /  Stopped: <t:..:D>
  -# {{type}} - {{gender}}                                    (from MusicBrainz)
---
**1,234,567** Last.fm plays by **89,012** listeners
---
**421** plays by **{{user}}** — **12** last month
Discovered <t:..:D> — Last <t:..:D>
**3.4%** of all your plays                                    (only if user plays >= 30)
[play-history graph image (supporter)]
---
-# Rock - Indie rock - Alternative
[📊 Overview] [🎶] [💽]                                       <- interaction buttons (all-time top tracks, albums)
[Spotify] [Apple Music] [Instagram] [Twitter] [TikTok] [Bandcamp]   <- link buttons (max 5, custom emoji, no label)
```

Optional AI description paragraph (`## ...` block with a Separator above); skip.

#### Album card

```
[Section: thumbnail = cover]
  ## [Album](lastfm url)
  Album by [Artist](artist url)          (also "Single by", "Compilation by")
  Released: **2019-05-03**
  -# Label: {{label}}
---
**56,789** Last.fm plays by **12,345** listeners
**72** popularity — featured N times                         (Spotify popularity; optional)
---
**15** plays by **{{user}}** — **3** last month
**1h 12min** listened — **2.1%** of all your plays
**9/12** tracks listened
Discovered <t:..:D> — Last <t:..:D>
---
[Tracks] [Cover]                                              <- Secondary text buttons
```

#### Track card

```
[Section: thumbnail = album cover]
  ## [Track](lastfm url)
  Track by **[Artist](artist url)**
  -# On album {{album}}                (also "On single", "On compilation")
---
`3:45` duration
`C#` key — `124` bpm                    (Spotify audio features, optional)
---
**98,765** Last.fm plays by **54,321** listeners
---
**31** plays by **{{user}}** — **4** last month
**1h 56min** listened — **0.4%** of all your plays
Discovered <t:..:D> — Last <t:..:D>
---
[Preview] [Lyrics] [...]
```

Take-aways for LBz.bot: header = `## linked name`, subtitle = linked artist, 1 stats block global, 1 stats block personal, small-text tags line, buttons at the bottom, thumbnail top right. Plays use bold numbers (`**421** plays by **user**`), Last.fm-global line is `{{plays}} Last.fm plays by {{listeners}}`.

---

### 1e. Login / connect flow and error / empty states

**Login.** Last.fm uses web auth, not a pasted token. `/login` (also the `Connect Last.fm account` button on any command that needs a user) replies ephemerally with a link button to Last.fm's OAuth page. Strings (`login.*`):

- first-time card (`LoginRequired`, accent red): `Welcome to .fmbot. To use .fmbot, a Last.fm account is required.\n\nUse the buttons below to sign up or connect your existing Last.fm account.` then a Separator and buttons `[Sign up]` (link to last.fm/join) and `[Connect Last.fm account]` (secondary).
- already linked: `You have already connected a Last.fm account ([{{username}}]({{url}})). To change the account you've connected to .fmbot, use the buttons below. ...`
- link note: `This link will expire in 6 minutes. Please wait a moment after allowing access...`
- success: `✅ You have been logged in to .fmbot with the username [{{username}}]({{url}})!` then `{{emote}} Fetching Last.fm data for [{{username}}]({{url}})...` while the first import runs.
- failure: `Login expired or failed. Use the button below to try again.\n\nStill having trouble connecting your Last.fm to .fmbot? Feel free to ask for help on our support server.`
- every command carries `[UsernameSetRequired]`; when the invoker has no linked account the login card above replaces the command output (not ephemeral by default).

**Errors / empty states** (`errors.*`):

| Case | Text | Colour |
|---|---|---|
| No scrobbles | `The Last.fm user **{{user}}** has no listening history on [their profile]({{url}}) yet.` + 2 tips + buttons `[Track my music app]` `[Spotify]` (links) | orange |
| No scrobbles (short) | `No scrobbles found.` | orange |
| Last.fm failed | `We tried fetching your data from Last.fm, but they returned an error. Please try again in a bit.` + footer `-# Error code: {{code}}` `-# .fmbot is not affiliated with Last.fm` | orange |
| Private profile | `We couldn't fetch your data, your recent tracks are marked private on Last.fm.\n\nChange this in your [privacy settings](https://www.last.fm/settings/privacy), or authorize .fmbot ...` | orange |
| Session expired | `We couldn't fetch your data, .fmbot got disconnected from your Last.fm account. Please re-authorize with {{loginCommand}} ...` + `[Reconnect Last.fm account]` | orange |
| User not found | `Last.fm didn't return a result. If you're searching for a user who recently changed their username, they should re-run {{loginCommand}}.` | orange |
| Other user not registered | `That user is not registered in .fmbot.` | |
| Rate limited | `Sorry, you're being rate-limited. Please cool down and wait a minute before using commands again.` | orange |
| Not your button | `Hey, this button is not for you. At least you tried.` | ephemeral |
| Missing perms | `The bot is missing the `Embed Links` permission in this channel ...` | |
| DM unsupported | `This command is not supported in DMs.` | |

Pattern worth copying: a single "empty state" card per command with a link to the source page, orange stripe, and when relevant a button that fixes the problem. Pattern not to copy: long disclaimers (`not affiliated with ...` footers).

---

### 1f. Other fmbot behaviour that matters for LBz.bot

- **Target user** (`SettingService.GetUser`): `user` option accepts an @mention, Discord id, or `lfm:username`; default self. "Requested by" wording whenever it is not self.
- **Defer early** (`DeferInBackground`) for anything calling the network; `private` flag -> ephemeral.
- **Accent colour from cover**: dominant colour of the album art as the stripe is the single most recognisable fmbot trait.
- **Separation of content and chrome**: data in normal text, everything meta (page counter, hints, footers, "Previous:") in `-#` subtext.
- **Time displayed with Discord timestamps** (`<t:...>`) so it is local to each viewer.
- **Settings**: `/mode` picks the embed type; `/fmmode`-style footer picker; not needed for v1.

---

## 2. BrainzBot (coopw1/BrainzBot)

Single-purpose discord.js bot, ~4.5k lines, MongoDB. Colour for every embed: `0x353070` (ListenBrainz indigo); errors `#ba0000`; success `#32cd32`; settings explainer `#eb743b`. Embeds are classic `EmbedBuilder`s with buttons.

### 2.1 Commands

| Command | Options | Shows |
|---|---|---|
| `/brainz` (`general/brainz.js`) | `user` | now playing / last track card |
| `/recent` | `user` | last listens, 5 per page, up to 25 |
| `/top artists|albums|tracks` | `user`, `timeperiod`, (`artist` filter for albums/tracks) | paginated top list, 10 per page, 100 entries (1000 when `artist` filter) |
| `/top listeners artists|albums` | `artist`/`album`, `timeperiod` | top listeners of an artist/album across LB (`/1/stats/artist/{mbid}/listeners`), no auth |
| `/big listens` | `user`, `count` (cap 5000) | all listens paged (heavy, needs own token) |
| `/compare` | `compareuser`, `user` | similarity % from top-1000 artists + button listing common artists; no `compareuser` = LB `similar-users` list |
| `/comparelb` | same | leaderboard variant |
| `/chart` | `user`, `timeperiod`, `dimension` 2-5, `skip-missing` | album grid, from LB's own art API `/1/art/grid-stats/{user}/{range}/{dim}/0/1024` (SVG rasterised to PNG and attached) |
| `/art designer-top-5|designer-top-10|...` | `user`, `timeperiod` | LB art-creator images (`/1/art/...`) |
| `/cloud tags` | many | tag word cloud from recent listens |
| `/yim` | `year`, `user`, `image` | LB Year-in-Music images (overview, stats, artists, albums, tracks, playlists), paginated with `attachment://` image |
| `/search song|artist|album` | MB Lucene-style filters (recording, artist, country, release, position, alive, gender, type, lang, tracks...) | MusicBrainz `ws/2` search, one embed per result, paginated |
| `/login [token]` | `token` (36 chars) | token link flow |
| `/settings user username` | | link by username only |
| `/help`, `/info`, `/ping`, `/vote`, `/sponsor` | | meta; `/help` embed "All commands" with one field per category, footer `boop` |

### 2.2 Embed templates

**Now playing** (`brainz.js`), playing:

```
author:      iconURL = invoker avatar, name = "Now playing - {username}"
title:       {track}            url = LB album page https://listenbrainz.org/album/{release_group_mbid}  (fallback: listen origin_url, YouTube thumbnail if youtu.be)
description: By **[{artist}](https://listenbrainz.org/artist/{artist_mbid})** - *{release}*     (no links when MBIDs missing)
thumbnail:   https://coverartarchive.org/release-group/{rg_mbid}/front-250
footer:      {N} total scrobbles
color:       0x353070
components:  [❤️] [💔] love/hate buttons (Success style when active), only if the invoker's own token is present; disabled after 180 s
```

Not playing (last listen): same, author `Last track for {username}`, `embed.setTimestamp(last listen time)`, footer `{N} total scrobbles\nLast scrobble ` (Discord appends the timestamp). No previous-track.

Track metadata comes from `/1/user/{u}/playing-now`, then `/1/metadata/lookup` to resolve MBIDs (fuzzy `includes()` match on artist/track to verify), `/1/user/{u}/listen-count` for the footer, `/1/feedback/...` for love state.

**Recent**: title `Latest tracks for {username}`, 5 listens per page, entry:

```
**[{track}]({origin_url})** by **{artist}** [(MB)](https://musicbrainz.org/recording/{recording_mbid}/)
<t:UNIX:t> • *{release}*
(blank line)
```

Variants: no origin url -> `**track** by **artist**`; no MBID -> `__**track**__  by **artist**` (underlined). Footer from the paginator: `Page 1/5 - {username} has {N} scrobbles`. Hard cap of 25 listens (the LB default count), so "pages" is always at most 5.

**Top lists** (`top.js`): title `Top {searchType} __This Week__ for {user}` (searchType is the API word: `artists`, `releases`, `recordings`), or `Top __Weekly__ artists for {user}`, `Top __All Time__ albums ...`, `Top __Half Yearly__ ...`. Line:

```
1. **[Artist](https://listenbrainz.org/artist/{mbid})** - *42 plays*
1. **[Release](https://musicbrainz.org/release/{mbid} "Artist - Release")** - *42 plays*      (title attribute = hover tooltip)
1. **[Track](https://musicbrainz.org/recording/{mbid} "Track\n  Artist - Release")** - *42 plays*
1. **Name** - *42 plays*                                                                        (no MBID: plain)
```

Footer `Page 1/10` (+ ` • N results for {artist}` for the filter). Paginator = two blue (Primary) buttons labelled `<` and `>` that wrap around (first<->last), time-limited 240 s then disabled; only the invoker can press.

Time ranges offered (the LB stats ranges; ranges are the one thing BrainzBot gets fully right): `this_week`, `week`, `this_month`, `month`, `quarter` (artists only in `listeners`), `half_yearly`, `this_year`, `year`, `all_time`. Default `week`. Top-artists choices exclude `quarter` (omission, not an API limit).

**Search**: one embed per hit, title `Search Result {n}:`; artist card lists `Type / Disambiguation / Begin / End / Area` as plain lines plus a `Tags:` field (top 10, linked to `musicbrainz.org/tag/...`, `N song(s)`); album card `**[Title](https://listenbrainz.org/release-group/{mbid})** by *[Artist](https://listenbrainz.org/artist/{mbid})*` with CAA front-250 thumbnail; recording card `**[Title](musicbrainz.org/recording/{mbid})** by *[Artist](...)*`, `First released: ...`, list of releases linked to MB. Empty: `No results found` (title `Search results`).

### 2.3 Login / token handling

- `/login` with no arg: embed `**[Click here to get your ListenBrainz User token](https://listenbrainz.org/profile/)**\n\nOnce you have copied your token, press the button below`, footer `Press the ? button to learn more!`, buttons `[Continue]` (opens a modal "ListenBrainz User Token", one 36-char short text input) and `[?]` (two embeds: "Creating an account" and `"Do I need to give my token?"` explaining token vs username-only).
- Token is validated at `GET /1/validate-token`; the response gives `user_name`. Success: `✅ You have been logged in to BrainzBot with the username [{name}](https://listenbrainz.org/user/{name}/)!` (green, ephemeral). Failure: `❌ Invalid token. Please try again.` (red, ephemeral).
- Storage: MongoDB `{userID, ListenBrainzToken, ListenBrainzUsername}`, **token in plaintext**. LBz.bot encrypts (Fernet), good.
- **Username-only mode**: `/settings user username:NAME` stores just a name; the bot then calls the public LB API with the bot's own token. All read-only stats work without the user's token. Only love/hate and heavy bulk commands need it.
- Target user resolution: a `user` option overrides the linked account; it is checked with `/1/search/users/` ( `❌ User {x} doesn't exist.` ). No account and no option: `❌ You must link your ListenBrainz account to use this command without specifying a username!\nUse the </login:ID> command to link your ListenBrainz account.` (ephemeral, red, clickable command mention).

### 2.4 Cover art, links

- Cover: `coverartarchive.org/release-group/{rg}/front-250` or `/release/{id}/front-250`, as a thumbnail (right), never as a large image; no full-res link, no fallback if CAA has no art (broken thumbnail).
- Links: artist -> `listenbrainz.org/artist/{mbid}`; album -> `listenbrainz.org/album/{rg_mbid}` (now playing) and `listenbrainz.org/release-group/{mbid}` (search); recordings -> `musicbrainz.org/recording/{mbid}` (LB had no recording page then); user -> `listenbrainz.org/user/{name}/`.
- Ranges and counts come straight from the LB API; no caching, no rate limit handling beyond catching errors.

### 2.5 Weaknesses (candid)

- Embed layout is thin: no previous track, no play counts for the track/artist/album, no genre/tags, no user play count in the NP card, no duration, no release date.
- Naming inconsistent: `By **Artist** - *Release*` (artist first, release after a dash); list titles use API nouns (`Top recordings`, `Top releases`); tracks and albums in lists lack the artist except in a hover tooltip (invisible on mobile).
- `/top albums` uses LB `releases`, not `release-groups`, so editions are split.
- No range-aware wording of totals, no "N different artists" counter, no period shown beyond the title.
- Pagination: two blue labelled buttons, no first/last/jump, wraps around, 4 min timeout, `setTimeout` instead of collector end, state held in process memory (breaks on restart).
- Recent is capped at 25 (no `count`/offset paging). `/big` up to 5000 listens in one go.
- Error handling: many `.catch()` handlers log and then dereference `response.data` anyway; unknown LB 204 (stats not ready) leads to crashes; no "stats not calculated yet" message.
- Rate limiting/UA: hard-coded UA `DiscordBrainzBot/1.0.0 (email)`, `http://` URLs, a shared bot token used for reads.
- Tokens: plaintext in Mongo; `/login token:` slash option puts the token in the command line (use a modal only).
- Fuzzy matching with `includes()` on artist/track names to decide if metadata matches.
- `/help` footer `boop`, "Enjoy!", "Woah!" style copy (LBz.bot rule: no filler).

### 2.6 Worth copying

- **Username-only linking** plus optional token (write features such as love need the token; reads do not). LBz.bot: link by username with token optional. Requirement 7 says token login; keep the modal, but allow `username` without a token for read-only use.
- **Modal for token entry**, validated against `/1/validate-token`, ephemeral reply.
- **LB-native extras**: `/1/stats/{artist|release-group}/{mbid}/listeners` (top listeners), `/1/user/{u}/similar-users`, `/1/art/grid-stats/...` (album grids rendered by LB itself), `/1/art/year-in-music/{year}/{user}`.
- **Love / hate buttons** on the NP card (`/1/feedback/recording-feedback`, scores 1, -1, 0), highlighted in green when active, restricted to the invoker, auto-disabled. Optional later feature.
- **Hover tooltips** via `[text](url "title")`: do not rely on them (not on mobile).
- **Range list**: the exact LB set (`this_week`, `week`, `this_month`, `month`, `quarter`, `half_yearly`, `this_year`, `year`, `all_time`) as slash choices.

---

## 3. Recommended LBz.bot command set and template sheet

### 3.1 Commands

Slash commands only; all per-user ones take the standard options from DESIGN.md (`user` = Discord member, `username` = LB name). Context menu / modals are not required.

| Command | Options | Notes |
|---|---|---|
| `/lb` | `user`, `username` | now playing, else last listen. Also the main alias in docs. |
| `/recent` | `user`, `username` | last listens, 6 per page, paged by offset (`/1/user/{u}/listens?count=&max_ts=`) |
| `/topartists` `/topalbums` `/toptracks` | `range` (choices below), `user`, `username` | 10 per page |
| `/artist` `/album` `/track` | `query` (optional; empty = currently playing / last listen), `user`, `username` | info cards |
| `/login` | none (opens modal) | token modal; `username` option allowed for token-less read-only link |
| `/logout` | none | |
| `/help` | none | one embed, one line per command, no tagline |

Later (not v1): `/compare`, `/chart` (LB grid art), `/listeners` (artist/album), love/hate buttons on `/lb`.

**Range choices** (use LB's own values; title word in brackets):

| Choice label | LB `range` | Title word |
|---|---|---|
| This week | `this_week` | this week |
| Last week | `week` | last week |
| This month | `this_month` | this month |
| Last month | `month` | last month |
| Last quarter | `quarter` | last quarter |
| Last half year | `half_yearly` | last half year |
| This year | `this_year` | this year |
| Last year | `year` | last year |
| All time | `all_time` | all time |

Default: **last week** (`week`), matching fmbot's weekly default and LB's.

Title wording (fmbot slots an adjective into "Top ___ artists"; LB ranges read better as a trailing phrase, so use `Top artists - {range label}` without markdown tricks):

`{Top artists|Top albums|Top tracks} for {user} - {range label}` e.g. `Top artists for alice - last month`.

### 3.2 Shared rules

- Colour: one brand colour for all normal embeds. Suggested `#353070` (LB indigo, BrainzBot) or fmbot-red-equivalent; an optional dominant-colour-from-cover in `/lb` only. Error and empty states `#FFAE42`. Success `#32CD32`. Put the constants in `embeds.py`.
- Names: `embeds.artist_title(artist, title)` -> `Artist - Title`. In lists the artist stays inside the same bold unit, not a separate link: `**[Artist - Title](url)**`. Artist-only items: `**[Artist](url)**`.
- Escape names with a `sanitize()` (backslash-escape `* _ ~ \` > | #` and leading `-`/`1.`); link only when the url is valid, else plain escaped text (the fmbot `MarkdownLink` rule).
- Plays: `42 plays`, `1 play`, `12,345` with separators; in lists `*42 plays*` (italic). No emoji.
- Dates: Discord timestamps `<t:UNIX:R>` for "played ... ago", `<t:UNIX:t>` same day, `<t:UNIX:f>` older, `<t:UNIX:D>` for release dates.
- Footer: short, facts only, parts joined with ` · `. Examples: `12,345 total listens`, `Page 2/40 · 400 artists`.
- Cover: low-res thumbnail via `embed.set_thumbnail`; full-res via a `Cover` link button (see 3.7). All in `embeds.apply_cover`.
- Pagination: buttons `⏮ ◀ ▶ ⏭` (labels as unicode/emoji only; no text), style secondary, invoker-only, `timeout=180`, disabled on timeout, hidden when there is one page. No wrap-around. Page counter in the footer as `Page {i}/{n}`.
- Vocabulary: fmbot says "scrobbles"/"plays"; ListenBrainz says "listens". Recommendation: use **listens** everywhere (`12,345 listens`, `*42 listens*`), never "plays" or "scrobbles". This sheet uses listens (section 1 quotes fmbot's own words).

### 3.3 `/lb`

Classic embed, mirroring fmbot EmbedFull + EmbedMini:

```
author:       name = "{username}"   icon_url = user's Discord avatar   url = https://listenbrainz.org/user/{username}/
title:        {Artist - Title}      url = LB recording page, else MB recording, else LB search
description:  *{Album}*             (only if known; linked to LB album page when release-group MBID known: [Album](https://listenbrainz.org/album/{rg_mbid}/))
              (blank)
              Previous: {Artist - Title}      <- one line, plain text, small via footer-like italics not needed
thumbnail:    cover (thumb)
footer:       Now playing · 12,345 total listens         or     Last listen · 12,345 total listens
timestamp:    listened_at (only when not playing)
color:        brand
buttons:      [Artist] [Album] [Track]   link buttons to listenbrainz.org pages (omit those without MBID)
```

Playing state wording: `author.name` stays the user; the footer first part is `Now playing` or `Last listen`. Concrete text of the last-listen case: footer `Last listen · 12,345 total listens` plus `timestamp` so Discord shows the relative/local time.

Fields: none by default. Optional (user setting later): extra footer items in fmbot order: `Loved`, `{n} artist listens`, `{n} album listens`, `{n} track listens`, `{n} total listens`. User-level artist/album/track listen counts are not in a single LB call; compute from `/1/stats/user/{u}/artists?range=all_time&count=1000` lookups and cache (see section 3.8).

Alternative compact layout (if the owner prefers fmbot "Embed" default): omit the Previous line and buttons; only title, description, thumbnail, footer.

### 3.4 `/recent`

```
title:        Recent listens for {username}      url = https://listenbrainz.org/user/{username}/
description:  6 entries, blank line between:
              **[Artist - Title](url)**
              <t:UNIX:t> · *Album*                       (older than 20 h: <t:UNIX:f>)
              ...
              Currently playing entry first: "**[Artist - Title](url)**\nNow playing · *Album*"
footer:       Page 1/10 · {username} has 12,345 listens
color:        brand
```

Entries without album drop the ` · *Album*` part. Items without any MBID: plain `**Artist - Title**` (no link). Description max 4096; 6 entries is far below that.

### 3.5 `/topartists`, `/topalbums`, `/toptracks`

```
title:        Top artists for {username} - last month      (albums / tracks likewise)
url:          https://listenbrainz.org/user/{username}/stats/?range=month     [verify this URL format]
description:  1. **[Artist](https://listenbrainz.org/artist/{mbid}/)** - *342 listens*
              2. **[Artist - Album](https://listenbrainz.org/album/{rg_mbid}/)** - *120 listens*
              3. **[Artist - Title](https://listenbrainz.org/track/{rec_mbid}/ or MB)** - *88 listens*
              ...  (10 per page; numbering continues across pages)
thumbnail:    none on lists; page 1 only, optional: cover of rank 1 (decide in implementation; fmbot has none)
footer:       Page 1/12 · 117 artists          (count = LB total_artist_count / total_release_group_count / total_recording_count)
color:        brand
```

Rules:

- Rank number is plain `1.`; keep `Markdown` numbered list so Discord aligns it.
- Items without MBID: bold name, no link (BrainzBot did the same). Do not hide them.
- LB returns up to 1000 items; fetch with `count=100` pages (`offset`) lazily: page n asks `offset=(n-1)*10` only if not cached. Showing 10 per page matches fmbot.
- LB stats may return HTTP 204 (not computed yet): embed `No stats for this range yet. ListenBrainz computes statistics periodically; try again later.` (orange).
- Empty range: `No listens for {username} in this range.` (orange)
- Album naming: LB release-group stats give `artist_name` + `release_group_name`: render `Artist - Album`.

### 3.6 `/artist`, `/album`, `/track`

Argument empty => currently playing, else last listen (same source as `/lb`). Argument present => MusicBrainz search (limit 5), top hit used; if several close hits, reply with a `select` menu (stretch goal). Free text for tracks/albums may be `Artist - Title`; split on ` - ` (first occurrence) or `|`, as fmbot allows `artist | title`.

**Artist**

```
title:        {Artist}                  url = https://listenbrainz.org/artist/{mbid}/
description:  {type}, {area} · {begin year}-{end year or present}     (MusicBrainz: "Group, United Kingdom · 1996-present"), then disambiguation if any
fields (inline):
   Listens        {user_artist_listens}                 (the target user's; "0" if none)
   Total listens  {global total_listen_count}           (LB popularity endpoint)
   Listeners      {global total_user_count}
   [Top tags]     tag1 - tag2 - tag3       (MusicBrainz/LB metadata tags, joined with " - " like fmbot genres)
thumbnail:    artist image if available else none (LB has no artist images; skip; do not use album art for artists)
footer:       MBID short? no. Footer: "{username} · all time"
color:        brand
buttons:      [ListenBrainz] [MusicBrainz]  (link buttons); optional [Top tracks] [Top albums] interaction buttons (invoker-only, fmbot's 🎶 / 💽)
```

**Album**

```
title:        {Artist - Album}           url = https://listenbrainz.org/album/{rg_mbid}/
description:  {Album|Single|EP|...} · Released {YYYY-MM-DD}   (first-release-date, MB release group primary type)
              Label? (skip; release-level data)
fields:
   Your listens   {n}
   Total listens  {n}       Listeners {n}
   Tags           genres
thumbnail:    cover from CAA release-group (thumb)
buttons:      [ListenBrainz] [MusicBrainz] [Cover] (Cover = link to full-res image)
```

**Track**

```
title:        {Artist - Title}           url = LB track page if it exists else https://musicbrainz.org/recording/{mbid}
description:  From *{Album}* · {m:ss}                 (duration from MB recording length; "From" only when release known)
fields:
   Your listens   {n}
   Total listens  {n}       Listeners {n}
thumbnail:    cover of the release the listen belonged to (thumb)
buttons:      [Artist] [Album] [MusicBrainz]
```

Use inline fields (3 per row) sparingly: fmbot puts numbers in text lines because CV2 has no fields. In classic embeds, put the "your" numbers on one line (`**421** listens by {username} · **12** last month`) in the description to be compact and to match fmbot's look. Preferred description form for the three info commands:

```
{subtitle line}

**1,234,567** listens by **89,012** listeners          <- global, from LB popularity
**421** listens by **{username}**                        <- user, only when linked / known
-# tags line  -> embed has no subtext; put tags in the footer
```

footer: `{tag1} - {tag2} - {tag3}` (fmbot's genre line), truncated to 100 chars.

### 3.7 Cover art in the embed

fmbot: Section thumbnail (cover on the right) for `/fm`, artist image for `/artist`; no full-res link. LBz.bot choices (all in `embeds.apply_cover`):

- thumbnail = `thumb_url` (CAA `front-250` or 500) on `/lb`, `/album`, `/track`.
- full-res: either `Cover` link button (`full_url`) or make the **title** link to the cover; recommended: a `Cover` link button, since the title link is needed for the LB page.
- no cover: omit the thumbnail; do not use placeholder images.

### 3.8 Login and errors

**`/login`** (modal flow, like BrainzBot, with fmbot wording quality):

1. Reply ephemeral embed:
   - description: `Get your user token on [listenbrainz.org/settings](https://listenbrainz.org/settings/), then press Continue.`
   - buttons: `[Continue]` (primary) → modal "ListenBrainz user token", one input, 36 chars; `[Open settings]` (link)
2. On submit: `GET /1/validate-token`.
   - ok: `Connected as [{username}](https://listenbrainz.org/user/{username}/).` green, ephemeral
   - invalid: `The token is not valid. Check that you copied the full token from your ListenBrainz settings.` orange, ephemeral
3. Already linked: `Connected as [{username}](...). Use the button below to change it.` + `[Change account]`.
4. `/logout`: `Disconnected {username}. The stored token was deleted.`

Read-only username option (stretch): `/login username:NAME` -> `Linked to [NAME](...). Read-only: love and private data need a token.`

**Empty and error states** (all orange `#FFAE42`, single sentence, no disclaimers):

| Case | Text |
|---|---|
| Not linked | `No ListenBrainz account is linked. Use /login, or pass the username option.` |
| Target user not found (404) | `ListenBrainz user {name} was not found.` |
| User has no listens | `{username} has no listens yet. Listens appear after a scrobbler submits them to [ListenBrainz](https://listenbrainz.org/).` |
| Nothing playing and no listens | same as above |
| Stats not ready (204) | `ListenBrainz has not calculated this range yet. Try again later.` |
| Range empty | `No listens for {username} in this range.` |
| Search miss | `No {artist|album|track} found for "{query}".` |
| Rate limited / LB down | `ListenBrainz did not respond. Try again in a moment.` (+ `Error {status}` in footer) |
| Private / token invalid | `The stored token is no longer valid. Run /login again.` |
| Not your button | ephemeral `This button is not for you.` |

### 3.9 Things deliberately not carried over

Genre/Spotify audio features, supporter tiers and promo lines, billboard arrows, random hints, WhoKnows/crowns, AI descriptions, play-history graphs, image-collage modes, per-user embed-type settings. They can come later; none is needed for the DESIGN.md requirement list.

### 3.10 Open points to verify against the live API (for the API research doc)

- LB site URL shapes: `/user/{u}/`, `/artist/{mbid}/`, `/album/{rg_mbid}/`; whether a `/track/{recording_mbid}/` page exists (BrainzBot linked recordings to MusicBrainz, which suggests no). DESIGN.md already says to fall back to MB.
- Popularity endpoints for global counts: `/1/popularity/artist/{mbid}`, `/release-group/{mbid}`, `/recording/{mbid}` (fields `total_listen_count`, `total_user_count`).
- Metadata for tags/type/area: `/1/metadata/artist/`, `/recording/`, `/release_group/` with `inc=tag artist release`.
- User-specific artist/album/track listen counts: no single endpoint; derive from `/1/stats/user/{u}/*?range=all_time&count=1000` (BrainzBot does the same for `compare`).
- 204 responses for stats and the 1000 max count per stats call.
