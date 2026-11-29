"""Re-record the test fixtures from the live APIs: `uv run python tests/fixtures/record.py`.

Each fixture is the raw JSON body. Slow on purpose (stays under the LB / MB rate limits).
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).parent
LB = "https://api.listenbrainz.org/1"
MB = "https://musicbrainz.org/ws/2"
UA = "LBz.bot-tests/0.1 ( fixture recorder )"

ROYKSOPP = "1c70a3fc-fa3c-4be1-8b55-c3192db8a884"
SOME_RESOLVE = "30d08f4c-d825-4ae1-b79c-44242cddd7c0"
PROFOUND_II = "1d98b0bc-5832-49d2-a93e-463032631a2f"

GETS = {
    "lb_playing_now_idle": f"{LB}/user/rob/playing-now",
    "lb_listens_rob": f"{LB}/user/rob/listens?count=3",
    "lb_listen_count_rob": f"{LB}/user/rob/listen-count",
    "lb_user_not_found": f"{LB}/user/nonexistent-lbzbot-user-xyz/playing-now",
    "lb_stats_artists": f"{LB}/stats/user/rob/artists?range=all_time&count=5",
    "lb_stats_release_groups": f"{LB}/stats/user/rob/release-groups?range=all_time&count=5",
    "lb_stats_recordings": f"{LB}/stats/user/rob/recordings?range=all_time&count=5",
    "lb_metadata_recording": f"{LB}/metadata/recording/?recording_mbids={SOME_RESOLVE}&inc=artist%20release%20tag",
    "lb_metadata_release_group": f"{LB}/metadata/release_group/?release_group_mbids={PROFOUND_II}&inc=artist%20tag%20release",
    "lb_metadata_artist": f"{LB}/metadata/artist/?artist_mbids={ROYKSOPP}&inc=artist%20tag",
    "lb_artist_listeners": f"{LB}/stats/artist/{ROYKSOPP}/listeners?range=all_time",
    "lb_release_group_listeners": f"{LB}/stats/release-group/{PROFOUND_II}/listeners?range=all_time",
    "lb_top_release_groups_for_artist": f"{LB}/popularity/top-release-groups-for-artist/{ROYKSOPP}",
    "lb_feedback_for_recordings": f"{LB}/feedback/user/rob/get-feedback-for-recordings?recording_mbids={SOME_RESOLVE}",
    "mb_search_artist": f"{MB}/artist?query=royksopp&limit=3&fmt=json",
    "mb_search_release_group": f"{MB}/release-group?query=releasegroup%3A%22Profound%20Mysteries%20II%22&limit=3&fmt=json",
    "mb_search_recording": f"{MB}/recording?query=recording%3A%22Some%20Resolve%22%20AND%20artist%3A%22R%C3%B6yksopp%22&limit=3&fmt=json",
}
POSTS = {
    "lb_popularity_recording": (f"{LB}/popularity/recording", {"recording_mbids": [SOME_RESOLVE]}),
}


def fetch(url: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, object]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, "Content-Type": "application/json",
                                                          **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"null")


def save(name: str, status: int, body: object) -> None:
    if name == "lb_top_release_groups_for_artist" and isinstance(body, list):
        body = body[:3]
    (HERE / f"{name}.json").write_text(json.dumps(body, indent=1, ensure_ascii=False) + "\n")
    print(f"{status} {name}")


def main() -> int:
    for name, url in GETS.items():
        save(name, *fetch(url))
        time.sleep(1.1)
    for name, (url, body) in POSTS.items():
        save(name, *fetch(url, body))
        time.sleep(1.1)
    save("lb_validate_token_invalid",
         *fetch(f"{LB}/validate-token", headers={"Authorization": "Token 00000000-0000-0000-0000-000000000000"}))
    # a live playing-now that carries no MBIDs (Pano Scrobbler style) is kept from the research samples
    return 0


if __name__ == "__main__":
    sys.exit(main())
