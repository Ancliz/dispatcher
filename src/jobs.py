"""The job queue: jobs are kept in SQLite and run by a pool of asyncio workers.

A job is saved before it's run, so nothing is lost if the service stops. Jobs that were running when
it stopped are queued again when it starts. A job whose kind finds a reason to hold it (such as
mentioning the home's architecture) waits as 'held' until it's approved or cancelled.
"""

import asyncio, logging, sqlite3, time
from collections.abc import Callable, Coroutine
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import Any

log = logging.getLogger("dispatcher.jobs")

STATUSES = ("queued", "held", "running", "done", "failed", "cancelled")

# The id of the job a kind is running for, so a kind can report something before it finishes
current_job: ContextVar[int] = ContextVar("current_job")


@dataclass(frozen=True)
class Outcome:
    """What a kind can return instead of plain text: the full result, and a short line to speak. A kind
    that sends text out of the house also gives what it sent and got back, redacted, so a follow-up in
    the same thread can send them again exactly."""
    result: str
    say: str | None = None
    sent: str | None = None
    reply: str | None = None


@dataclass(frozen=True)
class Kind:
    """What a kind of job does. `run` takes the request text and returns the result, as text or an
    Outcome; raising fails the job. `check`, if set, returns what the job should be held for (empty to go ahead), and is asked
    when the job is added and again just before it runs, unless it was approved. Raising from it
    refuses the job when it's added and fails it when it's about to run. `announce` passes each job that
    ends done or failed to the store's `on_finish`."""
    run: Callable[[str], Coroutine[Any, Any, str | Outcome]]
    check: Callable[[str], list[str]] | None = None
    announce: bool = False  # whether a finished (done or failed) job is spoken


class JobError(Exception):
    """An expected way for a job to fail, such as an unreachable service. Logged without a traceback."""


class NotFound(LookupError):
    pass


