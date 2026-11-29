# Stylus

A Discord bot for ListenBrainz: what you are playing, your top artists, albums and tracks, and info on any
artist, album or track. Add it to a server, or to your account to use it anywhere.

## Commands

| Command | What it shows |
|---|---|
| `/lb` | The track you are playing now, or your last listen |
| `/recent` | Your recent listens |
| `/topartists` `/topalbums` `/toptracks` | Your top artists, albums and tracks for a time range |
| `/artist` `/album` `/track` | An artist, album or track |
| `/login` | Connect your ListenBrainz account |
| `/logout` | Disconnect it and delete the stored token |
| `/help` | The command list |

Most commands take `user` (another Discord user who has connected) or `username` (any ListenBrainz username).

## Connecting your account

1. Copy your user token from [listenbrainz.org/settings](https://listenbrainz.org/settings/).
2. Run `/login` and paste it.

Commands then show your own listens. With a token, `/lb` also links tracks your player sends without
MusicBrainz IDs and shows their cover art, and you can love or hate the track from the buttons.

## Development

Needs [uv](https://docs.astral.sh/uv/).

```sh
uv sync
export DISCORD_TOKEN=...                                  # bot token
export STYLUS_SECRET_KEY=$(uv run python -m stylus genkey)  # encrypts stored tokens; keep it
uv run python -m stylus
```

Optional settings: `STYLUS_DB_PATH` (default `./stylus.db`), `STYLUS_DEV_GUILD_ID` (also sync commands to this
server, instantly), `STYLUS_CONTACT` (added to the User-Agent), `STYLUS_LOG_LEVEL`, `STYLUS_FORCE_IPV4=1`.

Tests:

```sh
uv run pytest            # offline, recorded responses
uv run pytest -m live    # against the real APIs
```

Render a command's embed against the live APIs without Discord, printed as JSON:

```sh
uv run python -m stylus.devtools.render lb --username rob
uv run python -m stylus.devtools.render lb --username rob --check            # fetch every link and image
uv run python -m stylus.devtools.render lb --username rob --as-logged-in     # with the LB token in ~/.config/stylus/lb_token
uv run python -m stylus.devtools.render lb --username rob --post CHANNEL_ID  # post it to a channel
```

`--post` uses the bot token in `~/.config/stylus/discord_token`. Run `render --help` for every command.
