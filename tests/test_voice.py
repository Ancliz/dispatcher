"""The voice commands, end to end against a fake Home Assistant. All names are made up."""

# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false, reportAttributeAccessIssue=false

import asyncio, json, os
from types import SimpleNamespace as NS

from dispatcher.jobs.kinds import Kind
from support import announcements, answer, boom, projects, run_dispatcher, say, slow_kind, two_projects, until
from dispatcher.house.house import ANSWERS
from dispatcher.voice.replies import ACKNOWLEDGEMENTS, CONFIRM_NOTE, LOCAL_NOTE, LOCAL_ONLY, QUICK_NOTE, THINK_NOTE, TOOL_FAILED_NOTE, TOOL_NOTE


def test_voice_note_for_the_language_model(tmp_path):
    async def body(d, fake):
        return (await answer(d, action="ask", request="why is the sky blue"),
                await answer(d, action="ask", request="plan my week", think=True),
                await answer(d, action="ask", request=" "))

    quick, think, empty = run_dispatcher(tmp_path, body)
    assert quick["speech"] in ACKNOWLEDGEMENTS and quick["note"] == QUICK_NOTE
    assert think["note"] == THINK_NOTE
    assert empty == {"speech": "I didn't catch the question."}


def test_voice_local_only(tmp_path):
    async def body(d, fake):
        await until(lambda: d.house.local_only)  # read once Home Assistant is ready
        job_id, _ = d.jobs.add("echo", "the answer")
        await until(lambda: d.jobs.get(job_id)["status"] == "done")
        local = await say(d, action="ask", request="why is the sky blue")
        more = await say(d, action="more", request="and at sunset?")
        newest_while_local = d.jobs.latest()["request"]
        await fake.change("input_boolean.claude_local_only", "off")
        await until(lambda: not d.house.local_only)
        asked = await say(d, action="ask", request="why is the sky blue")
        return local, more, newest_while_local, asked, d.jobs.latest()["request"]

    local, more, newest_while_local, asked, newest = run_dispatcher(
        tmp_path, body, states={"input_boolean.claude_local_only": "on"})
    assert local == more == LOCAL_ONLY
    assert newest_while_local == "the answer"  # nothing was queued
    assert asked in ACKNOWLEDGEMENTS and newest == "why is the sky blue"


def test_voice_local_only_note(tmp_path):
    async def body(d, fake):
        await until(lambda: d.house.local_only)
        return await answer(d, action="ask", request="why is the sky blue"), d.jobs.latest()

    answered, newest = run_dispatcher(tmp_path, body, states={"input_boolean.claude_local_only": "on"})
    assert answered == {"speech": LOCAL_ONLY, "note": LOCAL_NOTE} and newest is None


def test_voice_asking_and_holding(tmp_path):
    async def body(d, fake):
        quick = await say(d, action="ask", request="why is the sky blue")
        think = await say(d, action="ask", request="plan my week", think=True)
        (tmp_path / "private" / "terms.yaml").write_text("architecture: [Zigbee2MQTT, Proxmox]")
        os.utime(tmp_path / "private" / "terms.yaml", (1, 1))
        held = await say(d, action="ask", request="why do zigbee2mqtt and proxmox fight")
        empty = await say(d, action="ask", request=" ")
        approved = await say(d, action="approve")
        again = await say(d, action="approve")
        return quick, think, held, empty, approved, again

    quick, think, held, empty, approved, again = run_dispatcher(tmp_path, body)
    assert quick in ACKNOWLEDGEMENTS
    assert think == "Okay, Claude will think it over. I'll tell you when it answers."
    assert held == ("That mentions Zigbee2MQTT and Proxmox, so I've held it. "
                    "Say send it anyway to send it, or cancel that.")
    assert empty == "I didn't catch the question."
    assert approved == "Okay, I've sent it to Claude."
    assert again == "There's nothing waiting to be sent."


class HeldBackStream:
    """Writes the spoken line, then holds back the rest of the answer until `finish` is set."""
    def __init__(self, finish):
        self.finish = finish

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def __aiter__(self):
        yield NS(type="text", text="SAY: Because of the sea")
        yield NS(type="text", text="ward wind.\n")
        await self.finish.wait()
        yield NS(type="text", text="\nThe full answer.")

    async def get_final_message(self):
        usage = NS(input_tokens=1, output_tokens=1, cache_read_input_tokens=0, cache_creation_input_tokens=0)
        return NS(content=[NS(type="text", text="SAY: Because of the seaward wind.\n\nThe full answer.")],
                  stop_reason="end_turn", model="claude-haiku-5-5", usage=usage, stop_details=None)


