"""Re-record the /track /album /artist fixtures: `uv run python tests/fixtures/search/record.py [group ...]`.

Groups: `base` (Radiohead / OK Computer / Let Down for the user Dilucas), `album` (OK Computer's LB
tracklist, releases and popularity), `ranking` (searches the ranking tests use, with their popularity and
LB's sitewide top lists). No argument records every group.

Raw JSON bodies from the live APIs, trimmed (long lists cut, unused fields dropped) to keep the files small.
Serial and slow on purpose (MusicBrainz allows 1 request/s).
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

HERE = Path(__file__).parent
LB = "https://api.listenbrainz.org/1"
MB = "https://musicbrainz.org/ws/2"
UA = "LBz.bot-tests/0.1 ( fixture recorder )"

RADIOHEAD = "a74b1b7f-71a5-4011-9441-d0b5e4122711"
OK_COMPUTER = "b1392450-e666-3926-a536-22c65f834433"
OK_COMPUTER_RELEASE = "30702389-5c67-4438-9ea0-2351c8de0f1d"  # LB's caa_release_mbid for the group
LET_DOWN = "47b02a82-c3bf-4647-b894-dd1c8f608e7f"
USER = "Dilucas"
KEEP_STATS = 12  # items kept from each all-time list, plus every Radiohead item


def q(params: dict[str, Any]) -> str:
    return urllib.parse.urlencode(params, quote_via=urllib.parse.quote)


def fetch(url: str, body: Any = None) -> Any:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, "Content-Type": "application/json"})
    for attempt in range(6):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 503) and attempt < 5:
                time.sleep(3)
                continue
            raise


def save(name: str, body: Any) -> None:
    (HERE / f"{name}.json").write_text(json.dumps(body, ensure_ascii=False, indent=1) + "\n")
    print(name)


def trim_stats(body: dict[str, Any], key: str) -> dict[str, Any]:
    items = body["payload"][key]
    keep = [x for i, x in enumerate(items) if i < KEEP_STATS or RADIOHEAD in (x.get("artist_mbids") or [])
            or x.get("artist_mbid") == RADIOHEAD]
    body["payload"][key] = keep[:40]
    return body


def base() -> None:
    for kind, key in (("recordings", "recordings"), ("release-groups", "release_groups"), ("artists", "artists")):
        body = fetch(f"{LB}/stats/user/{USER}/{kind}?" + q({"range": "all_time", "count": 1000}))
        save(f"lb_stats_{key}_{USER.lower()}", trim_stats(body, key))
    save("lb_metadata_recording", fetch(f"{LB}/metadata/recording/?" + q(
        {"recording_mbids": LET_DOWN, "inc": "artist release tag"})))
    save("lb_metadata_release_group", fetch(f"{LB}/metadata/release_group/?" + q(
        {"release_group_mbids": OK_COMPUTER, "inc": "artist tag release"})))
    artist_meta = fetch(f"{LB}/metadata/artist/?" + q({"artist_mbids": RADIOHEAD, "inc": "artist tag"}))
    save("lb_metadata_artist", artist_meta)
    save("lb_release_group_listeners", fetch(f"{LB}/stats/release-group/{OK_COMPUTER}/listeners?range=all_time"))
    save("lb_artist_listeners", fetch(f"{LB}/stats/artist/{RADIOHEAD}/listeners?range=all_time"))
    save("lb_feedback", fetch(f"{LB}/feedback/user/{USER}/get-feedback-for-recordings?" + q(
        {"recording_mbids": LET_DOWN})))
    save("lb_popularity_let_down", fetch(f"{LB}/popularity/recording", {"recording_mbids": [LET_DOWN]}))
    time.sleep(1)
    release = fetch(f"{MB}/release/{OK_COMPUTER_RELEASE}?" + q({"inc": "recordings+artist-credits", "fmt": "json"}))
    save("mb_release_ok_computer", release)
    track_ids = [t["recording"]["id"] for m in release["media"] for t in m["tracks"]]
    save("lb_popularity_ok_computer", fetch(f"{LB}/popularity/recording", {"recording_mbids": track_ids}))
    for name, entity, query in (
        ("mb_search_recording", "recording", 'recording:"Let Down" AND artist:"Radiohead"'),
        ("mb_search_release_group", "release-group",
         '(releasegroup:"ok" OR artist:"ok") AND (releasegroup:"computer" OR artist:"computer")'),
        ("mb_search_artist", "artist", "radiohead"),
    ):
        time.sleep(1.5)
        body = fetch(f"{MB}/{entity}?" + q({"query": query, "limit": 25, "fmt": "json"}))
        listkey = {"recording": "recordings", "release-group": "release-groups", "artist": "artists"}[entity]
        body[listkey] = body[listkey][:12]
        for item in body[listkey]:
            if entity == "recording":
                item["releases"] = (item.get("releases") or [])[:4]
            for credit in item.get("artist-credit") or []:
                (credit.get("artist") or {}).pop("aliases", None)  # Various Artists has ~40 KB of them
        save(name, body)
    qid = artist_meta[0]["rels"]["wikidata"].rsplit("/", 1)[-1]
    claims = fetch("https://www.wikidata.org/w/api.php?" + q(
        {"action": "wbgetclaims", "entity": qid, "property": "P18", "format": "json"}))
    save("wikidata_p18", claims)
    file = claims["claims"]["P18"][0]["mainsnak"]["datavalue"]["value"]
    save("commons_imageinfo", fetch("https://commons.wikimedia.org/w/api.php?" + q(
        {"action": "query", "titles": f"File:{file}", "prop": "imageinfo", "iiprop": "url|size|mime",
         "iiurlwidth": 250, "format": "json", "formatversion": 2})))


def mb(path: str, params: dict[str, Any]) -> Any:
    time.sleep(1.5)
    return fetch(f"{MB}/{path}?" + q({**params, "fmt": "json"}))


def slim_credits(item: dict[str, Any]) -> None:
    for credit in item.get("artist-credit") or []:
        artist = credit.get("artist") or {}
        credit["artist"] = {k: artist[k] for k in ("id", "name") if k in artist}


def slim_recording(rec: dict[str, Any]) -> dict[str, Any]:
    out = {k: rec[k] for k in ("id", "title", "artist-credit", "disambiguation", "first-release-date", "video",
                               "length", "score") if k in rec}
    slim_credits(out)
    out["releases"] = [{"id": r["id"], "title": r.get("title"), "status": r.get("status"),
                        "release-group": {k: (r.get("release-group") or {}).get(k)
                                          for k in ("id", "primary-type")}}
                       for r in (rec.get("releases") or [])[:4]]
    return out


def slim_release_group(rg: dict[str, Any]) -> dict[str, Any]:
    out = {k: rg[k] for k in ("id", "title", "artist-credit", "primary-type", "secondary-types",
                              "first-release-date", "score") if k in rg}
    slim_credits(out)
    out["releases"] = [{"id": r["id"], "title": r.get("title"), "status": r.get("status")}
                       for r in (rg.get("releases") or [])[:6]]
    return out


def album() -> None:
    meta = fetch(f"{LB}/metadata/release_group/?" + q(
        {"release_group_mbids": OK_COMPUTER, "inc": "artist tag release recording"}))
    save("lb_metadata_release_group_tracks", meta)
    rec = meta[OK_COMPUTER]["recording"]
    track_ids = [t["recording_mbid"] for m in rec["mediums"] for t in m["tracks"]]
    save("lb_popularity_ok_computer_tracks", fetch(f"{LB}/popularity/recording", {"recording_mbids": track_ids}))
    releases = mb("release", {"release-group": OK_COMPUTER, "limit": 100})
    releases["releases"] = [{k: r.get(k) for k in ("id", "title", "status", "date", "country")}
                            for r in releases["releases"]]
    save("mb_browse_releases_ok_computer", releases)
    ids = list(dict.fromkeys([rec["release_mbid"], OK_COMPUTER_RELEASE, *(r["id"] for r in releases["releases"])]))
    save("lb_popularity_release_ok_computer", fetch(f"{LB}/popularity/release", {"release_mbids": ids}))
    save("lb_popularity_artist_radiohead", fetch(f"{LB}/popularity/artist", {"artist_mbids": [RADIOHEAD]}))


def words_in(query: str, *texts: str) -> bool:
    have = " ".join(texts).casefold()
    return all(w in have for w in query.split())


def ranking() -> None:
    sitewide = {}
    for kind, key, name_key in (("recordings", "recordings", "track_name"),
                                ("release-groups", "release_groups", "release_group_name")):
        body = fetch(f"{LB}/stats/sitewide/{kind}?" + q({"range": "all_time", "count": 1000}))
        items = body["payload"][key]
        queries = ("get lucky", "karma police") if kind == "recordings" else ("ok computer", "blackstar")
        body["payload"][key] = [x for i, x in enumerate(items) if i < 10 or any(
            words_in(qq, x.get("artist_name") or "", x.get(name_key) or "") for qq in queries)]
        save(f"lb_sitewide_{key}", body)
        sitewide[key] = body
    for name, query in (("get_lucky", '(recording:"get" OR artist:"get") AND (recording:"lucky" OR artist:"lucky")'),
                        ("karma_police", '(recording:"karma" OR artist:"karma") AND '
                                         '(recording:"police" OR artist:"police")')):
        body = mb("recording", {"query": query, "limit": 100})
        body["recordings"] = [slim_recording(r) for r in body["recordings"]]
        save(f"mb_search_recording_{name}", body)
        ids = [r["id"] for r in body["recordings"]]
        ids += [x["recording_mbid"] for x in sitewide["recordings"]["payload"]["recordings"] if x.get("recording_mbid")]
        save(f"lb_popularity_recording_{name}", fetch(f"{LB}/popularity/recording",
                                                      {"recording_mbids": list(dict.fromkeys(ids))}))
    body = mb("release-group", {"query": '(releasegroup:"blackstar" OR alias:"blackstar" OR release:"blackstar" '
                                         'OR artist:"blackstar")', "limit": 100})
    body["release-groups"] = [slim_release_group(r) for r in body["release-groups"]]
    save("mb_search_release_group_blackstar", body)
    save("lb_popularity_release_group_blackstar", fetch(f"{LB}/popularity/release-group", {
        "release_group_mbids": [r["id"] for r in body["release-groups"]]}))
    body = mb("artist", {"query": "kino", "limit": 25})
    for a in body["artists"]:
        a["aliases"] = [{k: x.get(k) for k in ("name", "sort-name")} for x in a.get("aliases") or []][:10]
        a.pop("tags", None)
    save("mb_search_artist_kino", body)
    save("lb_popularity_artist_kino", fetch(f"{LB}/popularity/artist", {
        "artist_mbids": [a["id"] for a in body["artists"]]}))


GROUPS = {"base": base, "album": album, "ranking": ranking}

if __name__ == "__main__":
    for group in sys.argv[1:] or GROUPS:
        GROUPS[group]()
