"""Following Home Assistant, and speaking there, end to end against a fake Home Assistant. All names are
made up."""

# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false, reportAttributeAccessIssue=false

import asyncio, logging

from dispatcher.house import house
from dispatcher.jobs.kinds import Kind
from dispatcher.jobs.store import Jobs
from dispatcher.service.api import Api
from support import announcements, answer, answered, boom, override, post, projects, request, run_dispatcher, until


def test_options_are_set_when_home_assistant_is_ready(tmp_path):
    async def body(d, fake):
        await until(lambda: fake.calls)
        return fake.calls[0]

    domain, service, data = run_dispatcher(tmp_path, body)
    assert (domain, service, data["entity_id"]) == ("input_select", "set_options", "input_select.claude_updates_to")
    assert data["options"][0] == "Follow me" and "Den" in data["options"]


# Speaking finished jobs

def test_a_finished_job_is_spoken_where_you_last_were(tmp_path):
    async def body(d, fake):
        await until(lambda: d.house.connected)
        await fake.wake("assist_satellite.den")
        await until(lambda: d.jobs.recall("last_satellite") == "assist_satellite.den")
        await fake.change("assist_satellite.den", "idle")  # finished replying, or the answer waits for it
        job_id, _ = d.jobs.add("echo", "the answer")
        await until(lambda: d.jobs.get(job_id)["announced"])
        return fake.calls[-1], d.jobs.get(job_id)

    (domain, service, data), job = run_dispatcher(tmp_path, body, states={"input_select.claude_updates_to": "Follow me"})
    assert (domain, service, data["entity_id"]) == ("media_player", "play_media", "media_player.den")
    assert data["media_content_id"].endswith("message=the%20answer")
    assert job["sink"] == "Den speaker"


def test_the_last_satellite_survives_a_restart(tmp_path):
    async def first(d, fake):
        await until(lambda: d.house.connected)
        await fake.wake("assist_satellite.study")
        await until(lambda: d.jobs.recall("last_satellite"))
    run_dispatcher(tmp_path, first)
    store = Jobs(str(tmp_path / "jobs.db"), {}, 1)
    assert store.recall("last_satellite") == "assist_satellite.study"


def test_a_failed_job_says_so(tmp_path):
    async def body(d, fake):
        await until(lambda: d.house.connected)
        d.jobs.kinds["boom"] = Kind(boom, announce=True)
        job_id, _ = d.jobs.add("boom", "anything")
        await until(lambda: d.jobs.get(job_id)["announced"])
        return fake.calls[-1]

    _, _, data = run_dispatcher(tmp_path, body)
    assert data["data"]["tts_text"] == "Sorry, I couldn't get an answer to that."


def test_unannounced_kinds_stay_quiet(tmp_path):
    async def body(d, fake):
        await until(lambda: d.house.connected)
        await until(lambda: len(fake.calls) == 2)  # set_options on both dropdowns
        job_id, _ = d.jobs.add("redact", "hello")
        await until(lambda: d.jobs.get(job_id)["status"] == "done")
        await asyncio.sleep(0.1)
        return len(fake.calls), d.jobs.get(job_id)["announced"]

    assert run_dispatcher(tmp_path, body) == (2, None)


def test_an_announced_answer_waits_for_the_satellite_to_finish_talking(tmp_path):
    async def body(d, fake):
        await until(lambda: d.house.connected)
        await fake.wake("assist_satellite.study")
        await until(lambda: d.jobs.recall("last_satellite") == "assist_satellite.study")
        await fake.change("assist_satellite.study", "responding")  # the local model is still talking
        job_id, _ = d.jobs.add("think", "why is the sky blue")  # not a voice follow-up, so announced
        await until(lambda: d.jobs.get(job_id)["status"] == "done")
        await asyncio.sleep(0.1)
        while_replying = announcements(fake)
        await fake.change("assist_satellite.study", "idle")
        await until(lambda: d.jobs.get(job_id)["announced"])
        return while_replying, [c[1] for c in announcements(fake)]

    while_replying, said = run_dispatcher(tmp_path, body)
    assert while_replying == [] and said == ["announce"]


# POST /announce

def test_announce_endpoint(tmp_path):
    async def body(d, fake):
        await until(lambda: d.house.connected)
        followed = await post(d, {"message": "dinner's ready"})
        asked = await post(d, {"message": "hi", "sink": "porch_speaker", "title": "x"})
        unknown = await post(d, {"message": "hi", "sink": "Garage"})
        empty = await post(d, {"message": " "})
        return [(r.status, answered(r)) for r in (followed, asked, unknown, empty)], fake.calls[-1]

    responses, last = run_dispatcher(tmp_path, body, states={"input_select.claude_updates_to": "Study"})
    assert responses[0] == (200, {"sink": "Study satellite", "reason": "override"})
    assert responses[1] == (200, {"sink": "Porch speaker", "reason": "asked"})
    assert responses[2][0] == 404 and responses[3][0] == 400
    assert last[0:2] == ("tts", "speak")