async def no_close():
    pass


def test_voice_says_on_it_then_the_spoken_line_once_the_satellite_has_finished(tmp_path):
    async def body(d, fake):
        await until(lambda: d.house.connected)
        await fake.wake("assist_satellite.study")
        await until(lambda: d.jobs.recall("last_satellite") == "assist_satellite.study")
        finish = asyncio.Event()
        d.claude.mode = "forward"
        d.claude.client = NS(beta=NS(messages=NS(stream=lambda **request: HeldBackStream(finish))), close=no_close)
        speech = await say(d, action="ask", request="why is the sky blue")
        await fake.change("assist_satellite.study", "responding")  # saying "On it"
        job_id = d.jobs.latest()["id"]
        await until(lambda: job_id in d.house.answers.followed)
        await asyncio.sleep(0.1)
        while_replying = announcements(fake)
        await fake.change("assist_satellite.study", "idle")
        await until(lambda: d.jobs.get(job_id)["announced"])
        running = d.jobs.get(job_id)["status"]
        finish.set()
        await until(lambda: d.jobs.get(job_id)["status"] == "done")
        await asyncio.sleep(0.1)
        return speech, while_replying, running, d.jobs.get(job_id), announcements(fake)

    speech, while_replying, running, job, said = run_dispatcher(tmp_path, body)
    assert speech in ACKNOWLEDGEMENTS
    assert while_replying == []  # didn't cut off the reply
    assert running == "running"  # said before the rest of the answer was written
    assert (job["result"], job["sink"]) == ("The full answer.", "Study satellite")
    assert said == [("assist_satellite", "announce", {"entity_id": "assist_satellite.study",
                                                      "message": "Because of the seaward wind.", "preannounce": False})]


def test_voice_follows_up_a_failure_and_think_waits_for_the_whole_answer(tmp_path):
    async def body(d, fake):
        await until(lambda: d.house.connected)
        d.jobs.kinds["quick"] = Kind(boom, announce=True)
        speech = await say(d, action="ask", request="why is the sky blue")
        job_id = d.jobs.latest()["id"]
        await until(lambda: d.jobs.get(job_id)["announced"])
        think = await say(d, action="ask", request="plan my week", think=True)
        return speech, d.jobs.get(job_id)["sink"], announcements(fake), think, d.house.answers.asked_by_voice

    speech, sink, said, think, waiting = run_dispatcher(tmp_path, body)
    assert speech in ACKNOWLEDGEMENTS and sink == "Phone"
    assert said[-1][2]["data"]["tts_text"] == "Sorry, I couldn't get an answer to that."
    assert think == "Okay, Claude will think it over. I'll tell you when it answers."
    assert list(waiting) == []  # think isn't followed up


def test_voice_cancelling(tmp_path):
    async def body(d, fake):
        nothing = await say(d, action="cancel")
        d.jobs.kinds["slow"] = Kind(slow_kind)
        job_id, _ = d.jobs.add("slow", "x")
        await until(lambda: d.jobs.get(job_id)["status"] == "running")
        cancelled = await say(d, action="cancel")
        return nothing, cancelled, d.jobs.get(job_id)["status"]

    assert run_dispatcher(tmp_path, body) == ("There's nothing for Claude to cancel.", "Okay, I've cancelled it.", "cancelled")


def test_voice_what_did_claude_say(tmp_path):
    async def body(d, fake):
        before = await say(d, action="latest")
        job_id, _ = d.jobs.add("echo", "the answer")
        await until(lambda: d.jobs.get(job_id)["status"] == "done")
        answered = await say(d, action="latest")
        d.jobs.kinds["slow"] = Kind(slow_kind)
        slow, _ = d.jobs.add("slow", "x")
        await until(lambda: d.jobs.get(slow)["status"] == "running")
        busy = await say(d, action="latest")
        await d.jobs.cancel(slow)
        return before, answered, busy

    before, answered, busy = run_dispatcher(tmp_path, body)
    assert before == "Claude hasn't answered anything yet."
    assert answered == "the answer"
    assert busy == "Claude is still working on your last question."


