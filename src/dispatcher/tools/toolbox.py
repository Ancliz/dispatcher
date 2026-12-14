"""Toolbox: the core's tools for the local language model. That's the notes projects, the conversation
logs (what was asked and answered, by either model), the jobs (what's queued, running or recently
answered, and cancelling one), and where answers are spoken. The notes and
jobs are the household's one memory, whichever model or agent did the work, so the tools speak of
them without naming one. Plugins add theirs to `extra`.

Cancelling a job is destructive, so it waits for a spoken yes (see tools). Nothing here leaves the
house, so nothing is redacted. The notes hold placeholders such as <HOST-1>,
so what a tool returns has the real names put back when the gateway can run."""

import logging, re
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from typing import Any

from dispatcher.announce import AnnounceError
from dispatcher.announce.router import FOLLOW_ME
from dispatcher.claude.prompt import Route
from dispatcher.house.selects import Selects
from dispatcher.jobs import Conflict, NotFound
from dispatcher.jobs.store import Jobs
from dispatcher.notes import NotesError
from dispatcher.notes.conversations import Exchange, read_exchanges
from dispatcher.notes.index import Index
from dispatcher.notes.inference import words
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
# search_conversations looks this many days back, and returns at most this many exchanges, each full
# answer cut at this many characters
CONVERSATION_DAYS = 30
CONVERSATIONS_SHOWN = 6
CONVERSATION_TEXT = 600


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
            Tool("search_decisions", "Search a project's accepted decisions for the ones that best match some words, "
                 "and return them in full.", self.search_decisions,
                 {"project": project, "query": {"type": "string", "description": "What to look for"}},
                 ("project", "query")),
            Tool("search_conversations", "Find what was asked and answered before, by voice or typed, in the last "
                 f"{CONVERSATION_DAYS} days: the exchanges that best match some words, or without words the latest. "
                 "Optionally only in one project.", self.search_conversations,
                 {"query": {"type": "string", "description": "What to look for; leave out for the latest"},
                  "project": project}),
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

    async def search_decisions(self, given: dict[str, Any]) -> str:
        project = self.project(given)
        query = given["query"].strip()
        if not query:
            raise ToolError("say what to look for")
        try:
            # The notes are redacted, so the words are too, for their placeholders to match
            query = self.gateway().redact(query, save=False).text
        except PrivacyGatewayError:
            pass  # the other words still match
        try:
            hits = self.index.search(project, query)
        except NotesError as err:
            raise ToolError(str(err)) from None
        if not hits:
            return f"No accepted decision in {project} matches that."
        return "\n\n".join(f"## {hit.name.removesuffix('.md')}: {hit.title} ({hit.decided})\n\n{hit.body.strip()}"
                           for hit in hits)

    async def search_conversations(self, given: dict[str, Any]) -> str:
        project = self.project(given) if given.get("project", "").strip() else None
        query = given.get("query", "").strip()
        try:
            # The logs are redacted, so the words are too, for their placeholders to match
            query = self.gateway().redact(query, save=False).text if query else ""
        except PrivacyGatewayError:
            pass  # the other words still match
        since = datetime.now().date() - timedelta(days=CONVERSATION_DAYS)
        try:
            found = [e for e in read_exchanges(self.notes, since) if project is None or e.project == project]
        except NotesError as err:
            raise ToolError(str(err)) from None
        wanted = words(query)
        if wanted:
            scored = [(len(wanted & words(f"{e.question} {e.said} {e.full}")), e) for e in found]
            found = [e for score, e in sorted(scored, key=lambda s: (s[0], s[1].when), reverse=True) if score]
        else:
            found.reverse()
        where = f" in {project}" if project else ""
        if not found:
            return f"Nothing{where} in the last {CONVERSATION_DAYS} days matches that." if wanted else \
                f"Nothing was asked{where} in the last {CONVERSATION_DAYS} days."
        return "\n\n".join(self.exchange(e) for e in found[:CONVERSATIONS_SHOWN])

    @staticmethod
    def exchange(e: Exchange) -> str:
        lines = [f"{e.when:%A %-d %B, %H:%M}" + (f", in {e.project}" if e.project else ""),
                 f"  Asked: {short(e.question)}", f"  Answered: {short(e.said)}"]
        if e.full:
            lines.append(f"  In full: {short(e.full, CONVERSATION_TEXT)}")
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