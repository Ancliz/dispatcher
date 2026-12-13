"""Plugins: one adds a job kind, voice actions and a tool with no change to the core, and one that fails to load
or start is logged and left out, with the service running on."""

# pyright: reportOptionalSubscript=false

import logging

import pytest

import sample_plugin
from dispatcher.cli.serve import names, parser
from dispatcher.cli.defaults import defaults
from dispatcher.service.api import Api
from dispatcher.voice.replies import PLUGIN_FAILED, TOOL_NOTE
from support import answer, answered, request, run_dispatcher, say, until


@pytest.fixture
def broken_plugins(tmp_path, monkeypatch):
    """Modules that fail in each way a plugin can: no setup, setup raising, a taken name, starting and
    stopping raising, and returning the wrong thing."""
    folder = tmp_path / "modules"
    folder.mkdir()
    (folder / "no_setup.py").write_text("x = 1\n")
    (folder / "raises.py").write_text("def setup(ctx):\n    raise RuntimeError('setup broke')\n")
    (folder / "takes_echo.py").write_text(
        "from dispatcher.jobs.kinds import Kind\n"
        "def setup(ctx):\n    ctx.add_kind('fine', Kind(None))\n    ctx.add_kind('echo', Kind(None))\n")
    (folder / "takes_ask.py").write_text("def setup(ctx):\n    ctx.add_action('ask', None)\n")
    (folder / "takes_list_jobs.py").write_text(
        "from dispatcher.tools import Tool\n"
        "def setup(ctx):\n    ctx.add_tool(Tool('list_jobs', 'mine', None))\n")
    (folder / "bad_tool_name.py").write_text(
        "from dispatcher.tools import Tool\n"
        "def setup(ctx):\n    ctx.add_tool(Tool('list jobs!', 'mine', None))\n")
    (folder / "wrong_type.py").write_text("def setup(ctx):\n    return 'a plugin'\n")
    (folder / "bad_start.py").write_text(
        "from dispatcher.plugins.context import Plugin\n"
        "class P(Plugin):\n    async def start(self):\n        raise RuntimeError('start broke')\n"
        "def setup(ctx):\n    return P()\n")
    (folder / "bad_stop.py").write_text(
        "from dispatcher.plugins.context import Plugin\n"
        "class P(Plugin):\n    async def stop(self):\n        raise RuntimeError('stop broke')\n"
        "def setup(ctx):\n    return P()\n")
    monkeypatch.syspath_prepend(str(folder))


def test_a_plugin_adds_a_kind_and_voice_actions(tmp_path):
    sample_plugin.events.clear()

    async def body(d, fake):
        response = await Api(d).add_job(request({"kind": "shout", "request": "hello there"}))
        job_id = answered(response)["id"]
        await until(lambda: d.jobs.get(job_id)["status"] == "done")
        hello = await say(d, action="hello", target="Robin")
        broken = await say(d, action="broken")
        health = answered(await Api(d).health(request()))
        greeted = await answer(d, action="tool", tool="greet", input={"name": "Robin"})
        return d.jobs.get(job_id)["result"], hello, broken, health["plugins"], list(sample_plugin.events), greeted

    result, hello, broken, plugins, events, greeted = run_dispatcher(tmp_path, body, plugins=["sample_plugin"])
    assert greeted == {"speech": "Hello, Robin.", "note": TOOL_NOTE}
    assert result == "HELLO THERE"
    assert hello == "Hello from sample_plugin, Robin."
    assert broken == PLUGIN_FAILED
    assert plugins == ["sample_plugin"]
    assert events == ["start"]
    assert sample_plugin.events == ["start", "stop"]
    assert (tmp_path / "plugins" / "sample_plugin").is_dir()


def test_without_plugins_the_service_is_unchanged(tmp_path):
    async def body(d, fake):
        return sorted(d.jobs.kinds), sorted(d.voice.actions), answered(await Api(d).health(request()))["plugins"]

    kinds, actions, plugins = run_dispatcher(tmp_path, body)
    assert kinds == ["echo", "quick", "redact", "think"]
    assert "hello" not in actions and plugins == []


def test_a_plugin_that_fails_is_left_out(tmp_path, broken_plugins, caplog):
    caplog.set_level(logging.INFO)
    sample_plugin.events.clear()
    plugins = ["missing_module", "no_setup", "raises", "takes_echo", "takes_ask", "takes_list_jobs", "bad_tool_name",
               "wrong_type", "bad_start", "bad_stop", "sample_plugin"]

    async def body(d, fake):
        return (list(d.plugins.loaded), list(d.plugins.started), sorted(d.jobs.kinds),
                await say(d, action="hello"))

    loaded, started, kinds, hello = run_dispatcher(tmp_path, body, plugins=plugins)
    assert loaded == ["bad_start", "bad_stop", "sample_plugin"]
    assert started == ["bad_stop", "sample_plugin"]
    assert "fine" not in kinds  # nothing from a plugin that failed part way joins
    assert hello == "Hello from sample_plugin, you."
    failed = {r.plugin: r.reason for r in caplog.records if getattr(r, "event", None) == "plugin_failed"}
    assert set(failed) == {"missing_module", "no_setup", "raises", "takes_echo", "takes_ask", "takes_list_jobs",
                           "bad_tool_name", "wrong_type"}
    assert "already a kind of job called 'echo'" in failed["takes_echo"]
    assert "already a tool called 'list_jobs'" in failed["takes_list_jobs"]
    assert "isn't a tool name" in failed["bad_tool_name"]
    assert "already a voice action called 'ask'" in failed["takes_ask"]
    assert "setup broke" in failed["raises"]
    events = [getattr(r, "event", None) for r in caplog.records]
    assert "plugin_start_failed" in events and "plugin_stop_failed" in events


def test_plugins_are_named_in_the_environment(monkeypatch):
    monkeypatch.setenv("DISPATCH_PLUGINS", " desktop, ,claude_code ")
    assert parser(defaults()).parse_args([]).plugins == ["desktop", "claude_code"]
    assert parser(defaults()).parse_args(["--plugins", "a,b"]).plugins == ["a", "b"]
    assert names("") == []


def test_a_plugin_claims_the_questions_that_are_its_own(tmp_path, caplog):
    caplog.set_level(logging.INFO)

    async def body(d, fake):
        more_before = await say(d, action="more")
        mine = await say(d, action="ask", request="sample: the lamp")
        more_after = await say(d, action="more")
        theirs = await answer(d, action="ask", request="what's the tallest mountain?")
        broken = await answer(d, action="ask", request="boom goes the question")
        return more_before, mine, more_after, theirs, broken, [j["request"] for j in d.jobs.recent(10)]

    more_before, mine, more_after, theirs, broken, jobs = run_dispatcher(tmp_path, body, plugins=["sample_plugin"])
    assert more_before == "There's nothing to follow up yet."
    assert mine == "Sample has the lamp." and more_after == "More from sample."
    # Questions the plugin leaves, or whose claim raises, go to Claude as usual
    assert theirs["note"] and broken["note"]
    assert sorted(jobs) == ["boom goes the question", "what's the tallest mountain?"]
    assert any(getattr(r, "event", None) == "plugin_claim_failed" for r in caplog.records)