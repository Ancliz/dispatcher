"""The service's API and metrics, and what goes to Claude from the notes, end to end against a fake Home
Assistant, in capture mode. All names are made up."""

# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false, reportAttributeAccessIssue=false

import logging, os, re, time
from datetime import datetime

from dispatcher.claude.answer import Answer, Memory
from dispatcher.notes.conversations import write_exchange
from dispatcher.service.api import Api
from dispatcher.service.local import CONVERSATION_SECONDS
from fake_embedder import FakeEmbedder
from support import answered, projects, request, run_dispatcher, sent, until


def test_metrics_show_announcing(tmp_path):
    async def body(d, fake):
        await until(lambda: d.house.connected)
        connected = (await Api(d).metrics(request())).text or ""
        (tmp_path / "targets.yaml").write_text("sinks: nope")
        os.utime(tmp_path / "targets.yaml", (1, 1))
        broken = (await Api(d).metrics(request())).text or ""
        return connected, broken

    connected, broken = run_dispatcher(tmp_path, body)
    assert "dispatcher_ha_connected 1" in connected and "dispatcher_targets_ready 1" in connected
    assert "dispatcher_targets_ready 0" in broken
    assert '# HELP dispatcher_jobs Jobs in the database, by status.\n# TYPE dispatcher_jobs gauge\ndispatcher_jobs{status="queued"} 0' in connected


def test_a_job_can_name_a_project(tmp_path):
    projects(tmp_path, "homelab")

    async def body(d, fake):
        good = await Api(d).add_job(request({"kind": "echo", "request": "hi", "project": "homelab"}))
        bad = await Api(d).add_job(request({"kind": "echo", "request": "hi", "project": "nope"}))
        return good.status, d.jobs.get(1)["project"], bad.status, answered(bad)["error"]

    good, project, bad, error = run_dispatcher(tmp_path, body)
    assert (good, project, bad) == (202, "homelab", 400)
    assert "no project 'nope'" in error


# Briefing from the notes

def test_a_job_in_a_project_is_briefed_from_its_notes(tmp_path, caplog):
    folder = tmp_path / "notes" / "homelab"
    (folder / "decisions").mkdir(parents=True)
    (folder / "state.md").write_text("Robin looks after the backups.")
    (folder / "decisions" / "0001-nightly-backups.md").write_text(
        "---\nproject: homelab\ndate: 2026-12-04\nstatus: accepted\n---\n# Back up nightly\n\nBackups run at two.")

    async def body(d, fake):
        (tmp_path / "private" / "terms.yaml").write_text("identifiers:\n  person: [Robin]")
        d.args.state_budget = 10
        job_id, _ = d.jobs.add("quick", "when do backups run", project="homelab")
        await until(lambda: d.jobs.get(job_id)["status"] == "done")
        plain, _ = d.jobs.add("quick", "when do backups run")
        await until(lambda: d.jobs.get(plain)["status"] == "done")
        return sent(tmp_path)

    (background, text), plain = run_dispatcher(tmp_path, body)
    assert plain.startswith("It's ") and plain.endswith(".\n\nwhen do backups run")  # no project, no brief
    assert background == {"type": "text", "cache_control": {"type": "ephemeral"},
                          "text": "Background on the project homelab, as it stands now:\n\n<PERSON-1> looks after the backups."}
    assert text["text"].startswith("It's ")
    assert "\n\nDecisions made before in homelab that may bear on this:\n\nDecision 0001" in text["text"]
    assert text["text"].endswith("The question:\n\nwhen do backups run")
    assert "homelab's notes had 1 real name(s) in them" in caplog.text
    assert "homelab/state.md is 30 characters, over its budget of 10" in caplog.text


def test_a_job_whose_notes_are_broken_goes_without_them(tmp_path, caplog):
    (tmp_path / "notes" / "homelab" / "decisions").mkdir(parents=True)
    (tmp_path / "notes" / "homelab" / "decisions" / "0001-bad.md").write_text("no frontmatter")

    async def body(d, fake):
        job_id, _ = d.jobs.add("quick", "when do backups run", project="homelab")
        await until(lambda: d.jobs.get(job_id)["status"] == "done")
        return sent(tmp_path)

    [sent_text] = run_dispatcher(tmp_path, body)
    assert sent_text.endswith("\n\nwhen do backups run")
    assert "goes without its notes: homelab/decisions/0001-bad.md" in caplog.text


# What answers leave in the notes

