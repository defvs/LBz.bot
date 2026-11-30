"""History sync (sync.py): paging, resume, catch-up, /resync swap, single-flight, pacing, removal."""

from __future__ import annotations

import asyncio
import re
import time
from types import SimpleNamespace

import pytest

from lbzbot import history
from lbzbot.cogs.account import forget_unlinked
from lbzbot.history import ARTIST, TRACK, Item
from lbzbot.sync import Pacer, ResyncCooldown, SyncManager, split_backward, split_forward

ROOT = "https://api.listenbrainz.org/1/user/rob"
ROB = Item(ARTIST, None, None, "Rob Band")


def lst(ts: int, track: str = "Song") -> dict:
    return {"listened_at": ts, "track_metadata": {"artist_name": "Rob Band", "track_name": track,
                                                  "release_name": "Album"}}


def history_of(oldest: int, n: int) -> list[dict]:
    """n listens, one per second, newest first (as LB lists them)."""
    return [lst(ts) for ts in range(oldest + n - 1, oldest - 1, -1)]


def page_route(mocked, listens: list[dict], *, max_ts: int | None = None, min_ts: int | None = None,
               status: int = 200) -> None:
    query = "count=1000" + (f"&max_ts={max_ts}" if max_ts is not None else "") + (
        f"&min_ts={min_ts}" if min_ts is not None else "")
    mocked.get(re.compile("^" + re.escape(f"{ROOT}/listens?{query}") + "$"), status=status,
               payload={"payload": {"listens": listens}} if status == 200 else {"error": "x"})


def count_route(mocked, n: int) -> None:
    mocked.get(f"{ROOT}/listen-count", payload={"payload": {"count": n}})


@pytest.fixture
async def sync(db, services):
    s = SyncManager(db, services.lb, interval=0, own_reserve=0, retry_waits=(0,))
    yield s
    await s.close()


async def count(db, item: Item = ROB) -> int:
    found = await history.user_count(db, "rob", item)
    return -1 if found is None else found.listens


def test_split_backward_keeps_the_oldest_second_for_the_next_page() -> None:
    page = [lst(t) for t in (10, 9, 9, 8, 8)]
    s = split_backward(page, page=5)
    assert [x["listened_at"] for x in s.take] == [10, 9, 9] and s.next_ts == 9 and not s.last
    s = split_backward(page[:4], page=5)
    assert len(s.take) == 4 and s.last
    s = split_backward([lst(7)] * 5, page=5)  # one full second: counted whole, the rest of it skipped
    assert len(s.take) == 5 and s.next_ts == 7


def test_split_forward_keeps_the_newest_second_for_the_next_page() -> None:
    page = [lst(t) for t in (12, 12, 11, 10, 10)]
    s = split_forward(page, page=5)
    assert [x["listened_at"] for x in s.take] == [11, 10, 10] and s.next_ts == 11 and not s.last
    s = split_forward(page[:2], page=5)
    assert s.next_ts == 12 and s.last


async def _import_2300(mocked, sync) -> None:
    listens = history_of(1000, 2300)  # ts 3299 .. 1000
    count_route(mocked, 2300)
    page_route(mocked, listens[:1000])  # 3299..2300: the 2300 second may go on
    page_route(mocked, listens[999:1999], max_ts=2301)  # 2300..1301
    page_route(mocked, listens[1998:], max_ts=1302)  # 1301..1000: last
    page_route(mocked, [], min_ts=3299)  # nothing arrived meanwhile


async def test_import_pages_backwards_then_forward(db, mocked, sync) -> None:
    await _import_2300(mocked, sync)
    job = await sync.ensure_import("rob")
    assert job is not None and job.running
    await job.finished.wait()
    assert not job.failed and (job.done, job.total) == (2300, 2300)
    st = await db.get_sync("rob")
    assert st.ready and st.job is None and st.listens == 2300 and st.newest_ts == 3299 and st.synced_at
    assert await count(db) == 2300
    assert mocked.call_count == 5 and sync.requests == 5
    assert await sync.ensure_import("Rob") is None  # re-linking the same account: no new import


async def test_import_resumes_from_its_cursor(db, mocked, services) -> None:
    listens = history_of(1000, 2300)
    st = await db.start_job("rob", "import", 2300)  # a restart after the first page
    part = split_backward(listens[:1000])
    await db.add_job_page("rob", st.job_gen, history.aggregate(part.take), len(part.take), cursor=part.next_ts,
                          newest=3299)
    page_route(mocked, listens[999:1999], max_ts=2301)
    page_route(mocked, listens[1998:], max_ts=1302)
    page_route(mocked, [], min_ts=3299)
    sync = SyncManager(db, services.lb, interval=0, retry_waits=(0,))
    await sync.resume()
    job = sync.job("rob")
    assert job.done == 999
    await job.finished.wait()
    assert job.done == 2300 and await count(db) == 2300 and mocked.call_count == 3
    await sync.close()


async def test_failed_page_pauses_and_resumes_on_use(db, mocked, sync) -> None:
    count_route(mocked, 3)
    page_route(mocked, [], status=500)
    page_route(mocked, [], status=500)
    job = await sync.ensure_import("rob")
    await job.finished.wait()
    assert job.failed and not (await db.get_sync("rob")).ready
    page_route(mocked, history_of(1, 3))
    page_route(mocked, [], min_ts=3)
    job = await sync.on_use("rob")
    await job.finished.wait()
    assert not job.failed and await count(db) == 3


