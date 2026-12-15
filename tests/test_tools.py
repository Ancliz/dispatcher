"""The local language model's tools: the notes and projects, the jobs, and where answers go.
Every name here is made up."""

# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false, reportAttributeAccessIssue=false, reportArgumentType=false

import asyncio, logging
from datetime import datetime
from types import SimpleNamespace as NS

import pytest

from dispatcher.announce import AnnounceError
from dispatcher.claude.prompt import Route
from dispatcher.jobs.kinds import Kind
from dispatcher.jobs.store import Jobs
from dispatcher.notes.conversations import write_exchange, write_local_exchange
from dispatcher.notes.index import Index
from dispatcher.notes.repo import Notes
from dispatcher.privacy import PrivacyGatewayError
from dispatcher.privacy.gateway import PrivacyGateway
from dispatcher.tools import Tool, ToolError, call
from dispatcher.tools.toolbox import RECALL_INTRO, RECALL_TEXT, Toolbox, ago, model_name, short
from fake_embedder import FakeEmbedder

TERMS = """
identifiers:
  host: [fileserver]
  person: [Robin]
architecture:
  - Zigbee2MQTT
"""

ROUTES = [Route("quick", "claude-haiku-5-5", "low", 16000, 0, False),
          Route("think", "claude-opus-5-5", "high", 64000, 0, True)]


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


class FakeSelects:
    def __init__(self):
        self.router = NS(load=lambda: None, options=lambda: ["Follow me", "Study", "Lounge"])
        self.chosen = []

    def project_choice(self):
        return "Automatic"

    async def choose(self, target):
        if target not in ("Study", "Lounge", "Follow me"):
            raise AnnounceError("no", status=404)
        self.chosen.append(target)
        return target


class FakeConfirmer:
    """Keeps the question asked and what to do with the answer, for the test to answer; or with
    `satellite` false, has nowhere to ask."""

    def __init__(self):
        self.satellite = True
        self.asked = []

    def confirm(self, question, then):
        if not self.satellite:
            return False
        self.asked.append((question, then))
        return True

    def answer(self, answer):
        """Answer the last question, as you would aloud; returns what the satellite then says."""
        question, then = self.asked.pop()
        return asyncio.run(then(answer))


@pytest.fixture
def box(tmp_path):
    (tmp_path / "private").mkdir()
    (tmp_path / "private" / "terms.yaml").write_text(TERMS)
    gw = PrivacyGateway(str(tmp_path / "private"))
    gw.redact("fileserver")  # <HOST-1>, as the notes have it
    notes = tmp_path / "notes"
    write(notes / "homelab" / "state.md", "Backups go to <HOST-1> nightly. Next: new disks.\n")
    write(notes / "homelab" / "decisions" / "0001-nightly-backups.md",
          "---\nproject: homelab\ndate: 2026-12-04\nstatus: accepted\n---\n# Back up nightly\n\n"
          "Backups run at two in the morning to <HOST-1>.\n")
    write(notes / "homelab" / "decisions" / "0002-weekly.md",
          "---\nproject: homelab\ndate: 2026-12-01\nstatus: superseded\nsuperseded_by: 0001-nightly-backups.md\n"
          "---\n# Back up weekly\n\nWeekly.\n")
    write(notes / "garden" / "state.md", "Drip lines.\n")
    store = Notes(str(notes))
    held = Kind(lambda job: None, check=lambda text: ["Zigbee2MQTT"] if "Zigbee2MQTT" in text else [])
    jobs = Jobs(str(tmp_path / "jobs.db"), {"quick": held, "think": held}, concurrency=1)
    selects = FakeSelects()
    working = NS(gw=gw)

    def gateway():
        if working.gw is None:
            raise PrivacyGatewayError("broken")
        return working.gw

    confirmer = FakeConfirmer()
    toolbox = Toolbox(jobs, store, Index(store, str(tmp_path / "notes.db")), selects, ROUTES, gateway, confirmer)
    return NS(toolbox=toolbox, jobs=jobs, gw=gw, selects=selects, working=working, confirmer=confirmer)


