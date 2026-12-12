"""The job queue: the store and its workers."""

# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false, reportAttributeAccessIssue=false

import asyncio, sqlite3, time

import pytest

from dispatcher.jobs import Conflict, JobError, NotFound
from dispatcher.jobs.kinds import Kind, Outcome, echo
from dispatcher.jobs.store import STATUSES, Jobs


async def wait_for(store, job_id, status, timeout=5.0):
    deadline = time.monotonic() + timeout
    while (job := store.get(job_id))["status"] != status:
        assert time.monotonic() < deadline, f"job {job_id} is {job['status']}, not {status}"
        await asyncio.sleep(0.01)
    return job


async def failing(job):
    raise RuntimeError("boom")


fail = Kind(failing)


def add(store, kind, request, thread=None):
    """Add a job and return just its id."""
    return store.add(kind, request, thread)[0]


def test_two_jobs_run_in_parallel(tmp_path):
    async def main():
        store = Jobs(str(tmp_path / "jobs.db"), {"echo": echo(0.3)}, concurrency=2)
        store.start()
        began = time.monotonic()
        a, b = add(store, "echo", "one"), add(store, "echo", "two")
        assert store.get(a)["status"] in ("queued", "running")
        first, second = await wait_for(store, a, "done"), await wait_for(store, b, "done")
        elapsed = time.monotonic() - began
        await store.stop()
        return first, second, elapsed

    first, second, elapsed = asyncio.run(main())
    assert (first["result"], second["result"]) == ("one", "two")
    assert elapsed < 0.55, f"took {elapsed:.2f}s, so the jobs ran one after the other"


def test_concurrency_limits_the_pool(tmp_path):
    async def main():
        store = Jobs(str(tmp_path / "jobs.db"), {"echo": echo(0.3)}, concurrency=1)
        store.start()
        a, b = add(store, "echo", "one"), add(store, "echo", "two")
        await asyncio.sleep(0.1)
        statuses = store.get(a)["status"], store.get(b)["status"]
        await wait_for(store, b, "done")
        await store.stop()
        return statuses

    assert asyncio.run(main()) == ("running", "queued")


def test_a_failing_job_is_marked_failed(tmp_path):
    async def main():
        store = Jobs(str(tmp_path / "jobs.db"), {"fail": fail}, concurrency=1)
        store.start()
        job = await wait_for(store, add(store, "fail", "x"), "failed")
        await store.stop()
        return job

    job = asyncio.run(main())
    assert job["error"] == "RuntimeError: boom"
    assert job["result"] is None and job["finished"]


def test_interrupted_jobs_run_again_on_start(tmp_path):
    path = str(tmp_path / "jobs.db")

    async def interrupt():
        store = Jobs(path, {"echo": echo(10)}, concurrency=1)
        store.start()
        job_id = add(store, "echo", "again")
        await wait_for(store, job_id, "running")
        await store.stop()
        return job_id

    job_id = asyncio.run(interrupt())
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT status FROM jobs WHERE id = ?", [job_id]).fetchone()[0] == "running"

    async def resume():
        store = Jobs(path, {"echo": echo(0)}, concurrency=1)
        store.start()
        job = await wait_for(store, job_id, "done")
        await store.stop()
        return job

    assert asyncio.run(resume())["result"] == "again"


def test_threads(tmp_path):
    async def main():
        store = Jobs(str(tmp_path / "jobs.db"), {"echo": echo(0)}, concurrency=1)
        first = add(store, "echo", "start")
        follow = add(store, "echo", "more", thread=first)
        with pytest.raises(ValueError, match="doesn't exist"):
            add(store, "echo", "lost", thread=999)
        result = store.get(first)["thread"], store.get(follow)["thread"]
        await store.stop()
        return first, result

    first, threads = asyncio.run(main())
    assert threads == (first, first)


def test_latest_and_unknown_kind(tmp_path):
    async def main():
        store = Jobs(str(tmp_path / "jobs.db"), {"echo": echo(0)}, concurrency=1)
        assert store.latest() is None
        store.start()
        done = await wait_for(store, add(store, "echo", "old"), "done")
        newest = add(store, "echo", "new")
        latest, latest_done = store.latest(), store.latest("done")
        with pytest.raises(ValueError, match="unknown kind"):
            add(store, "nope", "x")
        await store.stop()
        return done["id"], newest, latest, latest_done

    done_id, newest, latest, latest_done = asyncio.run(main())
    assert latest["id"] == newest
    assert latest_done["id"] == done_id


def test_the_newest_by_status_and_in_a_project(tmp_path):
    async def main():
        store = Jobs(str(tmp_path / "jobs.db"), {"send": checked(["Fakeware"])}, concurrency=1)
        with pytest.raises(NotFound, match="there's no held job"):
            store.latest_id("held")
        held, _ = store.add("send", "Fakeware", project="homelab")
        store.add("send", "plain")
        result = store.latest_id("held"), store.latest_in_a_project()["id"]
        await store.stop()
        return held, result

    held, result = asyncio.run(main())
    assert result == (held, held)


