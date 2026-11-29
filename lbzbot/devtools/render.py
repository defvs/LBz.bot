"""Run a command's embed builder against the live APIs, without Discord, and print the embed as JSON.

    python -m lbzbot.devtools.render lb --username rob
    python -m lbzbot.devtools.render lb --username rob --check          # also fetch every link / image
    python -m lbzbot.devtools.render lb --username rob --post CHANNEL   # post to a Discord channel (REST)

Cogs add commands by defining `register_renders(register)` and calling
`register(name, help, add_arguments(parser), async run(services, args) -> (embed, view | None))`.

Renderers get `args.invoker_token` (the simulated invoker's LB token, set with --as-logged-in, else None).

Env: LBZBOT_FORCE_IPV4=1, LBZBOT_CONTACT, LBZBOT_RENDER_LB_TOKEN_FILE (default ~/.config/lbzbot/lb_token),
LBZBOT_TOKEN_FILE (Discord bot token file for --post, default ~/.config/lbzbot/discord_token).
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import os
import re
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp
import discord

from lbzbot.bot import cog_modules
from lbzbot.services import Services

RunFn = Callable[[Services, argparse.Namespace], Awaitable[tuple[discord.Embed, discord.ui.View | None]]]


@dataclass(slots=True)
class Renderer:
    name: str
    help: str
    add_arguments: Callable[[argparse.ArgumentParser], None]
    run: RunFn


def discover() -> dict[str, Renderer]:
    found: dict[str, Renderer] = {}

    def register(name: str, help: str, add_arguments: Callable[[argparse.ArgumentParser], None], run: RunFn) -> None:
        found[name] = Renderer(name, help, add_arguments, run)

    for module in cog_modules():
        hook = getattr(importlib.import_module(module), "register_renders", None)
        if hook is not None:
            hook(register)
    return found


def view_to_list(view: discord.ui.View | None) -> list[dict[str, Any]]:
    if view is None:
        return []
    return [view_item for view_item in (item.to_component_dict() for item in view.children)]


def collect_urls(embed_dict: dict[str, Any]) -> tuple[set[str], set[str]]:
    """(page links, image urls) referenced by an embed dict."""
    pages: set[str] = set()
    images: set[str] = set()
    for key in ("url",):
        if embed_dict.get(key):
            pages.add(embed_dict[key])
    if (embed_dict.get("author") or {}).get("url"):
        pages.add(embed_dict["author"]["url"])
    for part in ("thumbnail", "image"):
        if (embed_dict.get(part) or {}).get("url"):
            images.add(embed_dict[part]["url"])
    texts = [embed_dict.get("description") or ""] + [f.get("value", "") for f in embed_dict.get("fields") or []]
    for text in texts:
        pages.update(re.findall(r"\]\((https?://[^)\s]+)\)", text))
    return pages, images


LB_ENTITY_PAGE = re.compile(r"^https://listenbrainz\.org/(user|artist|album|track)/")
OG_TITLE = re.compile(r'<meta property="og:title" content="([^"]*)"')


async def check_urls(pages: set[str], images: set[str], *, force_ipv4: bool) -> list[dict[str, Any]]:
    connector = aiohttp.TCPConnector(family=2 if force_ipv4 else 0)
    results = []
    async with aiohttp.ClientSession(connector=connector, headers={"User-Agent": "LBz.bot-devtools"},
                                     timeout=aiohttp.ClientTimeout(total=60)) as session:
        for url in sorted(pages) + sorted(images):
            kind = "image" if url in images else "page"
            try:
                async with session.get(url, allow_redirects=True) as resp:
                    ctype = resp.headers.get("Content-Type", "")
                    size = resp.headers.get("Content-Length")
                    ok = resp.status == 200 and (ctype.startswith("image/") if kind == "image" else True)
                    entry = {"kind": kind, "ok": ok, "status": resp.status, "type": ctype.split(";")[0],
                             "bytes": int(size) if size else None, "redirects": len(resp.history), "url": url}
                    if kind == "page" and LB_ENTITY_PAGE.match(url):
                        # the LB site answers 200 for any path; a real entity page has its own og:title
                        m = OG_TITLE.search(await resp.text())
                        entry["og_title"] = m.group(1) if m else None
                        entry["ok"] = ok and bool(m) and m.group(1) != "ListenBrainz"
                    results.append(entry)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                results.append({"kind": kind, "ok": False, "status": 0, "error": type(exc).__name__, "url": url})
    return results


def timing(trace: list[dict[str, Any]], started: float, elapsed: float) -> dict[str, Any]:
    """Total time and every request sent (cache hits are not requests), in order."""
    reqs = [f"{(r['at'] - started) * 1000:6.0f} +{r['wait_ms']:>4} {r['ms']:>5} ms {r['status']:>3} {r['method']:<4} "
            f"{r['url'].split('://', 1)[-1]}" for r in sorted(trace, key=lambda r: r["at"])]
    return {"total_ms": round(elapsed * 1000), "requests": len(trace), "log": reqs}


def _invoker_token() -> str:
    path = Path(os.environ.get("LBZBOT_RENDER_LB_TOKEN_FILE", "~/.config/lbzbot/lb_token")).expanduser()
    return path.read_text().strip()


def _discord_token() -> str:
    path = Path(os.environ.get("LBZBOT_TOKEN_FILE", "~/.config/lbzbot/discord_token")).expanduser()
    return path.read_text().strip()


async def post_to_discord(channel_id: str, embed_dict: dict[str, Any], *, force_ipv4: bool,
                          wait: float = 20.0) -> dict[str, Any]:
    """Post the embed with the bot token (REST only), then read it back to see what Discord fetched."""
    headers = {"Authorization": f"Bot {_discord_token()}", "User-Agent": "DiscordBot (lbzbot-devtools, 0.1)"}
    api = "https://discord.com/api/v10"
    connector = aiohttp.TCPConnector(family=2 if force_ipv4 else 0)
    async with aiohttp.ClientSession(connector=connector, headers=headers) as session:
        async with session.post(f"{api}/channels/{channel_id}/messages",
                                json={"embeds": [embed_dict], "allowed_mentions": {"parse": []}}) as resp:
            body = await resp.json()
            if resp.status >= 300:
                return {"posted": False, "status": resp.status, "error": body}
        await asyncio.sleep(wait)
        async with session.get(f"{api}/channels/{channel_id}/messages/{body['id']}") as resp:
            msg = await resp.json()
    got = (msg.get("embeds") or [{}])[0]
    thumb = got.get("thumbnail") or {}
    return {"posted": True, "message_id": body["id"],
            "thumbnail": {k: thumb.get(k) for k in ("width", "height", "proxy_url")} if thumb else None}


async def main_async(argv: list[str] | None = None) -> int:
    renderers = discover()
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--check", action="store_true", help="GET every link and image in the embed")
    common.add_argument("--as-logged-in", action="store_true",
                        help="act as an invoker who ran /login (token from LBZBOT_RENDER_LB_TOKEN_FILE, "
                             "default ~/.config/lbzbot/lb_token)")
    common.add_argument("--post", metavar="CHANNEL_ID", help="post the embed to this Discord channel and read it back")
    parser = argparse.ArgumentParser(prog="python -m lbzbot.devtools.render", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for r in renderers.values():
        p = sub.add_parser(r.name, help=r.help, parents=[common])
        r.add_arguments(p)
    args = parser.parse_args(argv)

    force_ipv4 = os.environ.get("LBZBOT_FORCE_IPV4", "").lower() in ("1", "true", "yes")
    args.invoker_token = _invoker_token() if args.as_logged_in else None
    services = Services.create(contact=os.environ.get("LBZBOT_CONTACT") or None, force_ipv4=force_ipv4)
    services.http.trace = []
    started = time.monotonic()
    try:
        try:
            embed, view = await renderers[args.command].run(services, args)
        except Exception as exc:  # show what the user would see
            from lbzbot import embeds

            embed, view = embeds.error_for(exc), None
            print(f"# {type(exc).__name__}: {exc}", file=sys.stderr)
    finally:
        elapsed = time.monotonic() - started
        await services.close()

    embed_dict = embed.to_dict()
    out: dict[str, Any] = {"embed": embed_dict, "components": view_to_list(view), "length": len(embed),
                           "timing": timing(services.http.trace or [], started, elapsed)}
    if args.check:
        pages, images = collect_urls(embed_dict)
        out["check"] = await check_urls(pages, images, force_ipv4=force_ipv4)
    if args.post:
        out["post"] = await post_to_discord(args.post, embed_dict, force_ipv4=force_ipv4)
    print(json.dumps(out, indent=2, ensure_ascii=False))
    failed = [c for c in out.get("check", []) if not c["ok"]]
    return 1 if failed else 0


def main() -> None:
    sys.exit(asyncio.run(main_async()))


if __name__ == "__main__":
    main()