def test_voice_choosing_where_updates_go(tmp_path):
    async def body(d, fake):
        await until(lambda: d.house.connected)
        return [await say(d, action="updates", target=t) for t in ("the big speaker", "the den", "Garage")] + \
               [await say(d, action="follow"), await say(d, action="dance")]

    assert run_dispatcher(tmp_path, body, states={"input_select.claude_updates_to": "Follow me"}) == [
        "Okay, Claude's updates will go to Den speaker.",
        "Okay, Claude's updates will go to Den.",
        "I don't know a speaker or room called Garage.",
        "Okay, Claude's updates will follow you.",
        400
    ]


# Projects

def test_a_voice_question_belongs_to_the_chosen_project(tmp_path):
    projects(tmp_path, "homelab")

    async def body(d, fake):
        await until(lambda: d.house.connected)
        await say(d, action="ask", request="why is the sky blue")
        await fake.change("input_select.claude_project", "homelab")
        await until(lambda: d.jobs.recall("project") == "homelab")
        await say(d, action="ask", request="when do backups run")
        await fake.change("input_select.claude_project", "No project")
        await until(lambda: d.jobs.recall("project") == "No project")
        await say(d, action="ask", request="what's for dinner")
        return [d.jobs.get(n)["project"] for n in (1, 2, 3)]

    assert run_dispatcher(tmp_path, body, states={"input_select.claude_project": "No project"}) == [None, "homelab", None]


def test_voice_switches_the_project(tmp_path):
    projects(tmp_path, "home-lab")

    async def body(d, fake):
        await until(lambda: d.house.connected)
        said = [await say(d, action="project", target=t) for t in ["the Home Lab project", "no project", "automatic", "garden", ""]]
        return said, fake.states["input_select.claude_project"]

    said, state = run_dispatcher(tmp_path, body)
    assert said == ["Okay, Claude's questions will go in home-lab.", "Okay, Claude's questions won't go in a project.",
                    "Okay, Claude will work out the project from each question.", "I don't know a project called garden.",
                    "Which project should Claude work on?"]
    assert state == "Automatic"


def test_automatic_works_out_the_project_and_carries_it_on(tmp_path):
    folder = tmp_path / "notes" / "homelab"
    folder.mkdir(parents=True)
    (folder / "state.md").write_text("Nightly backups of <HOST-1> go offsite weekly.")
    projects(tmp_path, "garden")

    async def body(d, fake):
        await until(lambda: d.house.connected)
        asked = ["what's new in the garden", "are the offsite backups running", "carry on with that",
                 "why is the sky blue"]
        for text in asked:
            await say(d, action="ask", request=text)
        await say(d, action="project", target="garden")
        await say(d, action="ask", request="are the offsite backups running")
        return [d.jobs.get(n)["project"] for n in range(1, 6)]

    assert run_dispatcher(tmp_path, body) == ["garden", "homelab", "homelab", None, "garden"]


def test_an_ambiguous_question_asks_which_project_on_the_satellite(tmp_path):
    two_projects(tmp_path)

    async def body(d, fake):
        await until(lambda: d.house.connected)
        await fake.wake("assist_satellite.study")
        await until(lambda: d.jobs.recall("last_satellite") == "assist_satellite.study")
        reply = await say(d, action="ask", request="are the pump backups running")
        await asyncio.sleep(0.1)
        waited = [c for c in fake.calls if c[1] == "start_conversation"]  # still saying "Hold on."
        await fake.change("assist_satellite.study", "idle")
        await until(lambda: any(c[1] == "start_conversation" for c in fake.calls))
        assert waited == []
        asked = [c[2] for c in fake.calls if c[1] == "start_conversation"][0]
        nothing_yet = d.jobs.latest()
        wrong = await say(d, action="pick", target="the orchard one")
        picked = await say(d, action="pick", target="the Garden one")
        again = await say(d, action="pick", target="garden")
        return reply, asked, nothing_yet, wrong, picked, d.jobs.latest()["project"], again

    reply, asked, nothing_yet, wrong, picked, project, again = run_dispatcher(tmp_path, body)
    assert reply == "Hold on."
    assert asked["entity_id"] == "assist_satellite.study" and asked["preannounce"] is False
    assert asked["start_message"] == "Is that about garden or homelab?"
    assert "claude_pick_project" in asked["extra_system_prompt"] and "garden, homelab" in asked["extra_system_prompt"]
    assert nothing_yet is None  # nothing is queued until you say
    assert wrong == "I don't know a project called orchard. Is it garden or homelab?"
    assert picked in ACKNOWLEDGEMENTS and project == "garden"
    assert again == "There's no question waiting for a project."