def test_snapshot(tmp_path):
    async def main():
        store = Jobs(str(tmp_path / "jobs.db"), {"echo": echo(10), "fail": fail}, concurrency=1)
        empty = store.snapshot()
        store.start()
        running = add(store, "echo", "slow")
        add(store, "echo", "waits")
        await wait_for(store, running, "running")
        await asyncio.sleep(0.2)
        busy = store.snapshot()
        await store.stop()
        return empty, busy

    empty, [counts, oldest] = asyncio.run(main())
    assert empty == (dict.fromkeys(STATUSES, 0), {"queued": 0.0, "held": 0.0, "running": 0.0})
    assert counts == {"queued": 1, "held": 0, "running": 1, "done": 0, "failed": 0, "cancelled": 0}
    assert 0.2 <= oldest["queued"] < 2 and 0.2 <= oldest["running"] < 2

# Holding, approving and cancelling. The check stands in for the gateway: it holds anything that
# mentions a word in `banned`, which a test can change to mimic an edited term list.

def checked(banned, seconds=0.0):
    async def run(job):
        await asyncio.sleep(seconds)
        return job["request"].upper()
    return Kind(run, check=lambda request: [w for w in banned if w in request])


def test_a_job_that_mentions_a_held_term_waits(tmp_path):
    async def main():
        store = Jobs(str(tmp_path / "jobs.db"), {"send": checked(["Fakeware"])}, concurrency=1)
        store.start()
        job_id, held = store.add("send", "tune Fakeware")
        await asyncio.sleep(0.05)
        job = store.get(job_id)
        await store.stop()
        return held, job

    held, job = asyncio.run(main())
    assert held == ["Fakeware"]
    assert job["status"] == "held" and job["reason"] == "Fakeware" and job["result"] is None


def test_approving_runs_a_held_job_once(tmp_path):
    async def main():
        store = Jobs(str(tmp_path / "jobs.db"), {"send": checked(["Fakeware"])}, concurrency=1)
        store.start()
        job_id, _ = store.add("send", "tune Fakeware")
        approved = store.approve(job_id)
        done = await wait_for(store, job_id, "done")
        with pytest.raises(Conflict, match="is done, not held"):
            store.approve(job_id)
        with pytest.raises(NotFound):
            store.approve(999)
        other, held = store.add("send", "Fakeware again")
        await store.stop()
        return approved, done, store, other, held

    approved, done, store, other, held = asyncio.run(main())
    assert approved["status"] == "queued" and approved["approved"]
    assert done["result"] == "TUNE FAKEWARE"
    assert held == ["Fakeware"], "approval covers one job, not later ones"


def test_the_check_runs_again_before_the_job_runs(tmp_path):
    banned = []

    async def main():
        store = Jobs(str(tmp_path / "jobs.db"), {"send": checked(banned)}, concurrency=1)
        job_id, held = store.add("send", "tune Fakeware")  # queued: nothing is banned yet
        banned.append("Fakeware")  # then the term list changes before a worker gets to it
        store.start()
        job = await wait_for(store, job_id, "held")
        await store.stop()
        return held, job

    held, job = asyncio.run(main())
    assert held == [] and job["reason"] == "Fakeware" and job["started"] is None


def test_an_approved_job_is_not_held_again(tmp_path):
    banned = ["Fakeware"]

    async def main():
        store = Jobs(str(tmp_path / "jobs.db"), {"send": checked(banned)}, concurrency=1)
        job_id, _ = store.add("send", "tune Fakeware")
        store.approve(job_id)
        banned.append("tune")
        store.start()
        job = await wait_for(store, job_id, "done")
        await store.stop()
        return job

    assert asyncio.run(main())["result"] == "TUNE FAKEWARE"


def test_a_check_that_raises_refuses_the_job(tmp_path):
    def broken(request):
        raise RuntimeError("gateway down")

    async def main():
        store = Jobs(str(tmp_path / "jobs.db"), {"send": Kind(checked([]).run, check=broken)}, concurrency=1)
        with pytest.raises(RuntimeError):
            store.add("send", "anything")
        latest = store.latest()
        await store.stop()
        return latest

    assert asyncio.run(main()) is None, "nothing is saved when the check fails"


def test_a_check_that_raises_before_running_fails_the_job(tmp_path):
    state = {"broken": False}

    def check(request):
        if state["broken"]:
            raise RuntimeError("gateway down")
        return []

    async def main():
        store = Jobs(str(tmp_path / "jobs.db"), {"send": Kind(checked([]).run, check=check)}, concurrency=1)
        job_id, _ = store.add("send", "anything")
        state["broken"] = True
        store.start()
        job = await wait_for(store, job_id, "failed")
        await store.stop()
        return job

    job = asyncio.run(main())
    assert job["error"] == "RuntimeError: gateway down" and job["result"] is None


