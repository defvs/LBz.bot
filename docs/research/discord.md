# Discord platform notes for LBz.bot

Researched 2026-11-29. Sources: official docs source (github.com/discord/discord-api-docs, shallow clone in `docs/research/_src/`),
discord.py source (`_src/discord.py`, master = 2.8.0a) and its release notes, PyPI, and a few live measurements.
Labels used below: **[doc]** = stated in official Discord docs, **[src]** = read in discord.py source/docs or verified by running 2.7.1,
**[measured]** = I ran it, **[staff]** = said by a Discord employee in a GitHub issue, **[inferred]** = my reasoning / community reports,
**not verified on a real client** (I cannot run Discord here).

Versions: discord.py **2.7.1** (released 2026-03-03) is the current PyPI release; 2.7.0 was 2026-02-27; `pyproject.toml` already pins `>=2.7.1,<3`.
Python `>=3.8` declared (fine for 3.13). User-install decorators exist since **2.4**; Components V2 + `ui.Label` modals since 2.6; the 2.6 changelog
says "Fix context install decorators to explicitly restrict commands" (see section 3, this matters).

---

## 1. Cover art: low-res in the embed, full-res on click

### 1.1 What is documented

- Embed `thumbnail` and `image` take `url` (http(s) or `attachment://name`). Discord fills in `proxy_url`, `width`, `height`; apps cannot set those. **[doc]**
  (`developers/resources/message.mdx`, Embed Image Structure; Create Message notes)
- Embed limits and the one-embed-per-URL dedupe are in section 2. **[doc]**
- Discord fetches external images itself through an image proxy that "fetches images on behalf of users and resizes them to reduce bandwidth"; it exists so
  that linking an image does not leak the viewer's IP to the image host. **[doc-ish]** Discord engineering blog, "How Discord resizes 150 million images every day".
  The blog gives no format list, size limit or cache lifetime.
- Link-preview docs (pages, not embed images, but probably the same unfurler): at most **5 redirects**, **50 MB**, whole fetch incl. measuring images within
  **10 s**; image formats png/gif/jpg/jpeg/webp/avif; provide width/height or Discord fetches the image to measure it. **[doc]** `developers/link-previews/overview.mdx`
- Docs say nothing about: what size the client draws a thumbnail, what the click-to-enlarge viewer loads, source-size limit, redirect handling or timeout for
  `embed.image`/`embed.thumbnail` URLs. Searching the docs repo for "images-ext", "media proxy", "thumbnail click" finds nothing relevant
  (only `mp:` assets for rich presence and `media.discordapp.net` CDN paths).

### 1.2 Evidence from issues (not docs)

- Discord staff in discord-api-docs issue #6694 ("Image embeds not always showing"): "A quick scan of the code indicates that we'd timeout after **5 seconds**";
  slow origin servers (WordPress sites) intermittently produced embeds with no image, while attachments/fast CDNs always worked. **[staff]**
- Issue #8072 (closed, fixed by staff): the first time an uncached external image URL is used, Discord proxies and caches it; the message can arrive before
  that finishes. Embeds show the image when ready; reuse is instant. **[staff]** (Media Gallery components had a bug here; embeds were reported fine.)
- Community/support threads (support.discord.com "Saving image previews results in downscaled resolution and lower quality", "Lowered image display
  resolution in browser"): users describe **three** versions of an image: the in-chat preview (smallest), the enlarged preview opened by clicking (intermediate,
  proxy-downscaled), and **"Open original"** which gives the full-resolution file. **[inferred]** (user reports about attachments/links; those threads returned
  403 to my fetch, so I only have the search-engine summaries). I assume embed images follow the same pattern because they use the same proxy.

### 1.3 Measured: what CAA gives us

Test: release-group `b1392450-e666-3926-a536-22c65f834433` (OK Computer), `https://coverartarchive.org/release-group/<mbid>/front[-N]`: **[measured]**

| URL suffix | final content | bytes | time (from the dev VM) |
|---|---|---|---|
| `front` | image/png (original upload) | **13,884,497** | 3.9 s |
| `front-250` | image/jpeg | 41,268 | 1.4 s |
| `front-500` | image/jpeg | 85,302 | 1.5 s |
| `front-1200` | image/jpeg | 268,304 | 1.9 s |

Each CAA URL does **2 redirects** (307 coverartarchive.org -> archive.org/download/... -> `dnNNNNNN.ca.archive.org/...`; the last host changes per item).
If LB gives `caa_id` + `caa_release_mbid`, `https://archive.org/download/mbid-<rel>/mbid-<rel>-<caa_id>_thumb1200.jpg` is **1 redirect** (also measured OK).
CAA only generates 250, 500, 1200 thumbnails (plus the original). A missing thumb is a 404, so fall back down the sizes.
Whether Discord's proxy follows these redirects is not documented; widely used bots embed `coverartarchive.org` URLs directly, so I expect it works
**[inferred]**, but this should be part of the owner's 2-minute test (below).