def test_an_announcement_falls_back_and_says_so(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="dispatcher")

    async def body(d, fake):
        await until(lambda: d.house.connected)
        d.jobs.remember("last_satellite", "assist_satellite.den")
        fake.failing.add("media_player.den")
        fell_back = await post(d, {"message": "dinner's ready"})
        asked = await post(d, {"message": "hi", "sink": "Den speaker"})
        return (fell_back.status, answered(fell_back)), asked.status, fake.calls[-2]

    fell_back, asked, call = run_dispatcher(tmp_path, body)
    assert fell_back == (200, {"sink": "Den satellite", "reason": "fallback"})
    assert call[0:2] == ("assist_satellite", "announce") and call[2]["entity_id"] == "assist_satellite.den"
    assert asked == 502  # a sink asked for by name isn't swapped for another
    events = {r.event: r for r in caplog.records if hasattr(r, "event")}
    assert events["announce_failed"].sink == "Den speaker"
    assert events["announce_fallback"].sink == "Den satellite" and events["announce_fallback"].failed == "Den speaker"
    assert events["announced"].fell_back_from == "Den speaker"
    assert "announced on Den satellite (fell back from Den speaker)" in caplog.text


def test_announce_without_targets(tmp_path):
    async def body(d, fake):
        r = await post(d, {"message": "hi"})
        return r.status, answered(r)["error"]

    status, error = run_dispatcher(tmp_path, body, targets=None)
    assert status == 503 and "targets.yaml doesn't exist" in error


def test_home_assistant_refusing_is_reported(tmp_path):
    async def body(d, fake):
        await until(lambda: d.house.connected)
        fake.fail = 500
        r = await post(d, {"message": "hi"})
        return r.status

    assert run_dispatcher(tmp_path, body) == 502


# Where updates go

def test_override_by_voice(tmp_path):
    async def body(d, fake):
        await until(lambda: d.house.connected)
        alias, area, back, unknown = [await override(d, t) for t in ("the big speaker", "study", "follow me", "Garage")]
        return [(r.status, answered(r)) for r in (alias, area, back, unknown)], fake.calls

    responses, calls = run_dispatcher(tmp_path, body, states={"input_select.claude_updates_to": "Follow me"})
    assert responses[0] == (200, {"option": "Den speaker", "follow": False})
    assert responses[1] == (200, {"option": "Study", "follow": False})
    assert responses[2] == (200, {"option": "Follow me", "follow": True})
    assert responses[3][0] == 404
    selected = [c[2]["option"] for c in calls if c[1] == "select_option"]
    assert selected == ["Den speaker", "Study", "Follow me"]


def test_a_choice_made_in_home_assistant_is_remembered(tmp_path):
    async def body(d, fake):
        await until(lambda: d.house.connected)
        await fake.change("input_select.claude_updates_to", "Porch speaker")
        await until(lambda: d.jobs.recall("override") == "Porch speaker")
        await fake.change("input_select.claude_updates_to", "unavailable")
        await asyncio.sleep(0.1)
        return d.jobs.recall("override")

    assert run_dispatcher(tmp_path, body, states={"input_select.claude_updates_to": "Follow me"}) == "Porch speaker"


def test_the_override_is_put_back_after_home_assistant_restarts(tmp_path):
    async def first(d, fake):
        await until(lambda: d.house.connected)
        await override(d, "porch speaker")
    run_dispatcher(tmp_path, first, states={"input_select.claude_updates_to": "Follow me"})

    # Home Assistant restarted meanwhile, so the select is back on its first option
    async def second(d, fake):
        await until(lambda: fake.states["input_select.claude_updates_to"] == "Porch speaker")
        return [c[1] for c in fake.calls if c[2]["entity_id"] == "input_select.claude_updates_to"]
    (tmp_path / "private" / "terms.yaml").unlink()
    (tmp_path / "private").rmdir()
    assert run_dispatcher(tmp_path, second, states={"input_select.claude_updates_to": "Follow me"}) == ["set_options", "select_option"]


# The project dropdown

def test_the_project_dropdown_lists_the_notes_projects(tmp_path):
    projects(tmp_path, "homelab", "garden")

    async def body(d, fake):
        await until(lambda: any(c[2]["entity_id"] == "input_select.claude_project" for c in fake.calls))
        return [c[2]["options"] for c in fake.calls if c[2]["entity_id"] == "input_select.claude_project"][0]

    assert run_dispatcher(tmp_path, body) == ["Automatic", "No project", "garden", "homelab"]


def test_the_project_is_put_back_after_home_assistant_restarts(tmp_path):
    projects(tmp_path, "homelab")

    async def first(d, fake):
        await until(lambda: d.house.connected)
        await fake.change("input_select.claude_project", "homelab")
        await until(lambda: d.jobs.recall("project") == "homelab")
    run_dispatcher(tmp_path, first)

    async def second(d, fake):
        await until(lambda: fake.states["input_select.claude_project"] == "homelab")
        return True
    (tmp_path / "private" / "terms.yaml").unlink()
    (tmp_path / "private").rmdir()
    assert run_dispatcher(tmp_path, second)