def test_neither_and_cancel_and_no_satellite(tmp_path):
    two_projects(tmp_path)

    async def body(d, fake):
        await until(lambda: d.house.connected)
        asked = await say(d, action="ask", request="are the pump backups running")  # no satellite heard yet
        neither = await say(d, action="pick", target="neither of them")
        project = d.jobs.latest()["project"]
        await say(d, action="ask", request="are the pump backups running")
        dropped = await say(d, action="cancel")
        return asked, neither, project, dropped, d.jobs.latest()["id"]

    asked, neither, project, dropped, last = run_dispatcher(tmp_path, body)
    assert asked == "Is that about garden or homelab? Say the garden one, or neither."
    assert neither in ACKNOWLEDGEMENTS and project is None
    assert dropped == "Okay, I've dropped that question." and last == 1


def test_a_project_made_by_voice_is_listed_and_chosen(tmp_path):
    projects(tmp_path, "homelab")

    async def body(d, fake):
        await until(lambda: d.house.connected)
        (tmp_path / "private" / "terms.yaml").write_text("identifiers:\n  person: [Robin]")
        made = await say(d, action="create", target="a new Ollama project")
        options = [c[2]["options"] for c in fake.calls if c[2]["entity_id"] == "input_select.claude_project" and "options" in c[2]][-1]
        await until(lambda: d.house.selects.project_choice() == "ollama")
        again = await say(d, action="create", target="ollama")
        named = await say(d, action="create", target="Robin's stuff")
        empty = await say(d, action="create", target="  ")
        return made, options, again, named, empty

    made, options, again, named, empty = run_dispatcher(tmp_path, body)
    assert made == "Okay, I've made the ollama project, and Claude's questions will go in it."
    assert options == ["Automatic", "No project", "homelab", "ollama"]
    assert again == "There's already a project called ollama, so Claude's questions will go in that."
    assert named == "That name has a real name in it, which can't go in Claude's notes. Try another."
    assert empty == "What should the new project be called?"
    assert not (tmp_path / "notes" / "robin-s-stuff").exists()


# Follow-ups

def test_tell_me_more_continues_the_last_answer_s_thread_with_its_history(tmp_path):
    projects(tmp_path, "homelab")

    async def body(d, fake):
        nothing = await say(d, action="more")
        first, _ = d.jobs.add("quick", "first question", project="homelab")
        await until(lambda: d.jobs.get(first)["status"] == "done")
        more = await say(d, action="more")
        await until(lambda: d.jobs.latest()["status"] == "done")
        follow = await say(d, action="more", request="and a third")
        await until(lambda: d.jobs.latest()["status"] == "done")
        for _ in range(2):
            d.jobs.add("quick", "again", thread=first)
            await until(lambda: d.jobs.latest()["status"] == "done")
        return nothing, more, follow, [(j["thread"], j["project"], j["request"]) for j in map(d.jobs.get, range(1, 4))]

    nothing, more, follow, made = run_dispatcher(tmp_path, body)
    assert nothing == "There's nothing to follow up yet."
    assert more in ACKNOWLEDGEMENTS and follow in ACKNOWLEDGEMENTS
    assert made == [(1, "homelab", "first question"), (1, "homelab", "Tell me more about that."), (1, "homelab", "and a third")]
    # The second question has the first as a turn; the third has both; the fifth sums up the first two
    capture = sorted(os.listdir(tmp_path / "captures"))
    messages = [json.loads((tmp_path / "captures" / n).read_text())["request"]["messages"] for n in capture]
    assert [m["role"] for m in messages[1]] == ["user", "assistant", "user"]
    assert messages[1][0]["content"][-1]["text"] == "first question"
    assert messages[1][1]["content"][0]["text"].startswith("SAY: Captured; nothing was sent.")
    assert [m["role"] for m in messages[2]] == ["user", "assistant", "user", "assistant", "user"]
    assert messages[4][0]["content"][-1]["text"].startswith("Earlier in this conversation, in short:\n\n- Asked: first question")
    assert len(messages[4]) == 5  # two in full, the rest summed up


