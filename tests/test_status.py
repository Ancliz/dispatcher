"""How the services are, by voice, against a fake ollama-primer. Every name here is made up."""

import logging
from datetime import datetime, timedelta

import pytest
from aiohttp import web

from dispatcher.voice.status import LLM, NO_PRIMER, PRIMER_DOWN, at, length
from support import answer, run_dispatcher, say


def ask(tmp_path, *abouts, primer=None, jobs=(), target=""):
    """What's said for each of `abouts`, with `jobs` in the store: (kind, status, seconds since it started, seconds
    it took). `primer` is its /status: a body, a status code, or None for not set up."""
    async def body(d, fake):
        async def status(request):
            return web.json_response(primer) if isinstance(primer, dict) else web.Response(status=int(str(primer)), text="no")
        app = web.Application()
        app.router.add_get("/status", status)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        if primer is not None:
            d.status.primer = f"http://127.0.0.1:{runner.addresses[0][1]}" if primer != "down" else "http://127.0.0.1:9"
        now = datetime.now().astimezone()
        for kind, state, ago, took in jobs:
            began = now - timedelta(seconds=ago)
            d.jobs.db.execute("INSERT INTO jobs (thread, kind, status, request, created, started, finished) VALUES (1, ?, ?, 'x', ?, ?, ?)",
                              (kind, state, began.isoformat(), None if state in ("queued", "held") else began.isoformat(),
                               (began + timedelta(seconds=took)).isoformat() if took else None))
        try:
            return [await say(d, action="status", about=about, target=target) for about in abouts]
        finally:
            await runner.cleanup()
    return run_dispatcher(tmp_path, body)


SAYS = {"say": {what: f"The primer on {what}." for what in LLM.values()}}


def test_the_model_is_what_the_primer_says(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    assert ask(tmp_path, *LLM, primer=SAYS) == [f"The primer on {what}." for what in LLM.values()]
    asked = [r for r in caplog.records if getattr(r, "event", "") == "status_asked"]
    assert [getattr(r, "about") for r in asked] == list(LLM)


@pytest.mark.parametrize("primer, said", [(None, NO_PRIMER), ("down", PRIMER_DOWN), (404, PRIMER_DOWN), ({"say": {}}, PRIMER_DOWN),
                                          ({}, PRIMER_DOWN)])
def test_without_the_primer_it_says_so(tmp_path, primer, said):
    assert ask(tmp_path, "llm", primer=primer) == [said]


def test_is_it_thinking_mentions_claude_if_it_is_working(tmp_path):
    assert ask(tmp_path, "thinking", primer=SAYS) == ["The primer on doing."]


def test_is_it_thinking_with_claude_working(tmp_path):
    assert ask(tmp_path, "thinking", primer=SAYS, jobs=[("think", "running", 5, 0)]) == [
        "The primer on doing. Claude is working too."]


ASKED = ("claude", "claude_last", "claude_running", "waiting")


@pytest.mark.parametrize("jobs, said", [
    ([], ["Claude is idle.", "Claude hasn't had a job yet.", "Claude isn't working on anything.", "Nothing's waiting for you."]),
    ([("echo", "running", 50, 0), ("redact", "done", 40, 1)],
     ["Claude is idle.", "Claude hasn't had a job yet.", "Claude isn't working on anything.", "Nothing's waiting for you."]),
    ([("quick", "done", 500, 8), ("think", "running", 120, 0), ("quick", "queued", 1, 0)],
     ["Claude is working on a think question for 2 minutes. 1 more is waiting to start.", None, "2 minutes so far.", "Nothing's waiting for you."]),
    ([("claude_code", "running", 300, 0), ("quick", "running", 4, 0)],
     ["Claude is working on something for Claude Code for 5 minutes and on a quick question for 4 seconds.", None, "5 minutes so far.",
      "Nothing's waiting for you."]),
    ([("think", "failed", 10, 3)], ["Claude is idle.", "Claude's last job was a think question. It started just now. It failed after "
      "3 seconds.", "Claude isn't working on anything. Its last job took 3 seconds.", "Nothing's waiting for you."]),
    ([("quick", "held", 60, 0)], ["Claude is idle. One question is waiting for you to say send it anyway.",
      "Claude hasn't had a job yet.", "Claude isn't working on anything.", "One question is waiting for you to say send it anyway."])
])
def test_claude(tmp_path, jobs, said):
    got = ask(tmp_path, *ASKED, jobs=jobs)
    assert [g if s is not None else None for g, s in zip(got, said)] == said
    if said[1] is None:
        assert got[1].endswith("It's still going.")


def test_an_unknown_question_and_local_only(tmp_path):
    async def body(d, fake):
        d.house.local_only = True
        return [await answer(d, action="status", about=a) for a in ("claude", "weather")]
    assert run_dispatcher(tmp_path, body) == [{"speech": "Claude is idle."}, {"speech": "I don't know how to check that."}]


def test_times_in_words():
    now = datetime.now()
    assert [length(s) for s in (0.3, 1, 45, 60, 5400, 200000)] == ["under a second", "1 second", "45 seconds", "1 minute", "2 hours", "2 days"]
    assert at(now.timestamp()) == "just now"
    earlier = now - timedelta(days=2)
    assert at(earlier.timestamp()) == f"at {earlier.hour}:{earlier:%M} on {earlier:%A}, 2 days ago"