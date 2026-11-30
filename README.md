# LBz.bot

A Discord bot for ListenBrainz: what you are playing, your top artists, albums and tracks, and info on any
artist, album or track. Add it to a server, or to your account to use it anywhere.

## Commands

| Command | What it shows |
|---|---|
| `/lb` | The track you are playing now, or your last listen |
| `/recent` | Your recent listens |
| `/topartists` `/topalbums` `/toptracks` | Your top artists, albums and tracks for a time range |
| `/artist` `/album` `/track` | An artist, album or track, with its top listeners in the server |
| `/glartist` `/glalbum` | An artist or album, with its top listeners on ListenBrainz |
| `/login` | Connect your ListenBrainz account |
| `/logout` | Disconnect it and delete the stored token and listen counts |
| `/resync` | Count your listens again from your full history (once a day) |
| `/help` | The command list |

Most commands take `user` (another Discord user who has connected) or `username` (any ListenBrainz username).

## Connecting your account

1. Copy your user token from [listenbrainz.org/settings](https://listenbrainz.org/settings/).
2. Run `/login` and paste it.

Commands then show your own listens. The bot imports your listen history once to count your listens of every
artist, album and track, and updates the counts when you use a command. In a server, `/artist`, `/album` and
`/track` list the connected members who listened most (where the bot is not in the server: those who ran a
command there in the last 90 days). With a token, `/lb` also links tracks your player sends without
MusicBrainz IDs and shows their cover art, and you can love or hate the track from the buttons.

## Run with Docker

1. Create a bot at [discord.com/developers/applications](https://discord.com/developers/applications) and copy its token.
2. `cp .env.example .env`, then set `DISCORD_TOKEN`, `LBZBOT_CONTACT` (your email or a URL), and
   `LBZBOT_SECRET_KEY` from `docker compose run --rm lbzbot python -m lbzbot genkey`.
3. `docker compose up -d`

Invite the bot with the `bot` and `applications.commands` scopes. The database lives in the `lbzbot-data` volume.

## Development

Needs [uv](https://docs.astral.sh/uv/).

```sh
uv sync
export DISCORD_TOKEN=...                                  # bot token
export LBZBOT_SECRET_KEY=$(uv run python -m lbzbot genkey)  # encrypts stored tokens; keep it
uv run python -m lbzbot
```

Optional settings: `LBZBOT_DB_PATH` (default `./lbzbot.db`), `LBZBOT_DEV_GUILD_ID` (also sync commands to this
server, instantly), `LBZBOT_CONTACT` (email or URL for the User-Agent; ListenBrainz and MusicBrainz require it), `LBZBOT_LOG_LEVEL`, `LBZBOT_FORCE_IPV4=1`.

Tests:

```sh
uv run pytest            # offline, recorded responses
uv run pytest -m live    # against the real APIs
```

Render a command's embed against the live APIs without Discord, printed as JSON:

```sh
uv run python -m lbzbot.devtools.render lb --username rob
uv run python -m lbzbot.devtools.render lb --username rob --check            # fetch every link and image
uv run python -m lbzbot.devtools.render lb --username rob --as-logged-in     # with the LB token in ~/.config/lbzbot/lb_token
uv run python -m lbzbot.devtools.render lb --username rob --post CHANNEL_ID  # post it to a channel
```

`--post` uses the bot token in `~/.config/lbzbot/discord_token`. Run `render --help` for every command.
