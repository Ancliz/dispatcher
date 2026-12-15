"""How the services are, by voice, against a fake ollama-primer. Every name here is made up."""

import asyncio, logging, time
from datetime import datetime, timedelta

import pytest
from aiohttp import web

from dispatcher.tools import ToolError
from dispatcher.tools.monitoring import Monitoring
from dispatcher.voice import status
from dispatcher.voice.status import LLM, NO_PRIMER, NO_PROMETHEUS, PRIMER_DOWN, PRIMER_OLD, at, length
from support import answer, run_dispatcher, say
from test_monitoring import FakeStack, series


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


@pytest.mark.parametrize("primer, said", [(None, NO_PRIMER), ("down", PRIMER_DOWN), (500, PRIMER_DOWN), (404, PRIMER_OLD), ({"say": {}}, PRIMER_OLD),
                                          ({}, PRIMER_OLD)])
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


def check(monkeypatch, tmp_path, prom, about, target="", primer=None):
    """What's said with Prometheus answering from `prom`, as FakeStack does."""
    stack = FakeStack()
    stack.prom = prom

    async def query(self, promql):
        stack.asked.append(promql)
        found = next((v for k, v in stack.prom.items() if k in promql), [])
        if isinstance(found, Exception):
            raise found
        return [{"metric": s["metric"], "v": float(s["value"][1])} for s in found]
    monkeypatch.setattr(Monitoring, "query", query)

    async def body(d, fake):
        d.monitoring.prometheus = "http://prometheus.invalid"
        if primer is not None:
            async def says(what):
                return primer
            d.status.ask_primer = says
        return await say(d, action="status", about=about, target=target)
    return run_dispatcher(tmp_path, body)


DOWN = {"up == 0": [series(0, job=f"job{n}", host="attic") for n in range(5)]}


def test_the_services(tmp_path, monkeypatch):
    assert check(monkeypatch, tmp_path, DOWN, "services") == (
        "5 problems: job0 on attic isn't answering; job1 on attic isn't answering; job2 on attic isn't answering, and 2 more.")


@pytest.mark.parametrize("prom, said", [({}, "Everything's up."), ({"up == 0": [series(0, job="whisper", host="attic")]},
                                         "1 problem: whisper on attic isn't answering."),
                                        ({"up == 0": ToolError("Prometheus can't be reached (ClientConnectorError)")},
                                         "I can't check: Prometheus can't be reached.")])
def test_one_problem_none_or_no_prometheus(tmp_path, monkeypatch, prom, said):
    assert check(monkeypatch, tmp_path, prom, "services") == said


def test_prometheus_not_set_up_or_too_slow(tmp_path, monkeypatch):
    (tmp_path / "a").mkdir()
    assert ask(tmp_path / "a", "services", "machine") == [NO_PROMETHEUS] * 2
    monkeypatch.setattr(status, "SERVICES_SECONDS", 0.05)

    async def slow(self):
        await asyncio.sleep(5)
    monkeypatch.setattr(Monitoring, "problems", slow)
    (tmp_path / "b").mkdir()
    assert check(monkeypatch, tmp_path / "b", {}, "services") == "I can't check: Prometheus is taking too long."


HOSTS = {"last_over_time(up[": [series(1, host="render-box"), series(1, host="garage")],
         'up{host="render-box"}': [series(1, host="render-box")], 'up{job="nas"}': [series(1, job="nas")],
         "node_boot_time_seconds": [series(time.time() - 3 * 86400)]}


@pytest.mark.parametrize("about, target, said", [
    ("machine", "Render Box", "render-box is up, and has been for 3 days."),
    ("machine", "the render", "render-box is up, and has been for 3 days."),  # "is the render box up?"
    ("machine", "garage", "garage isn't reporting, so it's down or cut off."),
    ("machine", "NAS", "nas is up."), ("machine", "shed", "I don't know a machine called shed."),
    ("machine_restart", "shed", "I don't know a machine called shed."),
    ("machine_restart", "nas", "I can't tell when nas last started.")
])
def test_a_machine(tmp_path, monkeypatch, about, target, said):
    assert check(monkeypatch, tmp_path, HOSTS, about, target) == said


def test_when_a_machine_restarted(tmp_path, monkeypatch):
    said = check(monkeypatch, tmp_path, HOSTS, "machine_restart", "garage")
    assert said.startswith("garage last started at ") and said.endswith(", 3 days ago. It isn't reporting now.")


@pytest.mark.parametrize("prom, primer, said", [
    ({}, ("The model is up.", True), "Everything's up. The model is up. Claude is idle."),
    ({}, ("It isn't reachable.", False), "It isn't reachable. Everything's up. Claude is idle."),
    ({"up == 0": [series(0, job="whisper", host="attic")]}, ("The model is up.", True),
     "1 problem: whisper on attic isn't answering. The model is up. Claude is idle.")
])
def test_a_report_starts_with_what_is_wrong(tmp_path, monkeypatch, prom, primer, said):
    assert check(monkeypatch, tmp_path, prom, "report", primer=primer) == said