def test_an_answer_s_proposed_decision_is_written_to_its_project(tmp_path, caplog):
    projects(tmp_path, "homelab")
    caplog.set_level(logging.INFO)

    async def body(d, fake):
        (tmp_path / "private" / "terms.yaml").write_text("identifiers:\n  person: [Robin]")

        async def answering(route, text, **given):
            return Answer("Run a cable.", "It's the fix.", Memory("Cable for <HOST-1>", "Robin will run it.", None))
        d.claude.ask = answering
        job_id, _ = d.jobs.add("quick", "fix it", project="homelab")
        await until(lambda: d.jobs.get(job_id)["status"] == "done")
        loose, _ = d.jobs.add("quick", "fix it")
        await until(lambda: d.jobs.get(loose)["status"] == "done")
        return d.jobs.get(job_id)["result"], d.jobs.get(loose)["result"]

    result, loose = run_dispatcher(tmp_path, body)
    assert result == "It's the fix.\n\n*(Proposed as decision homelab/0001-cable-for-host-1.md, for review.)*"
    assert loose == "It's the fix."  # no project, so nothing kept
    written = (tmp_path / "notes" / "homelab" / "decisions" / "0001-cable-for-host-1.md").read_text()
    assert "status: proposed\nproposed_by: job 1\n" in written
    assert "# Cable for <HOST-1>\n\n<PERSON-1> will run it.\n\n" in written  # a name that slipped in is redacted
    # It says where it came from, and the day's log links back to it
    cited = re.search(r"\n\nProposed in \[the conversation\]\(\.\./conversations/(\d{4}-\d\d-\d\d)\.md#\^(e\d{4})\)\.$", written)
    assert cited
    day = (tmp_path / "notes" / "homelab" / "conversations" / f"{cited.group(1)}.md").read_text()
    assert f"**You:** fix it ^{cited.group(2)}" in day
    assert "Proposed [decision 0001](../decisions/0001-cable-for-host-1.md), for review." in day
    assert "job 2 proposed a decision but has no project" in caplog.text


def test_each_answer_is_added_to_the_day_s_conversation_log(tmp_path):
    projects(tmp_path, "homelab")

    async def body(d, fake):
        (tmp_path / "private" / "terms.yaml").write_text("identifiers:\n  person: [Robin]")
        first, _ = d.jobs.add("quick", "why is Robin's sky blue")
        await until(lambda: d.jobs.get(first)["status"] == "done")
        d.args.conversations = False
        second, _ = d.jobs.add("quick", "not logged")
        await until(lambda: d.jobs.get(second)["status"] == "done")
        folder = tmp_path / "notes" / "conversations"
        return [(f.name, f.read_text()) for f in folder.iterdir()], (tmp_path / "private" / "placeholders.json").read_text()

    logs, placeholders = run_dispatcher(tmp_path, body)
    assert len(logs) == 1 and logs[0][0] == f"{time.strftime('%Y-%m-%d')}.md"
    assert "\n\n## " in logs[0][1] and "· conversation 1\n\n**You:** why is <PERSON-1>'s sky blue ^e" in logs[0][1]
    assert "Robin" not in logs[0][1] and "not logged" not in logs[0][1] and "Robin" in placeholders

# The local model's turns, from ollama-primer

def test_the_local_model_s_answers_are_logged_and_house_commands_and_claude_s_arent(tmp_path, caplog):
    projects(tmp_path, "homelab")
    (tmp_path / "notes" / "homelab" / "state.md").write_text("Backups and disks and the fileserver.\n")

    async def body(d, fake):
        (tmp_path / "private" / "terms.yaml").write_text("identifiers:\n  person: [Robin]")
        api = Api(d)

        async def turn(**given):
            response = await api.local_turn(request(given))
            return response.status, answered(response)

        out = [
            await turn(question="how are Robin's backups and disks", reply="Fine, Robin.", tools=["script__list_jobs"]),
            await turn(question="and the disks", reply="Also fine.", turn=2),
            await turn(question="lights off", reply="Done.", tools=["HassTurnOff"]),
            await turn(question="what is a vlan", reply="I've asked Claude.", tools=["script__ask_claude"]),
            await turn(question="what did it say", reply="It said no.", tools=["script__claude_answer"])
        ]
        d.house.local_only = True
        out.append(await turn(question="what is a subnet", reply="A range of addresses.", tools=["intent_script__ClaudeAsk"]))
        d.local.enabled = False
        out.append(await turn(question="not logged", reply="No."))
        out += [await turn(question=" ", reply="No."), await turn(question="q", reply="a", tools="x"),
                await turn(question="q", reply="a", turn=0)]
        folders = [tmp_path / "notes" / "homelab" / "conversations", tmp_path / "notes" / "conversations"]
        return out, [f.read_text() for folder in folders for f in folder.iterdir()]

    with caplog.at_level(logging.INFO):
        out, (homelab, none) = run_dispatcher(tmp_path, body)
    assert [o[1].get("outcome") for o in out] == ["logged", "logged", "house", "claude", "claude", "logged", "off", None, None, None]
    assert [o[0] for o in out[-3:]] == [400, 400, 400]
    assert "· local conversation\n\n**You:** how are <PERSON-1>'s backups and disks ^e" in homelab
    assert "\n\n**Local model:** Fine, <PERSON-1>." in homelab
    assert homelab.endswith("**Local model:** Also fine.")  # the conversation's later turn stays in its project
    assert "**You:** what is a subnet ^e" in none and "**Local model:** A range of addresses." in none
    assert "Robin" not in homelab + none and "lights" not in homelab + none and "vlan" not in homelab + none
    assert [r.reason for r in caplog.records if getattr(r, "event", None) == "local_turn_skipped"] == ["house", "claude", "claude", "off"]

