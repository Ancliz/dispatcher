"""The job queue: jobs are kept in SQLite and run by a pool of asyncio workers.

A job is saved before it's run, so nothing is lost if the service stops. Jobs that were running when
it stopped are queued again when it starts.
"""

import asyncio, logging, sqlite3, time
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

log = logging.getLogger("dispatcher.jobs")

STATUSES = ("queued", "held", "running", "done", "failed")

# A kind takes the request text and returns the result text. Raising fails the job.
Kind = Callable[[str], Awaitable[str]]

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread INTEGER NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    request TEXT NOT NULL,
    result TEXT,
    error TEXT,
    created TEXT NOT NULL,
    started TEXT,
    finished TEXT
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs (status, id)
"""


def now_iso() -> str:
    """Local time with its UTC offset, e.g. 2026-12-01T23:23:26.448+11:00."""
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


class Jobs:
    """The store and the worker pool. Every method runs on the event loop's thread."""

    def __init__(self, path: str, kinds: dict[str, Kind], concurrency: int):
        self.kinds = kinds
        self.concurrency = concurrency
        self.db = sqlite3.connect(path, isolation_level=None)  # autocommit; each statement is atomic
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.queue: asyncio.Queue[int] = asyncio.Queue()
        self.workers: list[asyncio.Task[None]] = []

    def get(self, job_id: int) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM jobs WHERE id = ?", [job_id]).fetchone()
        return dict(row) if row else None

    def latest(self, status: str | None = None) -> dict[str, Any] | None:
        if status is None:
            row = self.db.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 1").fetchone()
        else:
            row = self.db.execute("SELECT * FROM jobs WHERE status = ? ORDER BY id DESC LIMIT 1", [status]).fetchone()
        return dict(row) if row else None

    def snapshot(self) -> tuple[dict[str, int], dict[str, float]]:
        """For metrics: how many jobs have each status, and how long the oldest queued job has waited
        and the oldest running job has run, in seconds."""
        counts: dict[str, int] = dict.fromkeys(STATUSES, 0)
        for status, count in self.db.execute("SELECT status, count(*) FROM jobs GROUP BY status"):
            counts[status] = count
        # Compared as times, not strings, so a daylight-saving change in the offsets can't confuse them
        now = datetime.now().astimezone()
        age = lambda rows: max(((now - datetime.fromisoformat(r[0])).total_seconds() for r in rows), default=0.0)
        oldest = {
            "queued": age(self.db.execute("SELECT created FROM jobs WHERE status = 'queued' ORDER BY id LIMIT 1")),
            "running": age(self.db.execute("SELECT started FROM jobs WHERE status = 'running'"))
        }
        return counts, oldest

    def add(self, kind: str, request: str, thread: int | None = None) -> int:
        """Save a job and queue it. A job without a thread starts its own, named by its id."""
        if kind not in self.kinds:
            raise ValueError(f"unknown kind {kind!r}; known kinds are {', '.join(sorted(self.kinds))}")
        if thread is not None and self.get(thread) is None:
            raise ValueError(f"thread {thread} doesn't exist")
        self.db.execute("BEGIN")
        try:
            job_id = self.db.execute(
                "INSERT INTO jobs (thread, kind, status, request, created) VALUES (coalesce(?, 0), ?, 'queued', ?, ?)",
                (thread, kind, request, now_iso())).lastrowid
            assert job_id is not None
            if thread is None:
                self.db.execute("UPDATE jobs SET thread = id WHERE id = ?", [job_id])
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.queue.put_nowait(job_id)
        log.info("queued job %d (%s)", job_id, kind, extra={"event": "queued", "job": job_id, "kind": kind})
        return job_id

    def start(self) -> None:
        """Queue again the jobs that were running when the service stopped, then start the workers."""
        requeued = self.db.execute("UPDATE jobs SET status = 'queued', started = NULL WHERE status = 'running'").rowcount
        if requeued:
            log.warning("queued %d interrupted job(s) again", requeued, extra={"event": "requeued", "count": requeued})
        for [job_id] in self.db.execute("SELECT id FROM jobs WHERE status = 'queued' ORDER BY id"):
            self.queue.put_nowait(job_id)
        self.workers = [asyncio.create_task(self.work(), name=f"worker-{n}") for n in range(self.concurrency)]
        log.info("%d worker(s) started, %d job(s) waiting", self.concurrency, self.queue.qsize(),
                 extra={"event": "started", "workers": self.concurrency, "waiting": self.queue.qsize()})

    async def stop(self) -> None:
        """Stop the workers. Jobs they were running stay 'running', so the next start queues them again."""
        for task in self.workers:
            task.cancel()
        await asyncio.gather(*self.workers, return_exceptions=True)
        self.workers = []
        running = self.db.execute("SELECT count(*) FROM jobs WHERE status = 'running'").fetchone()[0]
        if running:
            log.warning("stopped with %d job(s) running; they run again on the next start", running,
                        extra={"event": "interrupted", "count": running})
        self.db.close()

    async def work(self) -> None:
        while True:
            job_id = await self.queue.get()
            try:
                await self.run(job_id)
            finally:
                self.queue.task_done()

    async def run(self, job_id: int) -> None:
        # Claim the job only if it's still queued, so one that was held or run already is skipped
        claimed = self.db.execute("UPDATE jobs SET status = 'running', started = ? WHERE id = ? AND status = 'queued'",
                                  (now_iso(), job_id)).rowcount
        if not claimed:
            log.debug("skipped job %d, which is no longer queued", job_id)
            return
        job = self.get(job_id)
        assert job is not None
        extra = {"job": job_id, "kind": job["kind"]}
        waited = round((datetime.fromisoformat(job["started"]) - datetime.fromisoformat(job["created"])).total_seconds(), 3)
        log.info("running job %d (%s) after %.1f s queued", job_id, job["kind"], waited,
                 extra={"event": "running", "waited": waited, **extra})
        began = time.monotonic()
        try:
            result = await self.kinds[job["kind"]](job["request"])
        except asyncio.CancelledError:
            raise
        except Exception as err:
            seconds = round(time.monotonic() - began, 3)
            self.db.execute("UPDATE jobs SET status = 'failed', error = ?, finished = ? WHERE id = ?",
                            (f"{type(err).__name__}: {err}", now_iso(), job_id))
            log.exception("job %d failed after %.1f s", job_id, seconds,
                          extra={"event": "failed", "seconds": seconds, **extra})
            return
        seconds = round(time.monotonic() - began, 3)
        self.db.execute("UPDATE jobs SET status = 'done', result = ?, finished = ? WHERE id = ?",
                        (result, now_iso(), job_id))
        log.info("job %d done in %.1f s", job_id, seconds, extra={"event": "done", "seconds": seconds, **extra})


def echo(seconds: float) -> Kind:
    """A test kind: waits, then returns the request unchanged."""
    async def run(request: str) -> str:
        await asyncio.sleep(seconds)
        return request
    return run