"""Re-record the /track /album /artist fixtures: `uv run python tests/fixtures/search/record.py`.

Raw JSON bodies from the live APIs, trimmed (long lists cut) to keep the files small. Serial and slow on
purpose (MusicBrainz allows 1 request/s). Radiohead / OK Computer / Let Down for the user Dilucas.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

HERE = Path(__file__).parent
LB = "https://api.listenbrainz.org/1"
MB = "https://musicbrainz.org/ws/2"
UA = "Stylus-tests/0.1 ( fixture recorder )"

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


def main() -> None:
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


if __name__ == "__main__":
    main()
