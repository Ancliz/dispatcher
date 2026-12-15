"""Toolbox: the core's tools for the local language model. That's the notes: its projects, and
searching and reading every note (state, decisions, sessions, and what was asked and answered, by
either model); the jobs (what's queued, running or recently answered, and cancelling one); and where
answers are spoken. The notes and
jobs are the household's one memory, whichever model or agent did the work, so the tools speak of
them without naming one. Plugins add theirs to `extra`.

Cancelling a job is destructive, so it waits for a spoken yes (see tools). Nothing here leaves the
house, so nothing is redacted. The notes hold placeholders such as <HOST-1>,
so what a tool returns has the real names put back when the gateway can run."""

import logging, re
from collections.abc import Callable, Sequence
from datetime import date, datetime
from typing import Any

from dispatcher.announce import AnnounceError
from dispatcher.announce.router import FOLLOW_ME
from dispatcher.claude.prompt import Route
from dispatcher.house.selects import Selects
from dispatcher.jobs import Conflict, NotFound
from dispatcher.jobs.store import Jobs
from dispatcher.notes import NotesError, facts
from dispatcher.notes.facts import Fact
from dispatcher.notes.index import RECALLED, Index, recall_cutoff
from dispatcher.notes.memory import Item
from dispatcher.notes.repo import Notes
from dispatcher.privacy import PrivacyGatewayError
from dispatcher.privacy.gateway import PrivacyGateway
from dispatcher.tools import Confirmer, Said, Tool, ToolError, call

log = logging.getLogger("dispatcher.tools")

# Said where the question was asked, after the answer
LEFT = "Okay, I've left it."
UNHEARD = "I didn't hear a yes, so I've left it."

# list_jobs shows every job that isn't finished, and this many of the latest that are
FINISHED_SHOWN = 8
# A request or answer in the job list is cut at this many characters
JOB_TEXT = 300
# A project's state.md is cut at this many characters
STATE_CHARS = 6000
# search_memory returns at most this many notes, each cut at this many characters; read_memory shows
# at most this many exchanges for a day
FOUND_SHOWN = 6
FOUND_TEXT = 400
DAY_SHOWN = 30

# What goes before notes recalled for a question, and how much of each note's text
RECALL_INTRO = ("Notes from the shared memory that may be what the user means. The user didn't say these; use "
                "one only if it fits, and script__read_memory reads one in full:")
RECALL_TEXT = 250

# The kinds of note, as the tools name them
KIND_NAMES = {"decision": "decision", "conversation": "exchange", "session": "session", "state": "state", "commit": "commit",
              "fact": "fact"}


def model_name(model: str) -> str:
    """How a model is spoken of: claude-opus-5-5 is Opus 5.5."""
    parts = model.removeprefix("claude-").split("-")
    words = [p for p in parts if not p.isdigit()]
    numbers = [p for p in parts if p.isdigit()]
    return " ".join(w.capitalize() for w in words) + (f" {'.'.join(numbers)}" if numbers else "")


