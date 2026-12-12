"""Toolbox: the core's tools for the local language model. That's the notes projects, the jobs (what's
queued, running or recently answered, and cancelling one), and where answers are spoken. The notes and
jobs are the household's one memory, whichever model or agent did the work, so the tools speak of
them without naming one. Plugins add theirs to `extra`.

Nothing here leaves the house, so nothing is redacted. The notes hold placeholders such as <HOST-1>,
so what a tool returns has the real names put back when the gateway can run."""

import re
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

from dispatcher.announce import AnnounceError
from dispatcher.announce.router import FOLLOW_ME
from dispatcher.claude.prompt import Route
from dispatcher.house.selects import Selects
from dispatcher.jobs import Conflict, NotFound
from dispatcher.jobs.store import Jobs
from dispatcher.notes import NotesError
from dispatcher.notes.index import Index
from dispatcher.notes.repo import Notes
from dispatcher.privacy import PrivacyGatewayError
from dispatcher.privacy.gateway import PrivacyGateway
from dispatcher.tools import Tool, ToolError, call

# list_jobs shows every job that isn't finished, and this many of the latest that are
FINISHED_SHOWN = 8
# A request or answer in the job list is cut at this many characters
JOB_TEXT = 300
# A project's state.md is cut at this many characters
STATE_CHARS = 6000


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
    `gateway` gives the redaction gateway, or raises PrivacyGatewayError when it can't run."""

    def __init__(self, jobs: Jobs, notes: Notes, index: Index, selects: Selects, routes: Sequence[Route],
                 gateway: Callable[[], PrivacyGateway]):
        self.jobs = jobs
        self.notes = notes
        self.index = index
        self.selects = selects
        self.routes = {route.name: route for route in routes}
        self.gateway = gateway
        self.extra: dict[str, Tool] = {}  # plugins' tools, by name
        self.core = {tool.name: tool for tool in self.tools()}

    def names(self) -> frozenset[str]:
        """Every tool's name, for plugins to avoid."""
        return frozenset(self.core) | frozenset(self.extra)

    async def use(self, name: str, given: Any) -> tuple[str, bool]:
        """Run the tool `name` with `given`; returns what it says, with real names in place of the
        notes' placeholders, and whether it failed."""
        result, failed = await call(self.core.get(name) or self.extra.get(name), name, given)
        try:
            return self.gateway().restore(result), failed
        except PrivacyGatewayError:
            return result, failed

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
            Tool("list_jobs", "List the jobs that are queued, held, running or recently finished, newest first, "
                 "with each one's number, kind, model, how long ago, project, what was asked and the answer.", self.list_jobs),
            Tool("cancel_job", "Cancel a job that's queued, held or running, by its number from "
                 "list_jobs.", self.cancel_job, {"job": {"type": "integer", "description": "The job's number"}},
                 ("job",)),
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

    async def cancel_job(self, given: dict[str, Any]) -> str:
        job_id = given["job"]
        try:
            job = await self.jobs.cancel(job_id)
        except NotFound:
            raise ToolError(f"there's no job {job_id}") from None
        except Conflict as err:
            raise ToolError(str(err)) from None
        return f"Cancelled job {job_id} ({job['kind']})."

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