def test_cancel_queued_and_held_jobs(tmp_path):
    async def main():
        store = Jobs(str(tmp_path / "jobs.db"), {"send": checked(["Fakeware"])}, concurrency=1)
        queued, _ = store.add("send", "plain")
        held, _ = store.add("send", "Fakeware")
        results = [(await store.cancel(queued))["status"], (await store.cancel(held))["status"]]
        with pytest.raises(Conflict, match="is cancelled"):
            await store.cancel(held)
        store.start()
        await asyncio.sleep(0.05)
        after = store.get(queued)
        await store.stop()
        return results, after

    results, after = asyncio.run(main())
    assert results == ["cancelled", "cancelled"]
    assert after["status"] == "cancelled" and after["result"] is None, "a worker skips a cancelled job"


def test_cancel_a_running_job(tmp_path):
    async def main():
        store = Jobs(str(tmp_path / "jobs.db"), {"send": checked([], seconds=10), "echo": echo(0)}, concurrency=1)
        store.start()
        slow, _ = store.add("send", "slow")
        await wait_for(store, slow, "running")
        began = time.monotonic()
        cancelled = await store.cancel(slow)
        took = time.monotonic() - began
        # The worker is free again afterwards
        after = await wait_for(store, add(store, "echo", "next"), "done")
        await store.stop()
        return cancelled, took, after

    cancelled, took, after = asyncio.run(main())
    assert cancelled["status"] == "cancelled" and cancelled["finished"] and took < 1
    assert after["result"] == "next"


def test_stopping_the_service_is_not_a_cancel(tmp_path):
    async def main():
        store = Jobs(str(tmp_path / "jobs.db"), {"send": checked([], seconds=10)}, concurrency=1)
        store.start()
        job_id, _ = store.add("send", "slow")
        await wait_for(store, job_id, "running")
        await store.stop()
        return job_id

    job_id = asyncio.run(main())
    with sqlite3.connect(str(tmp_path / "jobs.db")) as db:
        assert db.execute("SELECT status FROM jobs WHERE id = ?", [job_id]).fetchone()[0] == "running"


def test_latest_with_several_statuses(tmp_path):
    async def main():
        store = Jobs(str(tmp_path / "jobs.db"), {"send": checked(["Fakeware"])}, concurrency=1)
        held, _ = store.add("send", "Fakeware")
        queued, _ = store.add("send", "plain")
        result = store.latest("held")["id"], store.latest("queued", "held")["id"], store.latest("done")
        await store.stop()
        return held, queued, result

    held, queued, result = asyncio.run(main())
    assert result == (held, queued, None)


def test_an_older_database_gets_the_new_columns(tmp_path):
    path = str(tmp_path / "jobs.db")
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TABLE jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, thread INTEGER NOT NULL,
                      kind TEXT NOT NULL, status TEXT NOT NULL, request TEXT NOT NULL, result TEXT, error TEXT,
                      created TEXT NOT NULL, started TEXT, finished TEXT)""")
        db.execute("INSERT INTO jobs (thread, kind, status, request, created) VALUES (1, 'echo', 'done', 'old', 'x')")

    async def main():
        store = Jobs(path, {"echo": echo(0)}, concurrency=1)
        job = store.get(1)
        await store.stop()
        return job

    job = asyncio.run(main())
    assert job["reason"] is None and job["approved"] is None and job["request"] == "old"


def test_snapshot_ages_held_jobs(tmp_path):
    async def main():
        store = Jobs(str(tmp_path / "jobs.db"), {"send": checked(["Fakeware"])}, concurrency=1)
        store.add("send", "Fakeware")
        await asyncio.sleep(0.2)
        counts, oldest = store.snapshot()
        await store.stop()
        return counts, oldest

    counts, oldest = asyncio.run(main())
    assert counts["held"] == 1 and 0.2 <= oldest["held"] < 2


# A kind's outcome, and its expected failures

def test_outcome_and_job_error(tmp_path, caplog):
    async def answers(job):
        return Outcome("full answer", "short answer")

    async def unreachable(job):
        raise JobError("cannot reach the Claude API")

    async def main():
        store = Jobs(str(tmp_path / "jobs.db"), {"ask": Kind(answers), "down": Kind(unreachable)}, 1)
        store.start()
        ok, _ = store.add("ask", "q")
        bad, _ = store.add("down", "q")
        while store.get(bad)["status"] != "failed":
            await asyncio.sleep(0.01)
        result = store.get(ok), store.get(bad)
        await store.stop()
        return result

    ok, bad = asyncio.run(main())
    assert (ok["result"], ok["say"]) == ("full answer", "short answer")
    assert bad["error"] == "cannot reach the Claude API"
    assert not any(r.exc_info for r in caplog.records if "failed" in r.getMessage())


def test_a_kind_is_given_its_job(tmp_path):
    async def run(job):
        return f"{job['id']} {job['kind']} {job['status']} {job['project']} {job['request']}"

    async def main():
        store = Jobs(str(tmp_path / "jobs.db"), {"look": Kind(run)}, 1)
        store.start()
        job_id, _ = store.add("look", "at me", project="homelab")
        while store.get(job_id)["status"] != "done":
            await asyncio.sleep(0.01)
        result = store.get(job_id)["result"]
        await store.stop()
        return result

    assert asyncio.run(main()) == "1 look running homelab at me"