### 1.4 What the client does (inferred, verify on the owner's PC)

- `thumbnail`: small square slot at the top right of the embed, drawn at roughly 80x80 CSS px regardless of source size. `image`: large image below the
  text, up to roughly 400 px wide. **[inferred]** from experience; not in the docs.
- Clicking either opens the in-app media viewer (lightbox) showing the proxied copy. The proxy serves a resized copy (the blog says it resizes), so the
  viewer's sharpness is bounded by the source URL we gave: a 250 px source will be upscaled/blurry in the viewer; a 1200 px source will look fine.
  "Open in Browser"/"Open original" in the viewer links to the source `url` (not the proxy URL). **[inferred]**
- Consequence: the "low res in the embed" part is free (the thumbnail slot is tiny anyway); the "full-res on click" part is decided by which URL we put in
  `thumbnail.url`. We do **not** need to send a tiny image to get a small display.

### 1.5 Options

| # | Option | Embed shows | Click shows | Risks |
|---|---|---|---|---|
| A | `thumbnail = front-250` only | fine | 250 px upscaled, blurry | fails requirement 6 |
| B | `thumbnail = front-250` + masked link `[Cover](.../front)` | fine | thumbnail click: 250 px; the "Cover" link: original in browser | two places to click, easy to miss; link text is UI clutter |
| C | `thumbnail = front` (original) | fine | full original | **13.9 MB** + 2 redirects + ~4 s here vs the staff-reported ~5 s fetch timeout: image intermittently missing; no 50 MB guarantee for images; originals can be TIFF/huge. Do not do this |
| D | `thumbnail = front-1200` (JPEG, ~0.1-0.4 MB) | fine (drawn small) | 1200 px, sharp; "Open original" = the 1200 JPEG | still not the true original, but 1200 px is more than any viewer shows; reliable fetch |
| E | `embed.image = front-1200` instead of thumbnail | large (~400 px wide) | 1200 px | makes every embed tall; only sensible for single-item embeds (`/lb`, an album page) |
| F | D + title or author line links to the release-group page on LB; optional `[Cover](front)` only when we have the original URL | | | adds the true original one click away |

### 1.6 Recommendation

**Option D**: `embeds.apply_cover()` puts `front-1200` (fallback chain 1200 -> 500 -> 250) in `embed.set_thumbnail(url=...)`. It is small in the embed
because that is how the thumbnail slot renders, sharp in the viewer because the source is 1200 px, and fast/reliable for Discord's proxy to fetch (~270 KB,
JPEG). Keep `CoverArt(thumb_url, full_url)` but define `thumb_url` = the 1200 thumb (or the 500 one if 1200 is 404) and keep `full_url` = `.../front` for an
optional link. Use `embed.image` (E) only for single-entity detail embeds if the owner wants a big picture. Never send the original (C).
Do not send `attachment://` uploads: they would require downloading the art in the bot and re-uploading each time, and the 1200 px URL is enough.

Prefer the direct `archive.org/download/...thumb1200.jpg` URL when `caa_id`/`caa_release_mbid` are known (one redirect instead of two). Lists can show
only one thumbnail per embed (the top item). Several embeds in one message are possible (max 10) but embeds with the same `url` are merged/deduplicated
**[doc]**: "If a message contains multiple embeds with the same URL, only the first is shown" - so do not set the same `embed.url` on several embeds.

**Owner test (2 min, on their PC):** a dev-only command (or webhook) posts three embeds with the same text and `thumbnail` = `front-250`, `front-1200`, and
`front` of one big cover (OK Computer above). Click each thumbnail and note (1) sharpness in the viewer, (2) where "Open in Browser" goes, (3) whether the
originals show up at all. This settles 1.4 and 1.3's redirect question; if "viewer shows the proxied 1200 but the original link goes to the 1200 file", D is
confirmed.

---

## 2. Embed limits and markdown

### 2.1 Limits **[doc]** (`resources/message.mdx` "Embed Limits"; discord.py `len(embed)` matches the 6000 rule **[src]**)

| Item | Limit |
|---|---|
| title | 256 chars |
| description | 4096 chars |
| fields | 25 |
| field.name | 256 chars |
| field.value | 1024 chars |
| footer.text | 2048 chars |
| author.name | 256 chars |
| sum of title + description + field names + field values + footer.text + author.name over **all embeds of the message** | 6000 chars |
| embeds per message / interaction response | 10 |
| message `content` | 2000 chars (not in the embed table; known limit) |