def test_a_question_soon_after_an_answer_carries_on_its_conversation(tmp_path):
    two_projects(tmp_path)

    async def body(d, fake):
        async def ask(request):
            await say(d, action="ask", request=request)
            await until(lambda: d.jobs.latest()["status"] == "done")
            return d.jobs.latest()

        garden = await ask("how is the garden project going")
        follow = await ask("and the other one")
        homelab = await ask("how is the homelab project going")
        d.jobs.db.execute("UPDATE jobs SET finished = '2026-01-01T00:00:00.000+00:00' WHERE id = ?", [homelab["id"]])
        later = await ask("and the other one")
        return [(j["thread"], j["project"]) for j in (garden, follow, homelab, later)]

    assert run_dispatcher(tmp_path, body) == [(1, "garden"), (1, "garden"), (3, "homelab"), (4, None)]

# The local language model's tools

def test_the_local_model_s_tools(tmp_path):
    projects(tmp_path, "homelab")

    async def body(d, fake):
        job_id, _ = d.jobs.add("echo", "the answer")
        await until(lambda: d.jobs.get(job_id)["status"] == "done")
        return (await answer(d, action="tool", tool="list_jobs"),
                await answer(d, action="tool", tool="read_project", input={"project": "attic"}),
                await answer(d, action="tool", tool="list_projects", input={}),
                await answer(d, action="tool"))

    jobs, failed, listed, nameless = run_dispatcher(tmp_path, body)
    assert jobs["speech"].startswith("Job 1: echo, done under a minute ago\n  Asked: the answer")
    assert jobs["note"] == TOOL_NOTE
    assert failed == {"speech": "That didn't work: there's no project called attic; there's homelab.",
                      "note": TOOL_FAILED_NOTE}
    assert listed["speech"].startswith("Projects: homelab.")
    assert nameless == {"speech": "Which tool?"}


def test_a_destructive_tool_waits_for_a_spoken_yes(tmp_path):
    async def body(d, fake):
        await until(lambda: d.house.connected)
        await fake.wake("assist_satellite.study")
        await until(lambda: d.jobs.recall("last_satellite") == "assist_satellite.study")
        d.jobs.kinds["slow"] = Kind(slow_kind)
        job_id, _ = d.jobs.add("slow", "x")
        await until(lambda: d.jobs.get(job_id)["status"] == "running")

        async def ask(heard):
            fake.answer = heard
            await fake.change("assist_satellite.study", "responding")  # saying "Hold on."
            reply = await answer(d, action="tool", tool="cancel_job", input={"job": job_id})
            await asyncio.sleep(0.1)
            early = [c for c in fake.calls if c[1] == "ask_question"]
            await fake.change("assist_satellite.study", "idle")
            await until(lambda: any(c[1] == "announce" for c in fake.calls))
            calls = list(fake.calls)
            fake.calls.clear()
            return reply, early, calls

        no = await ask("no")
        status = d.jobs.get(job_id)["status"]
        yes = await ask("yes")
        return no, status, yes, d.jobs.get(job_id)["status"]

    (reply, early, calls), status, (_, _, yes_calls), cancelled = run_dispatcher(tmp_path, body)
    assert reply == {"speech": "Hold on.", "note": CONFIRM_NOTE}
    assert early == []  # it waits until the satellite has said "Hold on."
    asked = next(c[2] for c in calls if c[1] == "ask_question")
    assert asked["entity_id"] == "assist_satellite.study" and asked["question"] == 'Cancel job 1, the slow question "x"?'
    assert {"id": "yes", "sentences": ANSWERS["yes"]} in asked["answers"]
    assert next(c[2]["message"] for c in calls if c[1] == "announce") == "Okay, I've left it."
    assert status == "running"
    assert next(c[2]["message"] for c in yes_calls if c[1] == "announce") == "Okay, I've cancelled job 1, the slow question."
    assert cancelled == "cancelled"