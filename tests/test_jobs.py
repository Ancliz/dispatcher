import asyncio, sqlite3, time

import pytest

import jobs


async def wait_for(store, job_id, status, timeout=5.0):
    deadline = time.monotonic() + timeout
    while (job := store.get(job_id))["status"] != status:
        assert time.monotonic() < deadline, f"job {job_id} is {job['status']}, not {status}"
        await asyncio.sleep(0.01)
    return job


async def fail(request):
    raise RuntimeError("boom")


def test_two_jobs_run_in_parallel(tmp_path):
    async def main():
        store = jobs.Jobs(str(tmp_path / "jobs.db"), {"echo": jobs.echo(0.3)}, concurrency=2)
        store.start()
        began = time.monotonic()
        a, b = store.add("echo", "one"), store.add("echo", "two")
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
        store = jobs.Jobs(str(tmp_path / "jobs.db"), {"echo": jobs.echo(0.3)}, concurrency=1)
        store.start()
        a, b = store.add("echo", "one"), store.add("echo", "two")
        await asyncio.sleep(0.1)
        statuses = store.get(a)["status"], store.get(b)["status"]
        await wait_for(store, b, "done")
        await store.stop()
        return statuses

    assert asyncio.run(main()) == ("running", "queued")


def test_a_failing_job_is_marked_failed(tmp_path):
    async def main():
        store = jobs.Jobs(str(tmp_path / "jobs.db"), {"fail": fail}, concurrency=1)
        store.start()
        job = await wait_for(store, store.add("fail", "x"), "failed")
        await store.stop()
        return job

    job = asyncio.run(main())
    assert job["error"] == "RuntimeError: boom"
    assert job["result"] is None and job["finished"]


def test_interrupted_jobs_run_again_on_start(tmp_path):
    path = str(tmp_path / "jobs.db")

    async def interrupt():
        store = jobs.Jobs(path, {"echo": jobs.echo(10)}, concurrency=1)
        store.start()
        job_id = store.add("echo", "again")
        await wait_for(store, job_id, "running")
        await store.stop()
        return job_id

    job_id = asyncio.run(interrupt())
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT status FROM jobs WHERE id = ?", [job_id]).fetchone()[0] == "running"

    async def resume():
        store = jobs.Jobs(path, {"echo": jobs.echo(0)}, concurrency=1)
        store.start()
        job = await wait_for(store, job_id, "done")
        await store.stop()
        return job

    assert asyncio.run(resume())["result"] == "again"


def test_threads(tmp_path):
    async def main():
        store = jobs.Jobs(str(tmp_path / "jobs.db"), {"echo": jobs.echo(0)}, concurrency=1)
        first = store.add("echo", "start")
        follow = store.add("echo", "more", thread=first)
        with pytest.raises(ValueError, match="doesn't exist"):
            store.add("echo", "lost", thread=999)
        result = store.get(first)["thread"], store.get(follow)["thread"]
        await store.stop()
        return first, result

    first, threads = asyncio.run(main())
    assert threads == (first, first)


def test_latest_and_unknown_kind(tmp_path):
    async def main():
        store = jobs.Jobs(str(tmp_path / "jobs.db"), {"echo": jobs.echo(0)}, concurrency=1)
        assert store.latest() is None
        store.start()
        done = await wait_for(store, store.add("echo", "old"), "done")
        newest = store.add("echo", "new")
        latest, latest_done = store.latest(), store.latest("done")
        with pytest.raises(ValueError, match="unknown kind"):
            store.add("nope", "x")
        await store.stop()
        return done["id"], newest, latest, latest_done

    done_id, newest, latest, latest_done = asyncio.run(main())
    assert latest["id"] == newest
    assert latest_done["id"] == done_id

def test_snapshot(tmp_path):
    async def main():
        store = jobs.Jobs(str(tmp_path / "jobs.db"), {"echo": jobs.echo(10), "fail": fail}, concurrency=1)
        empty = store.snapshot()
        store.start()
        running = store.add("echo", "slow")
        store.add("echo", "waits")
        await wait_for(store, running, "running")
        await asyncio.sleep(0.2)
        busy = store.snapshot()
        await store.stop()
        return empty, busy

    empty, [counts, oldest] = asyncio.run(main())
    assert empty == (dict.fromkeys(jobs.STATUSES, 0), {"queued": 0.0, "running": 0.0})
    assert counts == {"queued": 1, "held": 0, "running": 1, "done": 0, "failed": 0}
    assert 0.2 <= oldest["queued"] < 2 and 0.2 <= oldest["running"] < 2