Measured after trimming leading/trailing whitespace. Exceeding any limit returns 400 `Bad Request` (nothing is truncated for you). `url`, `author.url`,
`icon_url` must be http(s) (or `attachment://` for images/icons). A max URL length for embed URLs is not documented (Components say 2048 for media URLs).
`timestamp` is ISO8601. `color` is an int; discord.py `Embed(colour=...)`.

Other component limits relevant to views **[doc]** (`components/reference.mdx`): button label 80 chars; select menu max 25 options, option label/value/description
100 chars; 5 buttons per action row, 5 rows; modal title 45 chars; modal has 1-5 components; TextInput min/max_length up to 4000; `custom_id` 100 chars.
Command side: choices max 25 (name <=100, string value <=100), option/subcommand count 25, name 1-32 chars lowercase, description 1-100, whole command <=8000
chars combined, 100 global slash commands. **[doc]** (`interactions/application-commands.mdx`)

### 2.2 Markdown in embeds

Official docs only list the message-formatting syntaxes (mentions, timestamps `<t:...>`, slash-command mentions `</name:id>`) in `reference.mdx#message-formatting`
and do **not** say which embed parts render markdown. The table below is community knowledge (Pycord guide, discord.py discussion #8451, support threads) plus
long-standing behaviour; treat as **[inferred]** and check on the owner's PC.

| Place | Markdown / masked links `[text](url)` |
|---|---|
| `description` | yes (bold, italics, code, quotes, lists, masked links, mentions render but never ping inside embeds) |
| `field.value` | yes (same as description) |
| `field.name` | bold-styled already; masked links are not reliable; keep plain text |
| `title` | plain text; the whole title becomes a link if `embed.url` is set. No markdown |
| `author.name` | plain text; becomes a link if `author.url` is set |
| `footer.text` | **no markdown at all** (not even bold or links) - confirmed by the Pycord guide ("do not support markdown at all"); footer cannot hold a link |
| message `content` of a bot message | masked links do not render in plain bot messages, but do in embeds, webhooks and interaction responses (discord.py discussion #8451) |

Caveats: a 2023 support-community post reported masked links in embeds breaking for some servers during a rollout ("markdown links rolled out to 5% of
servers") **[inferred, secondhand]**; I found no 2026 evidence of breakage. Timestamps `<t:UNIX:R>` render in description and field values. Raw URLs in an
embed are clickable but ugly; use masked links for every LB/MB link as DESIGN.md requires. Escape `[`, `]`, `*`, `_`, `` ` ``, `~`, `|`, `>` in artist/track names
(discord.py: `discord.utils.escape_markdown`) and `)` inside URLs (percent-encode as `%29`) so that names do not break links.

---

## 3. User-installable apps

### 3.1 Concepts **[doc]** (`resources/application.mdx`, `interactions/application-commands.mdx` "Contexts")

- **Installation context** (`integration_types`): `GUILD_INSTALL`=0 (installed in a server by someone with Manage Server), `USER_INSTALL`=1 (installed to a user
  account; visible only to that user everywhere: servers, DMs, group DMs). New apps default to guild install only.
- **Interaction context** (`contexts`): `GUILD`=0, `BOT_DM`=1 (DM with the app's bot), `PRIVATE_CHANNEL`=2 (group DMs and DMs with other users).
  `PRIVATE_CHANNEL` is only meaningful when `USER_INSTALL` is among the command's `integration_types`.
- A command's `integration_types` must be a subset of what the app supports in the portal, and **both fields exist only on globally-scoped commands**
  (guild-synced commands ignore them). If you enable user install after commands were synced, re-sync.
- Default when unset on a command: integration_types = the app's configured contexts; contexts = all `[0,1,2]`.
- User-installed apps "are forced to respect the user's permissions in the surface where the app is being used" (e.g. no public reply where the user cannot
  send messages).

### 3.2 Declaring it in discord.py (>= 2.4, we have 2.7.1) **[src]**, verified by running 2.7.1

Decorators (all in `discord.app_commands`, "not a check, verified server side", "do nothing in subcommands" - set them on the top-level command/group):

```python
from discord import app_commands
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
# or @app_commands.guild_install / @app_commands.user_install / @app_commands.guild_only / dm_only / private_channel_only
```

Tree/bot-wide defaults (best for LBz.bot: every command works everywhere, no per-command decorator):

```python
bot = commands.Bot(
    command_prefix=commands.when_mentioned,       # no message-content warning with when_mentioned
    intents=discord.Intents.none(),
    allowed_installs=app_commands.AppInstallationType(guild=True, user=True),
    allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=True, private_channel=True),
)
# plain discord.Client + CommandTree: pass the same two kwargs to app_commands.CommandTree(client, ...)
```

`commands.Bot` accepts `allowed_contexts`/`allowed_installs` (since 2.4). Per-command decorators override the tree default per field.

**Gotchas verified by running 2.7.1 (`Command.to_dict`)**:
- Tree default (nothing set): command payload has `integration_types: None, contexts: None` -> Discord applies the app's portal defaults.
- `@user_install` alone on a default tree -> `integration_types=[1]` (**user only, no longer guild**). `@guild_install` alone -> `[0]`. To be both, set both
  (or use the tree default). This is the 2.6 "explicitly restrict" change.
- With the tree default set to all contexts, `@guild_only` alone does **not** restrict: it still emitted `contexts=[0,1,2]` because the tree's explicit True
  values win in the merge. Use `@allowed_contexts(guilds=True, dms=False, private_channels=False)` to restrict when the tree default is explicit.
- `Interaction.context` / `.is_user_integration()` / `.is_guild_integration()` exist (2.4+); `interaction.extras`, `interaction.filesize_limit` (2.6).

### 3.3 What is different for user installs

- **Docs:** `member` is sent only in guilds; in a user-install-only context in a guild the bot is not a member. discord.py then gives `interaction.user` as
  `User` (not `Member`) in DMs; in a guild where the app is user-installed only, `interaction.guild` can be `None` (guild is not cached since the bot is not
  in it; `interaction.guild_id` is still set) and `interaction.channel` is a partial object. Never call `interaction.guild.*` or `channel.send` or
  `message.edit` through the channel: the bot has no access. Respond only through the interaction (`response`, `followup`, `edit_original_response`).
  **[src+inferred]** (`authorizing_integration_owners` tells you which installs apply; `is_guild_integration()` is False if the bot is not in the guild.)
- **Followups:** max **5 followup messages** per interaction when the app is not installed in that server (only `USER_INSTALL` in
  `authorizing_integration_owners`). **[doc]** -> paginate by editing one message, never by sending new followups.
- **Ephemeral / public rules:** new permission **Use External Apps** (`1 << 50`), on by default in servers: "Allows user-installed apps to send public
  responses. When disabled, users will still be allowed to use their apps but the responses will be ephemeral. This only applies to apps not also installed
  to the server." **[doc]** `topics/permissions.mdx`. So a public reply in a server can silently come back ephemeral; design so that is fine (no
  "check the channel" assumptions). Public replies also need the user to be able to send messages there.
- `app_permissions` in (G)DMs with other users = Attach Files | Embed Links | Mention Everyone (+ Use External Emojis in the bot DM). **[doc]** So embeds work
  in DMs/GDMs. For a server channel where the bot is absent the field reflects the user-side permissions; whether Embed Links of the *user* decides if
  embeds show there is **not documented [inferred: it likely does]**. Ask the owner to test an external-app embed in a server where the bot is not installed.
- **Large servers / external-app limits:** I found nothing in the official docs beyond the Use External Apps permission and the 5-followup cap. I could not
  confirm any member-count threshold. Say "not documented" rather than assuming.
- **Member options** (`discord.Member` annotation) raise `TransformerError` when the resolved user has no member data (DMs, user-installed in a server without
  the bot, user not in the guild) **[src]** (`MemberTransformer` raises unless `isinstance(value, Member)`). Annotate the option as `discord.User` (or
  `discord.Member | discord.User`): in guilds you still get a `Member` object when member data is resolved, elsewhere a `User`.
- Select/button/modal interactions from a user-installed message come with fresh interaction tokens, so editing works; the channel-based `Message.edit` does not.
- Interaction tokens: valid 15 min **[doc]**; discord.py `interaction.expires_at` / `is_expired()`.

### 3.4 Developer Portal setup **[doc]** (`tutorials/developing-a-user-installable-app.mdx`, `resources/application.mdx`)

1. discord.com/developers/applications -> New Application -> note Application ID. Bot page: Reset Token (copy once, goes to `DISCORD_TOKEN`). Leave all three
   Privileged Gateway Intents **off**. Keep "Public Bot" on if other people are to add it to servers.
2. **Installation** page -> *Installation Contexts*: tick both **Guild Install** and **User Install** -> Save.
3. *Install Link*: "Discord Provided Link" (the default). Then *Default Install Settings*:
   - User Install: scope `applications.commands`
   - Guild Install: scopes `applications.commands` and `bot`; permissions: **Embed Links** (see section 5)
   (Discord Provided Links are limited to the `bot` and `applications.commands` scopes.)
4. Install to a test server ("Add to server") and to the owner's account ("Add to my apps") using the same link
   `https://discord.com/oauth2/authorize?client_id=APP_ID`.
5. After enabling user install, re-run `tree.sync()` (global) so commands carry `integration_types=[0,1]`.
6. Explicit URLs if needed (`integration_type` param, **[doc]** `topics/oauth2.mdx`): user install
   `https://discord.com/oauth2/authorize?client_id=APP_ID&scope=applications.commands&integration_type=1`,
   guild install `https://discord.com/oauth2/authorize?client_id=APP_ID&scope=bot+applications.commands&permissions=16384&integration_type=0`.
   If you pass `scope`/`integration_type`, the portal defaults are overridden.

---

## 4. discord.py 2.x specifics

### 4.1 Response timing, defer, followups **[doc + src]**

- Initial response within **3 s** or the token is invalidated ("Unknown interaction", HTTP 404 / code 10062); the token then lives **15 min**.
- `await interaction.response.defer(ephemeral=True, thinking=True)` for slash commands: shows "LBz.bot is thinking..."; the ephemeral flag you choose here is
  **fixed for the first followup/edit**: "the ephemeral flag will be ignored, and the value you provided in the initial defer response will be preserved"
  **[doc]**. After defer, the first `interaction.followup.send(...)` (or `edit_original_response`) fills the thinking message. Later followups can choose
  their own `ephemeral=`.
- `defer()` is only valid for application commands, components and modal submits; **not for autocomplete**. For components, `defer()` without `thinking`
  acknowledges silently (no loading text) and you then `edit_original_response`.
- `InteractionResponded` is raised if you respond twice; check `interaction.response.is_done()` in error handlers.
- Policy for LBz.bot: defer with `thinking=True` immediately in any command that calls LB/MB/CAA (cheap, avoids the 3 s race); `ephemeral=True` for errors and
  account commands, public for the data commands.

### 4.2 Modal for the LB token **[src]**

```python
class TokenModal(discord.ui.Modal, title="ListenBrainz token"):          # title <= 45 chars
    token = discord.ui.Label(
        text="User token",
        description="From listenbrainz.org/settings",
        component=discord.ui.TextInput(min_length=36, max_length=36, required=True),
    )
    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)   # within 3 s, then validate over HTTP
        value = self.token.component.value
        ...
        await interaction.followup.send(embed=ok_embed)                   # ephemeral
    async def on_error(self, interaction, error): ...

@app_commands.command()
async def login(self, interaction):
    await interaction.response.send_modal(TokenModal())                   # must be the FIRST response
```

- `send_modal` must be the first and only response to the slash command interaction (cannot defer first, cannot open a modal from a modal submit, cannot be
  sent as a followup). So do any DB lookup quickly (or none) before it, within 3 s.
- The submit is a new interaction with its own 3 s window: `defer(ephemeral=True)` first, then call `/1/validate-token`, then followup. Reply is ephemeral so
  nothing about the token is shown; never log `value`.
- `ui.Label(text=, description=, component=)` is the current form (2.6+; the Discord docs now recommend Label over Action Row for modals). The old
  `TextInput(label="...")` as a class attribute still works without a construction warning in 2.7.1 (verified); only reading `.label` warns. Use Label.
- Modal `timeout` (seconds, default None) only controls how long discord.py keeps the modal object listening; the submit carries its own fresh token.
- TextInput max_length is up to 4000; LB tokens are UUIDs (36 chars incl. dashes): use `min_length=max_length=36`, strip whitespace before checking.
- Modals work from slash commands in all contexts (guild, bot DM, private channel) **[inferred]**; confirm in the owner's test of a user install.

### 4.3 Autocomplete **[doc + src]**

- Interaction type 4 (`APPLICATION_COMMAND_AUTOCOMPLETE`); must answer within **3 s**, **cannot defer**, returns at most **25** choices
  (name <=100, string value <=100). `Interaction.response.autocomplete(choices)` / decorator `@cmd.autocomplete("param")` returning `list[Choice]`.
  Only valid for string/integer/number options, not together with fixed `choices`. The user may submit a value that is not one of the choices.
- Partial data: other options may be missing; the focused one is the `current` string argument.
- Client-side validation only; re-validate on the real command run.
- For slow upstreams (MB search ~1 req/s, LB): do not call the network on every keystroke. Options, cheapest first: (1) local data only (known time ranges, the
  invoker's recent artists from our own cache/DB); (2) a short TTL cache keyed by (lowercased current text); (3) `asyncio.wait_for(search(), 2.0)` and on
  timeout return `[]` (or the stale cached list), never let the 3 s elapse; (4) require `len(current) >= 3` before any network call; (5) share the MB 1 req/s
  limiter, autocomplete must not starve real commands (use lower priority or skip when the limiter queue is non-empty). An exception in autocomplete shows
  nothing in the UI and goes to `tree.on_error`.
- Ranges (week/month/year/all_time...) are a fixed small set: use `@app_commands.choices` (<= 25) instead of autocomplete.

### 4.4 Buttons / selects / pagination **[src + doc]**

- `discord.ui.View(timeout=180.0)` default; timeout resets on every interaction. `timeout=None` + every item has a `custom_id` + `bot.add_view(...)` in
  `setup_hook` = persistent (survives restarts). Pagination for ephemeral or per-invoker results should be **non-persistent**: after a restart the buttons
  just say "interaction failed", which is acceptable. `view.is_persistent()` checks this.
- Restrict to the invoker: override `async def interaction_check(self, interaction)` -> `interaction.user.id == self.owner_id`; otherwise reply
  ephemerally "Not your list" and return False. (Public messages can be clicked by anyone in the channel.)
- Edit in place: `await interaction.response.edit_message(embed=e, view=self)` for fast updates; if the page needs a network call, `await
  interaction.response.defer()` (silent) then `await interaction.edit_original_response(embed=e, view=self)` (for a component interaction, `@original` is the
  message the component is on).
- Disable on timeout: in the view keep the latest interaction (or `InteractionMessage` from `await interaction.original_response()`); in `on_timeout`:
  `for c in self.children: c.disabled = True; await self.message.edit(view=self)` wrapped in `try/except discord.HTTPException`. It works while an interaction
  token (15 min) is valid; the initial token expires 15 min after the *command*, so keep `timeout` well under 15 min (e.g. 180-300 s) or edit via the
  newest component interaction. Never edit through the channel (bot may not be in the guild; user installs).
- Select menus: `discord.ui.select` decorator / `ui.Select(options=[SelectOption(label,value,description)])`, up to 25 options, `max_values` up to 25. Use
  one for "range" or "result picker" in search; value must be <=100 chars (store an index or MBID, not full names).
- Limits: 5 buttons per row, 5 rows (discord.py layouts these automatically via `row=`); 25 items per View.
- `View.on_error(interaction, error, item)` handles exceptions inside item callbacks; the tree's `on_error` does **not** see them. `Modal.on_error` likewise.
- Components V2 (`ui.LayoutView`, since 2.6) is a different message mode that disables `content`/`embeds`; LBz.bot uses embeds, so use classic `View`.

### 4.5 Command sync **[doc + src]**

- `await bot.tree.sync()` = one **bulk-overwrite** PUT of all global commands (counts only commands that don't already exist against the daily limit).
  `await bot.tree.sync(guild=discord.Object(id=...))` = guild scope. **There is a documented limit of 200 application command creates per day per guild**;
  total 100 global chat-input commands. Edits to existing commands do not count as creates.
- Guild commands update **instantly** and are for testing; the docs no longer state a propagation delay for global commands (older folklore said up to 1 h;
  in practice it is quick but not guaranteed, say "minutes").
- When to sync: only when command definitions changed, not on every start. A docker restart loop that syncs every time can hit rate limits. Cheap approach: in
  `setup_hook`, build the payload with `[c.to_dict(bot.tree) for c in bot.tree.get_commands()]`, hash it, compare with a hash in the sqlite db, sync only if
  different. Or sync from an explicit CLI flag/command (`python -m lbzbot --sync`); the bot has no message commands, so no `!sync`.
- Dev guild (`LBZBOT_DEV_GUILD_ID`): `bot.tree.copy_global_to(guild=g)` then `sync(guild=g)` gives instant updates but **the same commands then appear twice**
  in that guild (guild copy + global one) and the guild copy ignores `integration_types/contexts`. For a clean dev experience sync **only** to the dev guild
  while developing, or accept duplicates; do not sync guild copies in production.
- `CommandTree.sync` raises `CommandSyncFailure` (400, bad payload: name/description/choice limits), `Forbidden` (missing `applications.commands`),
  `HTTPException`. Check payload sizes in a test: build the tree and call `to_dict` for every command, assert name regex `^[-_\w]{1,32}$` lowercase, descriptions
  <=100, choices <=25.
- Use `discord.app_commands.Group`/`GroupCog` for `/top ...` style grouping; subcommands do not carry installation/context settings (set on the group).
  Nested groups are max 2 deep.

### 4.6 Option types

- Slash options map from annotations: `discord.User`, `discord.Member` (guild-only data, see 3.3), `discord.Role`, channels, `str`, `int`, `float`, `bool`,
  `discord.Attachment`, `app_commands.Range[int, 1, 25]`, `Literal[...]`/`Choice[str]`/`@app_commands.choices(...)` (<=25), `Enum` (<=25 members).
  `@app_commands.describe(...)` per parameter (<=100 chars); `@app_commands.rename(...)` for names. Command and option names must be lowercase.
- 2.7 adds an `app_commands.Timestamp` transformer ("@time" markdown) - not needed.
- Choices are static (set at sync): changing them needs a re-sync. Dynamic lists -> autocomplete.

### 4.7 Error handling **[src]**

```python
class LBzTree(app_commands.CommandTree):
    async def on_error(self, interaction, error):  # or @bot.tree.error
        err = getattr(error, "original", error)    # CommandInvokeError wraps the real exception in .original
        embed = embeds.error(...)                   # friendly, no stack traces, no tokens
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)
```

- Default `CommandTree.on_error` only logs. Hooks: `Command.error`, `Cog.cog_app_command_error` (receives the interaction and error), `tree.error`/subclass.
  Order **[src]** (`Command._invoke_error_handlers`, `CommandTree._dispatch_error`): command's own `on_error`, parent group(s), the cog's
  `cog_app_command_error`, then **always** `tree.on_error` (the default implementation just skips logging if a more specific handler exists; an overridden
  one runs every time, so it must not double-reply).
- Exception classes to special-case: `CommandInvokeError` (`.original`), `TransformerError`, `CheckFailure` family (`MissingPermissions`, `NoPrivateMessage`,
  `CommandOnCooldown`), `CommandNotFound`, `CommandSignatureMismatch` (stale synced command: re-sync). Also `discord.NotFound` (10062: >3 s, nothing you can
  reply to - just log) and `discord.HTTPException`.
- Autocomplete, view item callbacks and modal submits have separate paths (see 4.3, 4.4).
- Wrap upstream failures (`LBError`, MB 503, CAA 404) into your own exceptions and map them to one error embed; log the traceback once.

---

## 5. Gateway intents, permissions, invite

- **No privileged intent is needed.** Slash/component/modal/autocomplete interactions arrive as `INTERACTION_CREATE`, which is not tied to any intent. **[doc]**
  Message Content, Server Members and Presence are the privileged ones (`events/gateway.mdx`); do not enable them in the portal.
- discord.py: `intents=discord.Intents.none()` works for a slash-only bot **[src]** (`Intents.default()` = everything except members, presences,
  message_content, which is also fine but opens more event traffic). The `guilds` intent docs say "highly advisable to leave enabled": it is what populates
  `bot.guilds`, `interaction.guild` and the channel cache. LBz.bot does not read them, but `Intents(guilds=True)` is the safe minimal choice if any code ever
  uses `interaction.guild`/`interaction.channel`. With `commands.Bot` and a non-mention prefix, discord.py logs a message-content warning; use
  `command_prefix=commands.when_mentioned` (no warning) or `discord.Client` + `CommandTree`.
- `Intents.members` would also be needed to see `discord.Member` details of arbitrary users; we do not need it (resolved option data is in the interaction).
- **Scopes:** `bot` + `applications.commands` for guild install (the `bot` scope already includes `applications.commands`), `applications.commands` alone for
  user install. **[doc]**
- **Permissions:** slash replies use the interaction webhook, so Send Messages is not needed for them. Request **Embed Links** (`1 << 14` = `16384`). Docs:
  EMBED_LINKS = "links sent by users with this permission will be auto-embedded"; whether a rich embed from an interaction response needs it is not stated
  **[inferred]**, so request it (harmless). Add **Use External Emojis** only if emojis from other servers are used (not planned). Permissions integer: `16384`.
- Guild invite: `https://discord.com/oauth2/authorize?client_id=APP_ID&scope=bot+applications.commands&permissions=16384&integration_type=0`.

---

## 6. Gotchas for the dev agent (<= 15)

1. **3 s rule.** Defer (`thinking=True`) first in any command that does network I/O; `ephemeral` chosen at defer time is final for the first reply. `send_modal`
   must be the very first response; autocomplete cannot defer.
2. **Never put the full-size CAA `front` URL in an embed** (13.9 MB for a famous album, ~4 s, 2 redirects vs a ~5 s proxy fetch timeout). Use `front-1200`
   (fallback 500, 250). Keep `url` values on one host-shape per embed so Discord's proxy cache stays hot.
3. **Embeds with the same `url` are collapsed to the first** - leave `embed.url` unset or unique per embed.
4. **Footer has no markdown**; title/author are plain text (link only through `url`); descriptions and field values render masked links. Escape names with
   `discord.utils.escape_markdown`, percent-encode `)` in URLs, and truncate to limits yourself (400 on overflow, nothing truncates for you; check `len(embed) <= 6000`).
5. **Never use `discord.Member` as an option type**; use `discord.User` (or `Member | User`). Member data does not exist in DMs / user installs.
6. **User installs have no guild access**: no `interaction.guild`, no channel sends/edits, no fetching messages. Only `response`/`followup`/`edit_original_response`.
   Max 5 followups; public replies can become ephemeral (Use External Apps off).
7. **Install-decorator trap (2.6+):** `@user_install` alone removes guild install; `@guild_only` does not restrict when the tree default has explicit True
   contexts. Set `allowed_installs`/`allowed_contexts` once on the Bot and avoid per-command decorators except where truly needed.
8. **Sync discipline:** sync globally only when definitions changed (hash), never in a restart loop (200 creates/day/guild). Dev-guild copies duplicate
   the commands and ignore install/context settings. Enable user install in the portal **before** the sync that carries `integration_types=[0,1]`.
9. **Autocomplete budget:** <= 25 choices, 3 s, no defer; wrap upstream calls in `asyncio.wait_for(..., 2.0)` and return `[]` on timeout; cache; do not hit MB
   per keystroke. Use static `choices` for the time ranges.
10. **Pagination view hygiene:** `interaction_check` for the invoker, non-persistent views with `timeout` <= ~300 s, edit via the interaction (not the channel),
    wrap `on_timeout` edits in try/except, keep button/option `custom_id` and values <= 100 chars.
11. **Errors:** override `tree.on_error`; unwrap `CommandInvokeError.original`; check `response.is_done()` before replying; View/Modal errors need their own
    `on_error`; the default only logs, the user would see "The application did not respond".
12. **Secrets:** the LB token modal value and the Fernet key never go to logs or exceptions (`on_submit` locals show up in tracebacks logged by discord.py
    if you re-raise the raw exception: catch, redact, and log only the status).
13. **Allowed mentions:** names from LB may contain `@everyone`-like text; send with `allowed_mentions=discord.AllowedMentions.none()` (set on the Bot as the
    default) even though embed text does not ping.
14. **Rate limits:** discord.py handles Discord's per-route limits and global 50 req/s itself; the 3 s interaction window and the 200 command creates/day
    are the ones that bite. Keep a per-process asyncio limiter for MusicBrainz (1 req/s), not for Discord.
15. **Do not assume the embed image displays at once:** the first time Discord proxies a new image the embed may render without it for a moment (and silently
    never shows it if the origin exceeds the ~5 s timeout). Tests can only assert the URL; check real rendering manually. When no art exists, omit the
    thumbnail (no placeholder URL).

---

## Sources

- Discord docs source (cloned): `developers/resources/message.mdx` (embed object/limits), `developers/resources/application.mdx` (installation context),
  `developers/interactions/application-commands.mdx` (contexts, limits, sync endpoints), `developers/interactions/receiving-and-responding.mdx`
  (3 s, 15 min, followups, user-install followup cap), `developers/topics/permissions.mdx` (EMBED_LINKS, USE_EXTERNAL_APPS), `developers/topics/oauth2.mdx`
  (`integration_type`), `developers/events/gateway.mdx` (privileged intents), `developers/link-previews/overview.mdx` (5 redirects/50 MB/10 s/formats),
  `developers/components/reference.mdx` (limits, Label), `developers/tutorials/developing-a-user-installable-app.mdx`, `developers/reference.mdx` (message formatting).
  Web: https://docs.discord.com/developers/link-previews/overview
- Issues: https://github.com/discord/discord-api-docs/issues/6694 (5 s timeout, staff), /8072 (first-use proxy caching, staff), /7434.
- Blog: https://discord.com/blog/how-discord-resizes-150-million-images-every-day-with-go-and-c
- Support community (via search; pages 403 to scripted fetch, so claims are secondhand): "Saving image previews results in downscaled resolution and lower
  quality" (support.discord.com/hc/.../360062233371), "Lowered image display resolution in browser" (.../1500001112341), "Fix Markdown links in embeds"
  (.../14967849308695); Pycord guide PR #229 (footer has no markdown); discord.py discussion #8451 (masked links only in embeds/webhooks/interaction responses).
- discord.py: `discord/app_commands/{commands,installs,tree,transformers,namespace}.py`, `discord/ui/{modal,view,text_input,label}.py`, `discord/interactions.py`,
  `discord/ext/commands/bot.py`, `docs/whats_new.rst`; PyPI https://pypi.org/pypi/discord.py/json.
- Measurements: coverartarchive.org / archive.org for OK Computer (curl, 2026-11-29); `Command.to_dict` behaviour of install/context decorators run
  against discord.py 2.7.1 in a throwaway venv.