def ago(stamp: str | None, now: datetime) -> str:
    """How long ago an ISO time was, roughly: "under a minute", "4 minutes", "2 hours", "3 days"."""
    if not stamp:
        return "a while"
    seconds = (now - datetime.fromisoformat(stamp)).total_seconds()
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size:
            n = int(seconds // size)
            return f"{n} {unit}{'s' if n != 1 else ''}"
    return "under a minute"


def short(text: str | None, chars: int = JOB_TEXT) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= chars else text[:chars].rstrip() + "..."


def day(text: str | None) -> date | None:
    """A date as the tools take it, 2026-12-15, or None if not given."""
    if not text or not text.strip():
        return None
    try:
        return date.fromisoformat(text.strip())
    except ValueError:
        raise ToolError(f"{text.strip()} isn't a date; give it as 2026-12-15") from None


def described(item: Item, body: str) -> str:
    """A note for the model: its id, what it is, when, and its text."""
    when = datetime.fromisoformat(item.at)
    said = f"{when:%A %-d %B %Y}" + (f", {when:%H:%M}" if "T" in item.at else "")
    what = {"decision": f"decision, {item.status}", "exchange": f"asked, and {item.status} answered",
            "session": "work session", "state": "where the project stands",
            "commit": f"commit in {item.status}", "fact": "remembered"}.get(item.kind, item.kind)
    where = f", in {item.project}" if item.project else ""
    lines = [f"{item.id} ({what}, {said}{where})", f"  {short(item.title, 200)}"]
    lines += [f"  {line}" for line in body.strip().splitlines()]
    return "\n".join(lines)


class Toolbox:
    """`routes` say which model each kind of job asks, for telling jobs apart ("the Opus one").
    `gateway` gives the redaction gateway, or raises PrivacyGatewayError when it can't run, and
    `confirmer` asks for a spoken yes before a destructive call runs. `more` are other built-in tools,
    such as the monitoring ones."""

    def __init__(self, jobs: Jobs, notes: Notes, index: Index, selects: Selects, routes: Sequence[Route],
                 gateway: Callable[[], PrivacyGateway], confirmer: Confirmer, more: Sequence[Tool] = ()):
        self.jobs = jobs
        self.notes = notes
        self.index = index
        self.selects = selects
        self.routes = {route.name: route for route in routes}
        self.gateway = gateway
        self.confirmer = confirmer
        self.extra: dict[str, Tool] = {}  # plugins' tools, by name
        self.forgetting: Fact | None = None  # the fact a "forget" is waiting for a yes on
        self.core = {tool.name: tool for tool in [*self.tools(), *more]}

    def names(self) -> frozenset[str]:
        """Every tool's name, for plugins to avoid."""
        return frozenset(self.core) | frozenset(self.extra)

    async def use(self, name: str, given: Any) -> Said:
        """Run the tool `name` with `given`, or for a destructive one, ask for a spoken yes first. What
        it says has real names in place of the notes' placeholders."""
        tool = self.core.get(name) or self.extra.get(name)
        if tool is not None and tool.confirm is not None:
            return await self.ask_first(tool, given)
        result, failed = await call(tool, name, given)
        return Said(self.restored(result), failed)

    def restored(self, text: str) -> str:
        try:
            return self.gateway().restore(text)
        except PrivacyGatewayError:
            return text

    async def ask_first(self, tool: Tool, given: Any) -> Said:
        """Have the satellite ask the call's question, and run the call only if you say yes. Nothing is
        kept for later: the yes comes back to this one question, and the satellite says the outcome."""
        question, failed = await call(tool, tool.name, given, asking=True)
        question = self.restored(question)
        if failed:
            return Said(question, True)

        async def then(answer: bool | None) -> str:
            log.info("%s: %s", tool.name, {True: "yes", False: "no", None: "no answer"}[answer],
                     extra={"event": "confirm_answered", "tool": tool.name,
                            "answer": {True: "yes", False: "no", None: None}[answer]})
            if answer is not True:
                return LEFT if answer is False else UNHEARD
            result, failed = await call(tool, tool.name, given)
            result = self.restored(result)
            return f"That didn't work: {result}." if failed else result

        if not self.confirmer.confirm(question, then):
            return Said(f"{tool.name} needs a spoken yes on a satellite, and there's none to ask on, so nothing was done",
                        True)
        log.info("asked to confirm %s", tool.name, extra={"event": "confirm_asked", "tool": tool.name})
        return Said(question, False, asking=True)

    def tools(self) -> list[Tool]:
        project = {"type": "string", "description": "The project's name, as list_projects gives it"}
        return [
            Tool("list_projects", "List the notes projects, and which one new questions go in.",
                 self.list_projects),
            Tool("read_project", "Read a notes project: where it stands now (its state.md) and its "
                 "decisions, accepted, proposed and superseded.", self.read_project, {"project": project}, ("project",)),
            Tool("search_memory", "Search the shared memory: decisions, project states, work sessions, what was asked "
                 "and answered before, and the commits in the household's code. With words, the notes that best match them, so add other words for the same "
                 "thing; without, the newest. Each comes with its id, for read_memory.", self.search_memory,
                 {"query": {"type": "string", "description": "What to look for, with other words for the same thing"},
                  "project": project,
                  "kind": {"type": "string", "description": "Only decision, conversation, session, state, commit or fact notes"},
                  "since": {"type": "string", "description": "Only notes from this date, as 2026-12-15"},
                  "until": {"type": "string", "description": "Only notes up to this date, as 2026-12-15"}}),
            Tool("read_memory", "Read one note in full by the id search_memory gave, with the ids of the notes it links "
                 "to, that link to it, and that are like it, to read next; or everything asked and answered on one "
                 "day, given as 2026-12-15.", self.read_memory,
                 {"id": {"type": "string", "description": "A note's id, or a date"}}, ("id",)),
            Tool("remember", "Remember a fact the user asks to be remembered, such as where something is kept, in the "
                 "shared memory, for any model to find later.", self.remember,
                 {"fact": {"type": "string", "description": "The fact, as a sentence that makes sense on its own later"},
                  "project": {"type": "string", "description": "The project it's about, only if the user named one"}},
                 ("fact",)),
            Tool("forget", "Forget a remembered fact: the newest, or one by the id search_memory gave. It waits for a "
                 "spoken yes.", self.forget, {"id": {"type": "string", "description": "The fact's id; leave it out for the newest"}},
                 (), self.ask_forget),
            Tool("list_jobs", "List the jobs that are queued, held, running or recently finished, newest first, "
                 "with each one's number, kind, model, how long ago, project, what was asked and the answer.", self.list_jobs),
            Tool("cancel_job", "Cancel a job that's queued, held or running, by its number from list_jobs. It "
                 "waits for a spoken yes.", self.cancel_job, {"job": {"type": "integer", "description": "The job's number"}},
                 ("job",), self.ask_cancel),
            Tool("where_answers_go", "Say where answers are spoken now, and every place they can go.",
                 self.where_answers_go),
            Tool("send_answers_to", "Send answers and updates to one speaker, room or phone from now on, "
                 "or \"Follow me\" to have them follow whoever spoke last.", self.send_answers_to,
                 {"target": {"type": "string", "description": "A place where_answers_go lists, or Follow me"}},
                 ("target",))
        ]

    async def list_projects(self, given: dict[str, Any]) -> str:
        try:
            projects = self.notes.projects()
        except NotesError as err:
            raise ToolError(str(err)) from None
        if not projects:
            return "There are no notes projects."
        return f"Projects: {', '.join(projects)}.\nNew questions go in: {self.selects.project_choice()}."

    def project(self, given: dict[str, Any]) -> str:
        name = given["project"].strip()
        if not name:
            raise ToolError("say which project")
        try:
            projects = self.notes.projects()
        except NotesError as err:
            raise ToolError(str(err)) from None
        found = next((p for p in projects if p.casefold() == name.casefold()), None)
        if found is None:
            raise ToolError(f"there's no project called {name}; there's {', '.join(projects) or 'none'}")
        return found

    async def read_project(self, given: dict[str, Any]) -> str:
        project = self.project(given)
        try:
            state = self.notes.state(project)
            decisions = self.notes.decisions(project)
        except NotesError as err:
            raise ToolError(str(err)) from None
        if len(state) > STATE_CHARS:
            state = state[:STATE_CHARS] + "\n\n(Cut short here.)"
        lines = [f"# {project}", "", "## Where it stands (state.md)", "", state.strip() or "(It has no state.md.)",
                 "", "## Decisions", ""]
        lines += [f"- {d.name.removesuffix('.md')}: {d.title} ({d.status}, {d.decided:%-d %B %Y}"
                  + (f", superseded by {d.superseded_by}" if d.superseded_by else "") + ")" for d in decisions]
        if not decisions:
            lines.append("(None yet.)")
        return "\n".join(lines)

    def redacted(self, text: str) -> str:
        """`text` with real names replaced as the notes have them, for their placeholders to match. As it is
        if the gateway can't run: the other words still match."""
        try:
            return self.gateway().redact(text, save=False).text
        except PrivacyGatewayError:
            return text

    async def search_memory(self, given: dict[str, Any]) -> str:
        project = self.project(given) if given.get("project", "").strip() else None
        kind = given.get("kind", "").strip().lower().removesuffix("s")
        if kind and kind not in KIND_NAMES:
            raise ToolError(f"kind must be one of {', '.join(KIND_NAMES)}")
        since, until = day(given.get("since")), day(given.get("until"))
        query = self.redacted(given.get("query", "").strip())
        try:
            found = self.index.find(query, project, [KIND_NAMES[kind]] if kind else (), since, until, FOUND_SHOWN)
        except NotesError as err:
            raise ToolError(str(err)) from None
        if not found:
            return "Nothing in the memory matches that." if query.strip() else "There's nothing in the memory for that."
        return "\n\n".join(described(i, short(i.body, FOUND_TEXT)) for i in found)

    def recall(self, question: str) -> tuple[str, list[str]]:
        """Earlier notes `question` clearly refers to (see Index.recall), as a note for the local model
        to read with it, with the real names, and their ids; ("", []) for none. Never raises: recall
        only ever adds to a question."""
        try:
            found = self.index.recall(self.redacted(question), before=recall_cutoff(), limit=RECALLED)
        except NotesError as err:
            log.warning("couldn't recall notes for a question: %s", err, extra={"event": "notes_error", "reason": str(err)})
            return "", []
        except Exception:
            log.exception("recalling notes for a question failed", extra={"event": "recall_error"})
            return "", []
        if not found:
            return "", []
        lines = [RECALL_INTRO]
        for note, _ in found:
            what = described(note, "").splitlines()[0]
            lines.append(f"- {what}: {short(note.title, 200)}. {short(note.body, RECALL_TEXT)}")
        return self.restored("\n".join(lines)), [note.id for note, _ in found]

    async def read_memory(self, given: dict[str, Any]) -> str:
        id = given["id"].strip().removesuffix(".md")
        if not id:
            raise ToolError("say which note, or a date")
        try:
            on = day(id) if re.fullmatch(r"\d{4}-\d\d-\d\d", id) else None
            if on is not None:
                found = self.index.find(kinds=["exchange"], since=on, until=on, limit=DAY_SHOWN)
                if not found:
                    return f"Nothing was asked on {on:%A %-d %B %Y}."
                return "\n\n".join(described(i, short(i.body, FOUND_TEXT)) for i in reversed(found))
            note = self.index.get(id)
        except NotesError as err:
            raise ToolError(str(err)) from None
        if note is None:
            raise ToolError(f"there's no note {id}; search_memory gives the ids")
        try:
            out, back = self.index.links(note.id)
            related = [n for n, _ in self.index.related(note.id)]
        except NotesError as err:
            raise ToolError(str(err)) from None
        lines = [described(note, note.body)]
        for label, notes in (("Links to", out), ("Linked from", back), ("Related", related)):
            if notes:
                lines.append(f"{label}:")
                lines += [f"  - {n.id}: {short(n.title, 100)}" for n in notes]
        return "\n".join(lines)

    async def list_jobs(self, given: dict[str, Any]) -> str:
        now = datetime.now().astimezone()
        lines: list[str] = []
        for job in self.jobs.recent(FINISHED_SHOWN):
            route = self.routes.get(job["kind"])
            what = f"{job['kind']}, on {model_name(route.model)} at {route.effort} effort" if route else job["kind"]
            status = job["status"]
            when = {"queued": f"queued for {ago(job['created'], now)}",
                    "held": f"held until it's approved, for {ago(job['created'], now)}",
                    "running": f"running for {ago(job['started'], now)}"}.get(status, f"{status} {ago(job['finished'], now)} ago")
            line = f"Job {job['id']}: {what}, {when}"
            if job["project"]:
                line += f", in the {job['project']} project"
            lines += [line, f"  Asked: {short(job['request'])}"]
            if job["say"]:
                lines.append(f"  Answered: {short(job['say'])}")
            if job["error"]:
                lines.append(f"  Failed: {short(job['error'])}")
        return "\n".join(lines) or "There are no jobs."

    async def remember(self, given: dict[str, Any]) -> str:
        project = self.project(given) if given.get("project", "").strip() else None
        text = " ".join(given["fact"].split())
        if not text:
            raise ToolError("say what to remember")
        try:
            # Notes hold only redacted text; this one stays, so its new names are kept for restoring
            redacted = self.gateway().redact(text).text
        except PrivacyGatewayError:
            raise ToolError("the redaction gateway can't run, so nothing can be written to the memory") from None
        try:
            fact = facts.write(self.notes, datetime.now(), project, redacted)
        except NotesError as err:
            raise ToolError(str(err)) from None
        where = f" in {fact.project}" if fact.project else ""
        return f"Remembered{where}: {fact.text}"

    def fact_to_forget(self, given: dict[str, Any]) -> Fact:
        id = given.get("id", "").strip()
        try:
            known = facts.every(self.notes)
        except NotesError as err:
            raise ToolError(str(err)) from None
        if not known:
            raise ToolError("there are no remembered facts")
        if not id:
            return known[-1]
        found = next((f for f in known if f.id == id), None)
        if found is None:
            raise ToolError(f"there's no fact {id}; search_memory with kind fact gives the ids")
        return found

    async def ask_forget(self, given: dict[str, Any]) -> str:
        """Fixes which fact, so one remembered before the yes isn't the one forgotten."""
        self.forgetting = self.fact_to_forget(given)
        return f"Forget that {short(self.forgetting.text, 120).rstrip('.')}?"

    async def forget(self, given: dict[str, Any]) -> str:
        fact, self.forgetting = self.forgetting or self.fact_to_forget(given), None
        try:
            gone = facts.remove(self.notes, fact)
        except NotesError as err:
            raise ToolError(str(err)) from None
        return "Okay, I've forgotten that." if gone else "That fact was already gone."

    async def ask_cancel(self, given: dict[str, Any]) -> str:
        job_id = given["job"]
        job = self.jobs.get(job_id)
        if job is None:
            raise ToolError(f"there's no job {job_id}")
        if job["status"] not in ("queued", "held", "running"):
            raise ToolError(f"job {job_id} is {job['status']}, so it can't be cancelled")
        return f"Cancel job {job_id}, the {job['kind']} question \"{short(job['request'], 80)}\"?"

    async def cancel_job(self, given: dict[str, Any]) -> str:
        job_id = given["job"]
        try:
            job = await self.jobs.cancel(job_id)
        except NotFound:
            raise ToolError(f"there's no job {job_id}") from None
        except Conflict as err:
            raise ToolError(str(err)) from None
        return f"Okay, I've cancelled job {job_id}, the {job['kind']} question."

    async def where_answers_go(self, given: dict[str, Any]) -> str:
        choice = self.jobs.recall("override") or FOLLOW_ME
        now = "following whoever spoke last" if choice == FOLLOW_ME else f"going to {choice}"
        try:
            self.selects.router.load()
            options = self.selects.router.options()
        except Exception:
            options = []
        places = ", ".join(o for o in options if o != FOLLOW_ME) or "(the list of places can't be read)"
        return f"Answers are {now}.\nThey can go to: {places}, or Follow me."

    async def send_answers_to(self, given: dict[str, Any]) -> str:
        target = given["target"].strip()
        if not target:
            raise ToolError("say where answers should go")
        try:
            option = await self.selects.choose(target)
        except AnnounceError as err:
            if err.status == 404:
                raise ToolError(f"there's no speaker, room or phone called {target}; where_answers_go lists them") from None
            raise ToolError(f"couldn't change where answers go: {err}") from None
        if option == FOLLOW_ME:
            return "Answers will now follow whoever spoke last."
        return f"Answers will now go to {option}."