class Conflict(ValueError):
    """The job isn't in a state that allows this."""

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
    finished TEXT,
    reason TEXT,
    approved TEXT,
    say TEXT,
    sink TEXT,
    announced TEXT,
    project TEXT,
    sent TEXT,
    reply TEXT
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs (status, id);
CREATE TABLE IF NOT EXISTS state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated TEXT NOT NULL
)
"""

# Columns added after the first release, for databases made before them
ADDED_COLUMNS = {"reason": "TEXT", "approved": "TEXT", "say": "TEXT", "sink": "TEXT", "announced": "TEXT",
                 "project": "TEXT", "sent": "TEXT", "reply": "TEXT"}


def now_iso() -> str:
    """Local time with its UTC offset, e.g. 2026-12-01T23:23:26.448+11:00."""
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


class Jobs:
    """The store and the worker pool. Every method runs on the event loop's thread."""

    def __init__(self, path: str, kinds: dict[str, Kind], concurrency: int,
                 on_finish: Callable[[dict[str, Any]], None] | None = None):
        self.kinds = kinds
        self.on_finish = on_finish
        self.concurrency = concurrency
        self.db = sqlite3.connect(path, isolation_level=None)  # autocommit; each statement is atomic
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        have = {row["name"] for row in self.db.execute("PRAGMA table_info(jobs)")}
        for column, kind in ADDED_COLUMNS.items():
            if column not in have:
                self.db.execute(f"ALTER TABLE jobs ADD COLUMN {column} {kind}")
        self.queue: asyncio.Queue[int] = asyncio.Queue()
        self.workers: list[asyncio.Task[None]] = []
        self.running: dict[int, asyncio.Task[str | Outcome]] = {}  # job id -> the kind's task, so it can be cancelled
        self.cancelling: set[int] = set()

    def get(self, job_id: int) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM jobs WHERE id = ?", [job_id]).fetchone()
        return dict(row) if row else None

    def remember(self, key: str, value: str) -> None:
        """Keep a small value, such as the satellite last spoken to, across restarts."""
        self.db.execute("INSERT INTO state (key, value, updated) VALUES (?, ?, ?) "
                        "ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated = excluded.updated",
                        (key, value, now_iso()))

    def recall(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM state WHERE key = ?", [key]).fetchone()
        return row["value"] if row else None

    def announced(self, job_id: int, sink: str) -> None:
        """Note where a job's answer was spoken."""
        self.db.execute("UPDATE jobs SET sink = ?, announced = ? WHERE id = ?", (sink, now_iso(), job_id))

    def latest_answered(self, kinds: tuple[str, ...]) -> dict[str, Any] | None:
        """The newest done job of one of `kinds`."""
        marks = ", ".join("?" * len(kinds))
        row = self.db.execute(f"SELECT * FROM jobs WHERE status = 'done' AND kind IN ({marks}) ORDER BY id DESC LIMIT 1",
                              kinds).fetchone()
        return dict(row) if row else None

    def earlier(self, job_id: int) -> list[dict[str, Any]]:
        """The jobs before this one in its thread that were answered, with what was sent and got back,
        oldest first."""
        return [dict(row) for row in self.db.execute(
            "SELECT * FROM jobs WHERE thread = (SELECT thread FROM jobs WHERE id = ?) AND id < ? "
            "AND status = 'done' AND sent IS NOT NULL AND reply IS NOT NULL ORDER BY id", (job_id, job_id))]

    def latest(self, *statuses: str) -> dict[str, Any] | None:
        """The newest job, or the newest with one of `statuses`."""
        if not statuses:
            row = self.db.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 1").fetchone()
        else:
            marks = ", ".join("?" * len(statuses))
            row = self.db.execute(f"SELECT * FROM jobs WHERE status IN ({marks}) ORDER BY id DESC LIMIT 1",
                                  statuses).fetchone()
        return dict(row) if row else None

    def snapshot(self) -> tuple[dict[str, int], dict[str, float]]:
        """For metrics: how many jobs have each status, and in seconds how long the oldest queued job has
        waited, the oldest held job has waited for approval, and the oldest running job has run."""
        counts: dict[str, int] = dict.fromkeys(STATUSES, 0)
        for status, count in self.db.execute("SELECT status, count(*) FROM jobs GROUP BY status"):
            counts[status] = count
        # Compared as times, not strings, so a daylight-saving change in the offsets can't confuse them
        now = datetime.now().astimezone()
        age = lambda rows: max(((now - datetime.fromisoformat(r[0])).total_seconds() for r in rows), default=0.0)
        oldest = {
            "queued": age(self.db.execute("SELECT created FROM jobs WHERE status = 'queued' ORDER BY id LIMIT 1")),
            "held": age(self.db.execute("SELECT created FROM jobs WHERE status = 'held' ORDER BY id LIMIT 1")),
            "running": age(self.db.execute("SELECT started FROM jobs WHERE status = 'running'"))
        }
        return counts, oldest

    def add(self, kind: str, request: str, thread: int | None = None, project: str | None = None) -> tuple[int, list[str]]:
        """Save a job and queue it, or hold it if its kind's check finds a reason to. Returns the id and
        what it's held for (empty if queued). A job without a thread starts its own, named by its id.
        `project` is the notes project it belongs to, if any. Anything the check raises is passed on,
        and nothing is saved."""
        if kind not in self.kinds:
            raise ValueError(f"unknown kind {kind!r}; known kinds are {', '.join(sorted(self.kinds))}")
        if thread is not None and self.get(thread) is None:
            raise ValueError(f"thread {thread} doesn't exist")
        check = self.kinds[kind].check
        held = check(request) if check else []
        self.db.execute("BEGIN")
        try:
            job_id = self.db.execute(
                "INSERT INTO jobs (thread, kind, status, request, created, reason, project) "
                "VALUES (coalesce(?, 0), ?, ?, ?, ?, ?, ?)",
                (thread, kind, "held" if held else "queued", request, now_iso(), ", ".join(held) or None, project)).lastrowid
            assert job_id is not None
            if thread is None:
                self.db.execute("UPDATE jobs SET thread = id WHERE id = ?", [job_id])
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        if held:
            self.log_held(job_id, kind, held)
        else:
            self.queue.put_nowait(job_id)
            log.info("queued job %d (%s%s)", job_id, kind, f", {project}" if project else "",
                     extra={"event": "queued", "job": job_id, "kind": kind, **({"project": project} if project else {})})
        return job_id, held

    def log_held(self, job_id: int, kind: str, held: list[str]) -> None:
        # The terms are the user's own architecture list; logging them locally is the audit trail
        log.info("held job %d (%s) for mentioning %s", job_id, kind, ", ".join(held),
                 extra={"event": "held", "job": job_id, "kind": kind, "terms": len(held)})

    def approve(self, job_id: int) -> dict[str, Any]:
        """Queue one held job. It won't be held again for what it mentions."""
        job = self.get(job_id)
        if job is None:
            raise NotFound(f"job {job_id} doesn't exist")
        approved = self.db.execute("UPDATE jobs SET status = 'queued', approved = ? WHERE id = ? AND status = 'held'",
                                   (now_iso(), job_id)).rowcount
        if not approved:
            raise Conflict(f"job {job_id} is {job['status']}, not held")
        self.queue.put_nowait(job_id)
        log.warning("approved job %d (%s), which mentions %s", job_id, job["kind"], job["reason"],
                    extra={"event": "approved", "job": job_id, "kind": job["kind"]})
        job = self.get(job_id)
        assert job is not None
        return job

    async def cancel(self, job_id: int) -> dict[str, Any]:
        """Cancel one job that's queued, held or running. A running job is stopped before this returns."""
        job = self.get(job_id)
        if job is None:
            raise NotFound(f"job {job_id} doesn't exist")
        if job["status"] == "running" and job_id in self.running:
            task = self.running[job_id]
            self.cancelling.add(job_id)
            task.cancel()
            await asyncio.wait([task])
        elif self.db.execute("UPDATE jobs SET status = 'cancelled', finished = ? WHERE id = ? AND status IN ('queued', 'held')",
                             (now_iso(), job_id)).rowcount:
            log.info("cancelled job %d (%s), which was %s", job_id, job["kind"], job["status"],
                     extra={"event": "cancelled", "job": job_id, "kind": job["kind"], "was": job["status"]})
        else:
            raise Conflict(f"job {job_id} is {job['status']}, so it can't be cancelled")
        job = self.get(job_id)
        assert job is not None
        return job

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
        kind = self.kinds.get(job["kind"])
        if kind is None:
            self.finish(job_id, "failed", error=f"kind {job['kind']!r} no longer exists")
            log.error("job %d failed: its kind %s no longer exists", job_id, job["kind"], extra={"event": "failed", **extra})
            return
        # Checked again: the term list may have changed since the job was added
        if kind.check and not job["approved"]:
            try:
                held = kind.check(job["request"])
            except Exception as err:
                self.finish(job_id, "failed", error=f"{type(err).__name__}: {err}")
                log.error("job %d failed its check: %s", job_id, err, extra={"event": "failed", "seconds": 0, **extra})
                return
            if held:
                self.db.execute("UPDATE jobs SET status = 'held', started = NULL, reason = ? WHERE id = ?",
                                (", ".join(held), job_id))
                self.log_held(job_id, job["kind"], held)
                return
        # Time spent held, waiting for approval, isn't time in the queue
        waited = round((datetime.fromisoformat(job["started"])
                        - datetime.fromisoformat(job["approved"] or job["created"])).total_seconds(), 3)
        log.info("running job %d (%s) after %.1f s queued", job_id, job["kind"], waited,
                 extra={"event": "running", "waited": waited, **extra})
        began = time.monotonic()
        # The task keeps a copy of the context, with this job's id in it
        token = current_job.set(job_id)
        task = asyncio.create_task(kind.run(job["request"]))
        current_job.reset(token)
        self.running[job_id] = task
        try:
            result = await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if job_id not in self.cancelling or (current is not None and current.cancelling()):
                raise  # the service is stopping, so the job stays 'running' and runs again on start
            seconds = round(time.monotonic() - began, 3)
            self.finish(job_id, "cancelled")
            log.info("cancelled job %d (%s) after %.1f s running", job_id, job["kind"], seconds,
                     extra={"event": "cancelled", "seconds": seconds, "was": "running", **extra})
            return
        except JobError as err:
            seconds = round(time.monotonic() - began, 3)
            self.finish(job_id, "failed", error=str(err))
            log.error("job %d failed after %.1f s: %s", job_id, seconds, err,
                      extra={"event": "failed", "seconds": seconds, **extra})
            return
        except Exception as err:
            seconds = round(time.monotonic() - began, 3)
            self.finish(job_id, "failed", error=f"{type(err).__name__}: {err}")
            log.exception("job %d failed after %.1f s", job_id, seconds,
                          extra={"event": "failed", "seconds": seconds, **extra})
            return
        finally:
            self.running.pop(job_id, None)
            self.cancelling.discard(job_id)
        seconds = round(time.monotonic() - began, 3)
        outcome = result if isinstance(result, Outcome) else Outcome(result)
        self.finish(job_id, "done", result=outcome.result, say=outcome.say)
        if outcome.sent is not None:
            self.db.execute("UPDATE jobs SET sent = ?, reply = ? WHERE id = ?", (outcome.sent, outcome.reply, job_id))
        log.info("job %d done in %.1f s", job_id, seconds, extra={"event": "done", "seconds": seconds, **extra})

    def finish(self, job_id: int, status: str, result: str | None = None, error: str | None = None,
               say: str | None = None) -> None:
        self.db.execute("UPDATE jobs SET status = ?, result = ?, say = ?, error = ?, finished = ? WHERE id = ?",
                        (status, result, say, error, now_iso(), job_id))
        if self.on_finish is None or status not in ("done", "failed"):
            return
        job = self.get(job_id)
        assert job is not None
        kind = self.kinds.get(job["kind"])
        if kind is not None and kind.announce:
            try:
                self.on_finish(job)
            except Exception:
                log.exception("couldn't pass on finished job %d", job_id, extra={"event": "finish_hook_failed", "job": job_id})


def echo(seconds: float) -> Kind:
    """A test kind: waits, then returns the request unchanged. Its result is announced, so it tests
    the whole path to a speaker without Claude."""
    async def run(request: str) -> str:
        await asyncio.sleep(seconds)
        return request
    return Kind(run, announce=True)