def local_logs(tmp_path):
    """What each project's log of today, or "" for no project's, has in it."""
    notes = tmp_path / "notes"
    return {"" if f.parent.parent == notes else f.parent.parent.name: f.read_text()
            for f in notes.glob("**/conversations/*.md")}


def test_the_local_model_s_answers_follow_the_project_dropdown_mid_conversation(tmp_path):
    projects(tmp_path, "homelab")

    async def body(d, fake):
        await until(lambda: d.house.connected)
        d.local.add("hello", "Hi.", [], 1)
        d.house.selects.changed("input_select.claude_project", "homelab")
        d.local.add("why are the disks busy", "Logs.", [], 2)
        d.local.add("and at night", "Logs too.", [], 3)
        d.house.selects.changed("input_select.claude_project", "No project")
        d.local.add("thanks", "You're welcome.", [], 4)

    run_dispatcher(tmp_path, body)
    logs = local_logs(tmp_path)
    assert "why are the disks busy" in logs["homelab"] and "and at night" in logs["homelab"]
    assert logs["homelab"].count("## ") == 1 and "hello" not in logs["homelab"] and "thanks" not in logs["homelab"]
    assert "disks" not in logs[""] and logs[""].count("## ") == 2  # leaving and coming back starts a new heading


def test_a_conversation_whose_first_turns_weren_t_logged_doesn_t_join_the_last_one(tmp_path):
    projects(tmp_path, "homelab", "garden")

    async def body(d, fake):
        d.local.add("how is the garden", "Green.", [], 1)
        d.local.last -= CONVERSATION_SECONDS + 1
        # Home Assistant answered turn 1 with a sentence of its own, so it never got here
        d.local.add("what did it say", "It said no.", ["script__claude_answer"], 2)
        d.local.add("is the homelab up", "Yes.", [], 3)
        d.local.add("sure", "Quite.", [], 4)
        d.local.add("lights off", "Done.", ["HassTurnOff"], 1)  # a new one that starts with a house command
        d.local.add("what's a vlan", "A network.", [], 2)

    run_dispatcher(tmp_path, body)
    logs = local_logs(tmp_path)
    assert logs["garden"].count("**You") == 1
    assert "is the homelab up" in logs["homelab"] and logs["homelab"].endswith("Quite.") and logs["homelab"].count("## ") == 1
    assert "what's a vlan" in logs[""]

# Recall

def test_recall_adds_the_notes_a_question_refers_to(tmp_path):
    projects(tmp_path, "homelab")

    async def body(d, fake):
        d.index.embedder = FakeEmbedder()
        (tmp_path / "private" / "terms.yaml").write_text("identifiers:\n  person: [Robin]")
        notes = d.notes
        write_exchange(notes, datetime(2026, 12, 1, 9, 0), 1, None, "how should Robin's fish lights work",
                       "On a timer.", "The lamp goes on at nine. " * 10)
        api = Api(d)
        recalled = answered(await api.recall(request({"question": "and Robin's fish and their lights?"})))
        nothing = answered(await api.recall(request({"question": "tell me a joke"})))
        empty = answered(await api.recall(request({})))
        job, _ = d.jobs.add("quick", "and the fish and their lights?")
        await until(lambda: d.jobs.get(job)["status"] == "done")
        return recalled, nothing, empty, sent(tmp_path)

    recalled, nothing, empty, [text] = run_dispatcher(tmp_path, body)
    assert recalled["ids"] == ["conversations/2026-12-01#e0900"]
    assert "how should Robin's fish lights work. On a timer." in recalled["note"]  # real names, for the local model
    assert nothing == empty == {"note": "", "ids": []}
    # Claude gets it redacted, before the question
    assert ("Earlier notes from the household's memory that this seems to refer to:\n\nAn earlier question and its answer "
            "(conversations/2026-12-01#e0900, 2026-12-01):\n\nhow should <PERSON-1>'s fish lights work") in text
    assert text.endswith("The question:\n\nand the fish and their lights?") and "Robin" not in text