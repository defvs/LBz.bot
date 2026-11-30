"""Each linked user's own listen counts, built from their full listen history.

ListenBrainz has no per-user count for one artist, album or track, and its all-time stats list only the top
1,000 items and are rebuilt about twice a month. So for linked users the bot keeps its own counts (db.py,
keys in history.py), per artist, album and track, counted from `/1/user/{u}/listens`:

- import: on /login (and /resync), the whole history paged backwards, 1,000 listens per request, strictly one
  request at a time. Every page commits its counts and the cursor together, so a restart resumes it. It
  writes a new generation of counts and swaps it in at the end: /resync keeps the old counts usable meanwhile.
- catch-up: when a linked user runs a command, the listens after the newest one counted (paging forward).
  Only on use; nothing syncs on a timer.
- one sync at a time per user; at most MAX_IMPORTS imports at once, and every background page waits for the
  Pacer: one request per PAGE_INTERVAL across the bot, none while our own LB window (http.py, 10 requests /
  10 s) has fewer than OWN_RESERVE slots free, and none while LB's window has fewer than RESERVE requests
  left. Commands come first: imports only use what they leave.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from lbzbot.db import Database, SyncState, user_key
from lbzbot.errors import UserError
from lbzbot.history import aggregate
from lbzbot.http import HttpError, NotFound, _HostLimiter
from lbzbot.lb.client import HISTORY_PAGE, ListenBrainzClient

log = logging.getLogger(__name__)

LB_HOST = "api.listenbrainz.org"
PAGE = HISTORY_PAGE
MAX_IMPORTS = 2
PAGE_INTERVAL = 2.0  # seconds between background requests, bot-wide
OWN_RESERVE = 5  # slots of our own LB window (http.py) left to commands
RESERVE = 15  # LB's own rate-limit window: requests left to commands
CATCH_UP_BUDGET = 1.5  # seconds a command waits for its catch-up
RESYNC_COOLDOWN = 24 * 3600
RETRY_WAITS = (5.0, 15.0, 60.0, 120.0, 300.0)  # an import's waits after a failed page, then it pauses


class Pacer:
    """Spaces background requests: one per `interval` bot-wide; none while our own LB window has fewer than
    `own_reserve` free slots (commands use them first); none while the last LB response said fewer than
    `reserve` requests are left in its window (waits for the window to reset)."""

    POLL = 0.25  # seconds between checks while commands hold our window

    def __init__(self, limiter: Callable[[], _HostLimiter], interval: float = PAGE_INTERVAL,
                 reserve: int = RESERVE, own_reserve: int = OWN_RESERVE) -> None:
        self._limiter = limiter
        self.interval = interval
        self.reserve = reserve
        self.own_reserve = own_reserve
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self._lock:
            while True:
                wait = self._next - time.monotonic()
                lim = self._limiter()
                left, reset_in = lim.window_left()
                if left is not None and left < self.reserve:
                    wait = max(wait, reset_in)
                free = lim.free_slots()
                if free is not None and free < self.own_reserve:
                    wait = max(wait, self.POLL)
                if wait <= 0:
                    break
                await asyncio.sleep(wait)
            self._next = time.monotonic() + self.interval


@dataclass(eq=False)
class Job:
    """A running import (first import or /resync), for progress messages."""

    username: str
    kind: str  # "import" | "resync"
    total: int | None = None
    done: int = 0
    failed: bool = False
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None

    @property
    def running(self) -> bool:
        return not self.finished.is_set()


class ResyncCooldown(UserError):
    def __init__(self, ready_at: int) -> None:
        super().__init__(f"You can resync again <t:{ready_at}:R>.")
        self.ready_at = ready_at


@dataclass(frozen=True, slots=True)
class _Split:
    take: list[dict[str, Any]]  # listens to count now
    next_ts: int  # the next page's max_ts (backwards) or min_ts (forwards)
    last: bool  # nothing more to fetch


def split_backward(listens: list[dict[str, Any]], page: int = PAGE) -> _Split:
    """A page fetched with max_ts. When it is full, the listens of its oldest second may go on in the next
    page: count only the newer ones and fetch from that second again (max_ts = oldest + 1). A full page all
    within one second is counted whole and the rest of that second skipped."""
    ts = [x["listened_at"] for x in listens]
    oldest = min(ts)
    if len(listens) < page:
        return _Split(listens, 0, True)
    if oldest == max(ts):
        return _Split(listens, oldest, False)
    return _Split([x for x in listens if x["listened_at"] > oldest], oldest + 1, False)


def split_forward(listens: list[dict[str, Any]], page: int = PAGE) -> _Split:
    """A page fetched with min_ts (LB gives the oldest listens after it). `next_ts` is the newest time fully
    counted: the next min_ts."""
    ts = [x["listened_at"] for x in listens]
    newest = max(ts)
    if len(listens) < page:
        return _Split(listens, newest, True)
    if min(ts) == newest:
        return _Split(listens, newest, False)
    return _Split([x for x in listens if x["listened_at"] < newest], newest - 1, False)


class SyncManager:
    def __init__(self, db: Database, lb: ListenBrainzClient, *, max_imports: int = MAX_IMPORTS,
                 interval: float = PAGE_INTERVAL, reserve: int = RESERVE, own_reserve: int = OWN_RESERVE,
                 retry_waits: tuple[float, ...] = RETRY_WAITS) -> None:
        self.db = db
        self.lb = lb
        self.pacer = Pacer(lambda: lb.http.limiter(LB_HOST), interval, reserve, own_reserve)
        self.retry_waits = retry_waits
        self._slots = asyncio.Semaphore(max_imports)
        self._locks: dict[str, asyncio.Lock] = {}  # held by the one sync running for a user
        self._starting: dict[str, asyncio.Lock] = {}
        self._jobs: dict[str, Job] = {}
        self._catchups: dict[str, asyncio.Task[None]] = {}
        self._background: set[asyncio.Task[Any]] = set()
        self.requests = 0  # LB requests made (for the dev tool)

    # --- state ---

    def _lock(self, username: str) -> asyncio.Lock:
        return self._locks.setdefault(user_key(username), asyncio.Lock())

    def job(self, username: str) -> Job | None:
        """The user's running import, if any."""
        job = self._jobs.get(user_key(username))
        return job if job is not None and job.running else None

    async def state(self, username: str) -> SyncState | None:
        return await self.db.get_sync(username)

    def spawn(self, coro: Awaitable[Any]) -> asyncio.Task[Any]:
        """Run a background task tied to the manager (cancelled on close)."""
        task = asyncio.ensure_future(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    # --- imports ---

    async def resume(self) -> None:
        """Restart the imports that were running when the bot stopped."""
        for st in await self.db.running_jobs():
            if self.job(st.lb_username) is None:
                log.info("resuming %s of %s at %s listens", st.job, st.lb_username, st.job_done)
                self._start(st)

    def _start(self, st: SyncState) -> Job:
        job = Job(st.lb_username, st.job or "import", st.job_total, st.job_done)
        self._jobs[user_key(st.lb_username)] = job
        job.task = asyncio.create_task(self._run(job))
        return job

    async def ensure_import(self, username: str) -> Job | None:
        """The user's import: the running one, a resumed unfinished one, or a new first import. None when
        their counts are ready and nothing is pending."""
        job = self.job(username)
        if job is not None:
            return job
        async with self._starting.setdefault(user_key(username), asyncio.Lock()):
            job = self.job(username)
            if job is not None:
                return job
            st = await self.db.get_sync(username)
            if st is not None and st.job is None and st.ready:
                return None
            if st is None or st.job is None:
                st = await self.db.start_job(username, "import", None)
            return self._start(st)

    async def resync(self, username: str, *, now: float | None = None) -> Job:
        """Re-import the whole history into a new generation (the current counts stay until it is done).
        Raises ResyncCooldown within a day of the last one."""
        now = time.time() if now is None else now
        job = self.job(username)
        if job is not None:
            return job
        async with self._starting.setdefault(user_key(username), asyncio.Lock()):
            job = self.job(username)
            if job is not None:
                return job
            st = await self.db.get_sync(username)
            if st is not None and st.resync_at and now - st.resync_at < RESYNC_COOLDOWN:
                raise ResyncCooldown(int(st.resync_at + RESYNC_COOLDOWN))
            if st is None or not st.ready:
                if st is not None and st.job is not None:
                    return self._start(st)  # the first import is unfinished: go on with it
                st = await self.db.start_job(username, "import", None, resync_at=int(now))
            else:
                st = await self.db.start_job(username, "resync", None, resync_at=int(now))
            return self._start(st)

    async def _run(self, job: Job) -> None:
        name = job.username
        try:
            async with self._slots, self._lock(name):
                await self._import(job)
        except asyncio.CancelledError:
            job.failed = True
            raise
        except NotFound:
            log.info("import of %s stopped: ListenBrainz no longer knows the user", name)
            job.failed = True
        except Exception:  # noqa: BLE001 - a failed import must not take the bot down; it resumes on use
            log.warning("import of %s paused at %s listens", name, job.done, exc_info=True)
            job.failed = True
        finally:
            job.finished.set()

    async def _call[T](self, fn: Callable[[], Awaitable[T]], *, paced: bool = True, retry: bool = True) -> T:
        waits = self.retry_waits if retry else ()
        for attempt in range(len(waits) + 1):
            if paced:
                await self.pacer.wait()
            try:
                self.requests += 1
                return await fn()
            except NotFound:
                raise
            except HttpError as exc:
                if attempt >= len(waits):
                    raise
                log.info("sync request failed (%s), retrying in %.0fs", exc.status or exc.message, waits[attempt])
                await asyncio.sleep(waits[attempt])
        raise AssertionError("unreachable")

    async def _import(self, job: Job) -> None:
        name = job.username
        st = await self.db.get_sync(name)
        if st is None or st.job is None or st.job_gen is None:
            return
        gen = st.job_gen
        if st.job_total is None:
            job.total = await self._call(lambda: self.lb.listen_count(name, cached=False))
            await self.db.set_job_total(name, job.total)
        cursor = st.job_cursor
        while cursor != 0:  # 0: the backward pass is done
            max_ts = cursor
            listens = await self._call(lambda: self.lb.history_page(name, max_ts=max_ts))
            if not listens:
                await self.db.add_job_page(name, gen, {}, 0, cursor=0, newest=None)
                break
            part = split_backward(listens)
            await self.db.add_job_page(name, gen, aggregate(part.take), len(part.take), cursor=part.next_ts,
                                       newest=max(x["listened_at"] for x in listens))
            job.done += len(part.take)
            cursor = part.next_ts
        # listens newer than the first page arrived while the import ran
        st = await self.db.get_sync(name)
        assert st is not None
        await self._forward(name, st.job_newest or 0, job=job, job_gen=gen)
        await self.db.finish_job(name)
        log.info("%s of %s done: %s listens", job.kind, name, job.done)

    async def _forward(self, name: str, since: int, *, job: Job | None = None, job_gen: int | None = None,
                       live_gen: int | None = None) -> None:
        """Count the listens after `since`, oldest first, into the job's generation or the one in use.
        A catch-up's first request is not paced (a command may be waiting) and failures are not retried."""
        min_ts = since
        first = True
        while True:
            after = min_ts
            listens = await self._call(lambda: self.lb.history_page(name, min_ts=after),
                                       paced=job is not None or not first, retry=job is not None)
            first = False
            if not listens:
                return
            part = split_forward(listens)
            counts = aggregate(part.take)
            if job is not None and job_gen is not None:
                await self.db.add_job_page(name, job_gen, counts, len(part.take), cursor=0, newest=part.next_ts)
                job.done += len(part.take)
            elif live_gen is not None:
                await self.db.add_live_page(name, live_gen, counts, len(part.take), newest=part.next_ts)
            if part.last:
                return
            min_ts = part.next_ts

    # --- catch-up ---

    def catch_up(self, username: str) -> asyncio.Task[None] | None:
        """Start (or join) the user's catch-up. None while an import holds their sync."""
        key = user_key(username)
        task = self._catchups.get(key)
        if task is not None and not task.done():
            return task
        if self._lock(username).locked():
            return None
        task = asyncio.create_task(self._catch_up(username))
        self._catchups[key] = task
        task.add_done_callback(lambda t: self._catchups.pop(key, None) if self._catchups.get(key) is t else None)
        return task

    async def _catch_up(self, username: str) -> None:
        lock = self._lock(username)
        if lock.locked():
            return
        async with lock:
            st = await self.db.get_sync(username)
            if st is None or not st.ready:
                return
            try:
                await self._forward(username, st.newest_ts or 0, live_gen=st.gen)
            except HttpError as exc:
                log.debug("catch-up of %s failed: %s", username, exc)
                return
            await self.db.mark_synced(username)

    async def fresh(self, username: str, budget: float = CATCH_UP_BUDGET) -> None:
        """Bring a synced user's counts up to date, waiting at most `budget` seconds (the rest goes on in
        the background)."""
        st = await self.db.get_sync(username)
        if st is None or not st.ready:
            return
        task = self.catch_up(username)
        if task is None:
            return
        try:
            await asyncio.wait_for(asyncio.shield(task), budget)
        except TimeoutError:
            pass

    async def on_use(self, username: str) -> Job | None:
        """A linked user ran a command. Without counts yet: start (or resume) their import and return it, for
        a progress message. With counts: start their catch-up (or go on with an unfinished /resync)."""
        st = await self.db.get_sync(username)
        if st is not None and st.ready:
            if st.job is not None and self.job(username) is None:
                self._start(st)
            else:
                self.catch_up(username)
            return None
        if self.job(username) is not None:
            return None
        return await self.ensure_import(username)

    # --- removal / shutdown ---

    async def forget(self, username: str) -> bool:
        """Stop the user's syncs and delete their counts."""
        key = user_key(username)
        tasks = [t for t in (self._jobs.get(key) and self._jobs[key].task, self._catchups.get(key)) if t]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._jobs.pop(key, None)
        return await self.db.delete_history(username)

    async def close(self) -> None:
        tasks = [j.task for j in self._jobs.values() if j.task] + list(self._catchups.values()) + list(self._background)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