def test_a_missing_dropdown_is_reported_not_filled(tmp_path, caplog):
    async def body(d, fake):
        del fake.states["input_select.claude_project"]
        await until(lambda: d.house.connected)
        await until(lambda: "claude_project doesn't exist" in caplog.text)
        return [c[2]["entity_id"] for c in fake.calls]

    assert run_dispatcher(tmp_path, body) == ["input_select.claude_updates_to"]

# Asking for a yes, and the switches that ask for more care

def test_a_yes_no_or_nothing_comes_back_to_what_asked(tmp_path):
    async def body(d, fake):
        heard = []

        async def then(answer):
            heard.append(answer)
            return "Okay."
        await until(lambda: d.house.connected)
        alone = d.house.confirm("Restart it?", then)
        await fake.wake("assist_satellite.den")
        await until(lambda: d.jobs.recall("last_satellite") == "assist_satellite.den")
        await fake.change("assist_satellite.den", "idle")
        for n, (answer, fails) in enumerate([("yes", None), ("no", None), (None, None), ("yes", 500)]):
            fake.answer, fake.fail = answer, fails
            assert d.house.confirm("Restart it?", then)
            await until(lambda: len(heard) == n + 1)
        return alone, heard

    assert run_dispatcher(tmp_path, body) == (False, [True, False, None, None])  # one that couldn't be asked is no yes


def test_a_switch_that_cannot_be_read_counts_as_on(tmp_path):
    async def body(d, fake):
        found = [await d.house.switched_on(f"input_boolean.{name}") for name in ("on", "off", "gone", "missing")]
        await fake.stop()
        return [*found, await d.house.switched_on("input_boolean.off")]

    states = {"input_boolean.on": "on", "input_boolean.off": "off", "input_boolean.gone": "unavailable"}
    assert run_dispatcher(tmp_path, body, states=states) == [True, False, True, False, True]

# Conversation mode, turned on and off by the local model

SWITCH = "input_boolean.claude_conversation"


def test_the_local_model_starts_and_ends_a_conversation(tmp_path):
    async def body(d, fake):
        await until(lambda: d.house.connected)
        await fake.wake("assist_satellite.study")
        await until(lambda: d.house.satellites.last())
        on = await answer(d, action="tool", tool="start_conversation")
        talking = d.house.talk.on, d.house.talk.satellite
        again = await answer(d, action="tool", tool="start_conversation")
        await fake.change("assist_satellite.study", "responding")
        await fake.change("assist_satellite.study", "idle")  # the reply has finished
        await until(lambda: any(c[1] == "start_conversation" for c in fake.calls))
        off = await answer(d, action="tool", tool="end_conversation")
        return on, talking, again, off, d.house.talk.on, [c[1] for c in fake.calls if c[0] == "input_boolean"]

    on, talking, again, off, after, switched = run_dispatcher(tmp_path, body, states={SWITCH: "off"}, url="http://dispatcher")
    assert on["speech"].startswith("Conversation mode is on") and again == on
    assert talking == (True, "assist_satellite.study")
    assert off["speech"].startswith("Conversation mode is off") and after is False
    assert switched == ["turn_on", "turn_off"]


def test_a_conversation_that_can_t_start_isn_t_said_to_have_started(tmp_path, monkeypatch):
    monkeypatch.setattr(house, "SWITCH_WAIT", 0.1)

    async def body(d, fake):
        await until(lambda: d.house.connected)
        missing = await answer(d, action="tool", tool="start_conversation")  # no such switch: Home Assistant says nothing
        d.house.talk = None
        return missing, await answer(d, action="tool", tool="start_conversation")

    for reply in run_dispatcher(tmp_path, body, url="http://dispatcher"):
        assert reply["speech"].startswith("That didn't work: conversation mode couldn't be turned on")


def test_the_interrupter_asks_whether_to_stop_a_reply_and_has_it_listen(tmp_path):
    async def body(d, fake):
        await until(lambda: d.house.connected)
        await fake.change("assist_satellite.study", "processing")
        await until(lambda: d.house.satellites.last())
        api = Api(d)

        async def both():
            return answered(await api.talking(request())), answered(await api.interrupted(request()))

        off = await both()
        await fake.change(SWITCH, "on")
        await until(lambda: d.house.talk.on)
        await fake.change("assist_satellite.study", "responding")
        on = await both()
        await fake.change("assist_satellite.study", "idle")
        await until(lambda: any(c[1] == "start_conversation" for c in fake.calls), timeout=0.8)
        d.house.talk = None
        return off, on, await both()

    none = ({"on": False, "satellite": None}, {"listening": False})
    assert run_dispatcher(tmp_path, body, states={SWITCH: "off", "assist_satellite.study": "idle"}, url="http://dispatcher") == (
        none, ({"on": True, "satellite": "assist_satellite.study"}, {"listening": True}), none)