def use(box, name, **given):
    """Call one tool as the local model does; returns what it says, or the question a destructive one
    asks, or raises ToolError with its message."""
    said = asyncio.run(box.toolbox.use(name, given))
    if said.failed:
        raise ToolError(said.text)
    return said.text


def test_every_tool_is_offered(box):
    assert box.toolbox.names() == {"list_projects", "read_project", "search_memory", "read_memory", "remember", "forget",
                                   "list_jobs", "cancel_job",
                                   "where_answers_go", "send_answers_to"}


def test_model_names_and_ages():
    assert model_name("claude-opus-5-5") == "Opus 5.5" and model_name("claude-haiku-5-5") == "Haiku 5.5"
    assert model_name("claude-sonnet-5") == "Sonnet 5"
    assert ago(None, None) == "a while"


# Running a call

def test_a_call_s_input_is_checked(box):
    with pytest.raises(ToolError, match="there's no tool called dance"):
        use(box, "dance")
    with pytest.raises(ToolError, match="read_project needs project"):
        use(box, "read_project")
    with pytest.raises(ToolError, match="list_jobs doesn't take colour"):
        use(box, "list_jobs", colour="red")
    with pytest.raises(ToolError, match="job must be an integer"):
        use(box, "cancel_job", job="the Opus one")
    with pytest.raises(ToolError, match="project must be a string"):
        use(box, "read_project", project=3)
    assert asyncio.run(box.toolbox.use("list_projects", None)).failed is False  # no input at all is fine
    assert asyncio.run(box.toolbox.use("list_projects", "x")) == ("the input must be an object", True, False)


def test_a_number_may_come_as_digits(box):
    queued, _ = box.jobs.add("quick", "x")
    assert use(box, "cancel_job", job=f" {queued}") == f"Cancel job {queued}, the quick question \"x\"?"