async def test_catch_up_pages_forward(db, mocked, sync) -> None:
    await _import_2300(mocked, sync)
    await (await sync.ensure_import("rob")).finished.wait()
    # a full page after min_ts=3299: two listens at 4299, then 4298 .. 3301; the 4299 second may go on
    page_route(mocked, [lst(4299)] + history_of(3301, 999), min_ts=3299)
    page_route(mocked, [lst(4300), lst(4299), lst(4299)], min_ts=4298)  # last page
    await sync.fresh("rob", budget=5)
    st = await db.get_sync("rob")
    assert await count(db) == 2300 + 998 + 3 and st.newest_ts == 4300 and st.listens == 3301
    assert mocked.routes == []


async def test_catch_up_is_single_flight(db, mocked, sync) -> None:
    await _import_2300(mocked, sync)
    await (await sync.ensure_import("rob")).finished.wait()
    page_route(mocked, [lst(3300)], min_ts=3299)
    a, b = sync.catch_up("rob"), sync.catch_up("ROB")
    assert a is b
    await a
    assert await count(db) == 2301 and mocked.call_count == 6


async def test_one_import_per_user(db, mocked, sync) -> None:
    count_route(mocked, 1)
    page_route(mocked, [lst(5)])
    page_route(mocked, [], min_ts=5)
    a = await sync.ensure_import("rob")
    assert await sync.ensure_import("rob") is a
    assert await sync.on_use("rob") is None  # its progress is already shown
    await a.finished.wait()


async def test_resync_swaps_at_the_end_and_has_a_cooldown(db, mocked, sync) -> None:
    await _import_2300(mocked, sync)
    await (await sync.ensure_import("rob")).finished.wait()
    count_route(mocked, 2)
    page_route(mocked, [lst(20, "New"), lst(10, "New")])
    page_route(mocked, [], min_ts=20)
    now = time.time()
    job = await sync.resync("rob", now=now)
    assert job.kind == "resync" and job.running
    assert await count(db) == 2300  # the old counts stay in use meanwhile
    await job.finished.wait()
    assert await count(db) == 2 and await count(db, Item(TRACK, None, "Rob Band", "New")) == 2
    with pytest.raises(ResyncCooldown) as err:
        await sync.resync("rob", now=now + 3600)
    assert f"<t:{int(now) + 86400}:R>" in str(err.value)


async def test_forget_only_unlinked_accounts(db, mocked, sync) -> None:
    await _import_2300(mocked, sync)
    await (await sync.ensure_import("rob")).finished.wait()
    bot = SimpleNamespace(db=db, sync=sync)
    await db.set_user(1, "rob", None)
    await db.set_user(2, "Rob", None)
    await db.delete_user(1)
    assert not await forget_unlinked(bot, "rob")  # user 2 still links it
    assert await count(db) == 2300
    await db.delete_user(2)
    assert await forget_unlinked(bot, "rob")
    assert await db.get_sync("rob") is None


class _Limiter:
    def __init__(self, left: float | None, reset_in: float, free: int | None = None) -> None:
        self.left, self.reset_at, self.free = left, time.monotonic() + reset_in, free

    def free_slots(self) -> int | None:
        return self.free

    def window_left(self) -> tuple[float | None, float]:
        wait = self.reset_at - time.monotonic()
        return (self.left, wait) if self.left is not None and wait > 0 else (None, 0.0)


async def test_pacer_spaces_requests_and_leaves_lb_headroom() -> None:
    lim = _Limiter(None, 0)
    pacer = Pacer(lambda: lim, interval=0.05, reserve=15)
    t0 = time.monotonic()
    await pacer.wait()
    await pacer.wait()
    assert time.monotonic() - t0 >= 0.05
    lim = _Limiter(10, 0.1)  # LB said 10 requests left in its window: wait for the reset
    t0 = time.monotonic()
    await pacer.wait()
    assert time.monotonic() - t0 >= 0.09
    lim = _Limiter(20, 5)
    t0 = time.monotonic()
    await asyncio.sleep(0.06)
    await pacer.wait()
    assert time.monotonic() - t0 < 0.5


async def test_pacer_yields_our_window_to_commands() -> None:
    lim = _Limiter(None, 0, free=2)  # commands used 8 of our 10 LB slots
    pacer = Pacer(lambda: lim, interval=0.01, own_reserve=5)
    pacer.POLL = 0.05
    task = asyncio.ensure_future(pacer.wait())
    await asyncio.sleep(0.12)
    assert not task.done()
    lim.free = 6
    await asyncio.wait_for(task, 1)


def test_http_limiter_free_slots(services) -> None:
    lim = services.http.limiter("api.listenbrainz.org")
    assert lim.free_slots() == lim.policy.window_max == 10
    lim._sent.extend([time.monotonic()] * 3 + [time.monotonic() - 60])
    assert lim.free_slots() == 7


def test_http_limiter_window_left(services) -> None:
    lim = services.http.limiter("api.listenbrainz.org")
    assert lim.window_left() == (None, 0.0)
    lim.update({"X-RateLimit-Remaining": "12", "X-RateLimit-Reset-In": "4"})
    left, wait = lim.window_left()
    assert left == 12 and 3 < wait <= 4