def test_a_slow_or_broken_tool_fails_plainly(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr("dispatcher.tools.TOOL_SECONDS", 0.01)

    async def slow(given):
        await asyncio.sleep(1)
        return "late"

    async def broken(given):
        raise KeyError("x")

    async def long(given):
        return "word " * 5000

    assert asyncio.run(call(Tool("slow", "", slow), "slow", {})) == ("slow took longer than 0.01 seconds, so it was stopped", True)
    assert asyncio.run(call(Tool("broken", "", broken), "broken", {})) == ("broken failed (KeyError); it may work if tried again", True)
    said, failed = asyncio.run(call(Tool("long", "", long), "long", {}))
    assert not failed and said.endswith("\n\n(Cut short here.)") and len(said) < 8100
    logged = [(r.tool, r.ok) for r in caplog.records if getattr(r, "event", None) == "tool_called"]
    assert logged == [("slow", False), ("broken", False), ("long", True)]


# Notes and projects

def test_list_projects(box):
    assert use(box, "list_projects") == "Projects: garden, homelab.\nNew questions go in: Automatic."


def test_read_project_has_the_real_names(box):
    read = use(box, "read_project", project="Homelab")  # any case
    assert "Backups go to fileserver nightly." in read and "<HOST-1>" not in read
    assert "- 0001-nightly-backups: Back up nightly (accepted, 4 December 2026)" in read
    assert "- 0002-weekly: Back up weekly (superseded, 1 December 2026, superseded by 0001-nightly-backups.md)" in read


def test_without_the_gateway_the_placeholders_stay(box):
    box.working.gw = None
    assert "Backups go to <HOST-1> nightly." in use(box, "read_project", project="homelab")


def test_an_unknown_project_says_which_there_are(box):
    with pytest.raises(ToolError, match="no project called attic; there's garden, homelab"):
        use(box, "read_project", project="attic")


def test_search_memory_finds_every_kind_of_note_with_real_names(box, tmp_path):
    notes = Notes(str(tmp_path / "notes"))
    write_exchange(notes, datetime(2026, 12, 14, 9, 5), 2, "homelab", "why are backups to <HOST-1> slow",
                   "The disk is full.", "The disk on <HOST-1> is 95% full.")
    write_local_exchange(notes, datetime(2026, 12, 15, 20, 0), None, "what is a zebrafish", "A small striped fish.", False)

    found = use(box, "search_memory", query="when do backups go to fileserver")
    assert "homelab/decisions/0001-nightly-backups (decision, accepted, Friday 4 December 2026, in homelab)\n" \
           "  Back up nightly\n  Backups run at two in the morning to fileserver." in found
    assert "homelab/conversations/2026-12-14#e0905 (asked, and Claude answered, Monday 14 December 2026, 09:05, " \
           "in homelab)\n  why are backups to fileserver slow\n  The disk is full. The disk on fileserver is 95% full." in found
    assert "homelab/state (" in found and "Weekly" not in found  # superseded decisions aren't searched
    assert "<HOST-1>" not in found

    assert use(box, "search_memory", query="backups", kind="decisions").count("(decision,") == 1
    assert use(box, "search_memory", query="backups", kind="conversation").count("(asked,") == 1
    assert use(box, "search_memory", kind="conversation", project="homelab").count("(asked,") == 1
    assert use(box, "search_memory", kind="conversation", since="2026-12-15").startswith(
        "conversations/2026-12-15#e2000 (asked, and Local model answered")
    assert use(box, "search_memory", query="zebras") == "Nothing in the memory matches that."
    assert use(box, "search_memory", project="garden", kind="session") == "There's nothing in the memory for that."
    with pytest.raises(ToolError, match="kind must be one of"):
        use(box, "search_memory", kind="photos")
    with pytest.raises(ToolError, match="give it as 2026-12-15"):
        use(box, "search_memory", until="yesterday")


def test_read_memory_by_id_or_day(box, tmp_path):
    notes = Notes(str(tmp_path / "notes"))
    write_exchange(notes, datetime(2026, 12, 14, 9, 5), 2, None, "is <HOST-1> up", "Yes.", "")
    write_exchange(notes, datetime(2026, 12, 14, 9, 7), 2, None, "and the disks", "Fine.", "")
    note = use(box, "read_memory", id="homelab/decisions/0001-nightly-backups.md")
    assert note == ("homelab/decisions/0001-nightly-backups (decision, accepted, Friday 4 December 2026, in homelab)\n"
                    "  Back up nightly\n  Backups run at two in the morning to fileserver.")
    day = use(box, "read_memory", id="2026-12-14")
    assert day.index("is fileserver up") < day.index("and the disks")
    assert use(box, "read_memory", id="2026-12-13") == "Nothing was asked on Sunday 13 December 2026."
    with pytest.raises(ToolError, match="no note homelab/nope; search_memory gives the ids"):
        use(box, "read_memory", id="homelab/nope")


def test_read_memory_shows_what_a_note_links_to_is_linked_from_and_is_like(box, tmp_path):
    box.toolbox.index.embedder = FakeEmbedder()
    notes = Notes(str(tmp_path / "notes"))
    write_exchange(notes, datetime(2026, 12, 14, 9, 0), 1, "homelab", "should backups move", "Yes.", "Copies go nightly. " * 10,
                   proposed="0001-nightly-backups.md")
    note = use(box, "read_memory", id="homelab/decisions/0001-nightly-backups")
    assert note.endswith("Linked from:\n  - homelab/conversations/2026-12-14#e0900: should backups move\n"
                         "Related:\n  - homelab/state: Homelab: where it stands")
    asked = use(box, "read_memory", id="homelab/conversations/2026-12-14#e0900")
    assert "Links to:\n  - homelab/decisions/0001-nightly-backups: Back up nightly\n" in asked


def test_recall_gives_the_notes_a_question_refers_to_with_real_names(box, tmp_path):
    box.toolbox.index.embedder = FakeEmbedder()
    notes = Notes(str(tmp_path / "notes"))
    write_exchange(notes, datetime(2026, 12, 14, 9, 0), 1, None, "are the fish lights on <HOST-1>",
                   "Yes, <HOST-1> runs them.", "It turns the lamp on at nine. " * 10)
    note, ids = box.toolbox.recall("the fish and their lights")
    assert ids == ["conversations/2026-12-14#e0900"]
    # Cut while it has the placeholders, as the notes do; the real names go back in after
    body = "Yes, <HOST-1> runs them.\n\n" + ("It turns the lamp on at nine. " * 10).strip()
    assert note == (RECALL_INTRO + "\n- conversations/2026-12-14#e0900 (asked, and Claude answered, Monday 14 December "
                    "2026, 09:00): are the fish lights on fileserver. " + short(body, RECALL_TEXT).replace("<HOST-1>", "fileserver"))
    assert note.endswith("...") and len(note) < len(RECALL_INTRO) + RECALL_TEXT + 150
    assert box.toolbox.recall("tell me a joke") == ("", [])


def test_recall_never_fails_a_question(box, monkeypatch, caplog):
    def broken(*args, **kwargs):
        raise RuntimeError("disk on fire")
    monkeypatch.setattr(box.toolbox.index, "recall", broken)
    assert box.toolbox.recall("anything") == ("", [])
    assert "recalling notes for a question failed" in caplog.text


# Remembering and forgetting

def test_remember_keeps_a_fact_redacted_and_says_it_with_the_names(box, tmp_path):
    said = use(box, "remember", fact="Robin keeps the  fileserver key in the shed")
    assert said == "Remembered: Robin keeps the fileserver key in the shed"
    assert use(box, "remember", fact="Backups are tested monthly", project="homelab").startswith("Remembered in homelab:")
    kept = (tmp_path / "notes" / "facts.md").read_text()
    assert "- " in kept and "<PERSON-1> keeps the <HOST-1> key in the shed" in kept and "Robin" not in kept
    with pytest.raises(ToolError, match="no project called attic"):
        use(box, "remember", fact="x", project="attic")
    box.working.gw = None
    with pytest.raises(ToolError, match="gateway can't run"):
        use(box, "remember", fact="Anything")


def test_forget_waits_for_a_yes_and_forgets_the_fact_it_asked_about(box, tmp_path):
    with pytest.raises(ToolError, match="no remembered facts"):
        use(box, "forget")
    use(box, "remember", fact="The shed key is under the pot")
    use(box, "remember", fact="Robin's bike is in the shed")
    assert use(box, "forget") == "Forget that Robin's bike is in the shed?"
    assert "<PERSON-1>'s bike is in the shed" in (tmp_path / "notes" / "facts.md").read_text()  # not yet forgotten
    use(box, "remember", fact="The ladder is in the garage")  # remembered before the yes: not the one forgotten
    assert box.confirmer.answer(True) == "Okay, I've forgotten that."
    left = (tmp_path / "notes" / "facts.md").read_text()
    assert "bike" not in left and "shed key" in left and "ladder" in left
    assert use(box, "forget") == "Forget that The ladder is in the garage?"
    assert box.confirmer.answer(False) == "Okay, I've left it."
    assert "ladder" in (tmp_path / "notes" / "facts.md").read_text()
    with pytest.raises(ToolError, match="no fact facts#nope"):
        use(box, "forget", id="facts#nope")


# Jobs

def test_list_jobs(box):
    jobs = box.jobs
    done, _ = jobs.add("quick", "is Robin home?")
    jobs.db.execute("UPDATE jobs SET status = 'done', finished = created, say = 'Robin left at noon.' WHERE id = ?", [done])
    running, _ = jobs.add("think", "plan the fileserver disks", project="homelab")
    jobs.db.execute("UPDATE jobs SET status = 'running', started = created WHERE id = ?", [running])
    failed, _ = jobs.add("quick", "what's the weather")
    jobs.db.execute("UPDATE jobs SET status = 'failed', finished = created, error = 'no network' WHERE id = ?", [failed])
    held, terms = jobs.add("think", "tune Zigbee2MQTT")
    assert terms == ["Zigbee2MQTT"]
    assert use(box, "list_jobs").splitlines() == [
        f"Job {held}: think, on Opus 5.5 at high effort, held until it's approved, for under a minute",
        "  Asked: tune Zigbee2MQTT",  # held from going out, not from the house
        f"Job {failed}: quick, on Haiku 5.5 at low effort, failed under a minute ago",
        "  Asked: what's the weather",
        "  Failed: no network",
        f"Job {running}: think, on Opus 5.5 at high effort, running for under a minute, in the homelab project",
        "  Asked: plan the fileserver disks",
        f"Job {done}: quick, on Haiku 5.5 at low effort, done under a minute ago",
        "  Asked: is Robin home?",
        "  Answered: Robin left at noon."
    ]


def test_only_the_latest_finished_jobs_are_listed(box, monkeypatch):
    monkeypatch.setattr("dispatcher.tools.toolbox.FINISHED_SHOWN", 2)
    for n in range(4):
        job, _ = box.jobs.add("quick", f"question {n}")
        box.jobs.db.execute("UPDATE jobs SET status = 'done' WHERE id = ?", [job])
    queued, _ = box.jobs.add("quick", "still waiting")
    listed = use(box, "list_jobs")
    assert [line.split(":")[0] for line in listed.splitlines() if line.startswith("Job")] == [
        f"Job {queued}", f"Job {queued - 1}", f"Job {queued - 2}"]
    box.jobs.db.execute("DELETE FROM jobs")
    assert use(box, "list_jobs") == "There are no jobs."


def test_cancelling_a_job_waits_for_a_spoken_yes(box, caplog):
    caplog.set_level(logging.INFO)
    queued, _ = box.jobs.add("think", "plan the fileserver disks")
    said = asyncio.run(box.toolbox.use("cancel_job", {"job": queued}))
    assert said == (f"Cancel job {queued}, the think question \"plan the fileserver disks\"?", False, True)
    assert box.jobs.get(queued)["status"] == "queued"  # nothing done when the model calls it
    assert box.confirmer.answer(None) == "I didn't hear a yes, so I've left it."
    use(box, "cancel_job", job=queued)
    assert box.confirmer.answer(False) == "Okay, I've left it."
    assert box.jobs.get(queued)["status"] == "queued"
    use(box, "cancel_job", job=queued)
    assert box.confirmer.answer(True) == f"Okay, I've cancelled job {queued}, the think question."
    assert box.jobs.get(queued)["status"] == "cancelled"
    events = [(r.event, getattr(r, "answer", None)) for r in caplog.records
              if getattr(r, "event", "").startswith("confirm_")]
    assert events == [("confirm_asked", None), ("confirm_answered", None), ("confirm_asked", None),
                      ("confirm_answered", "no"), ("confirm_asked", None), ("confirm_answered", "yes")]


def test_a_cancel_that_cant_be_done_isnt_asked(box):
    queued, _ = box.jobs.add("think", "plan the disks")
    asyncio.run(box.jobs.cancel(queued))
    with pytest.raises(ToolError, match="is cancelled, so it can't be cancelled"):
        use(box, "cancel_job", job=queued)
    with pytest.raises(ToolError, match="there's no job 99"):
        use(box, "cancel_job", job=99)
    assert box.confirmer.asked == []


def test_a_job_finished_before_the_yes_is_said_so(box):
    queued, _ = box.jobs.add("think", "plan the disks")
    use(box, "cancel_job", job=queued)
    asyncio.run(box.jobs.cancel(queued))
    assert box.confirmer.answer(True) == f"That didn't work: job {queued} is cancelled, so it can't be cancelled."


def test_without_a_satellite_nothing_destructive_runs(box):
    box.confirmer.satellite = False
    queued, _ = box.jobs.add("think", "plan the disks")
    with pytest.raises(ToolError, match="needs a spoken yes on a satellite, and there's none to ask on"):
        use(box, "cancel_job", job=queued)
    assert box.jobs.get(queued)["status"] == "queued"


# Where answers go

def test_where_answers_go(box):
    assert use(box, "where_answers_go") == ("Answers are following whoever spoke last.\n"
                                            "They can go to: Study, Lounge, or Follow me.")
    box.jobs.remember("override", "Study")
    assert use(box, "where_answers_go").startswith("Answers are going to Study.")


def test_send_answers_to(box):
    assert use(box, "send_answers_to", target=" Lounge ") == "Answers will now go to Lounge."
    assert use(box, "send_answers_to", target="Follow me") == "Answers will now follow whoever spoke last."
    assert box.selects.chosen == ["Lounge", "Follow me"]
    with pytest.raises(ToolError, match="no speaker, room or phone called the moon"):
        use(box, "send_answers_to", target="the moon")