"""Voice: what each voice command does. Each answers with the sentence for the voice assistant to say,
so the wording lives here and Home Assistant only passes commands on. What was asked is never logged."""

import random, re, time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from dispatcher.announce import AnnounceError
from dispatcher.announce.answers import said
from dispatcher.announce.router import FOLLOW_ME
from dispatcher.house.house import House
from dispatcher.house.selects import AUTOMATIC, NO_PROJECT
from dispatcher.jobs import Conflict, Job, NotFound
from dispatcher.jobs.store import Jobs
from dispatcher.notes import NotesError
from dispatcher.notes.inference import Inference
from dispatcher.privacy import PrivacyGatewayError, same
from dispatcher.tools.toolbox import Toolbox
from dispatcher.voice.replies import (ACKNOWLEDGEMENTS, CONFIRM_NOTE, HOLD_ON, LOCAL_NOTE, LOCAL_ONLY, QUICK_NOTE, THINK_NOTE, TOOL_FAILED_NOTE,
                                      TOOL_NOTE, spoken_list)
from dispatcher.voice.status import Status

# How long a question waits for you to say which project it's about, in seconds
PICK_WAIT = 180

# A question asked within this many seconds of Claude's last answer carries on its conversation, the
# way Home Assistant keeps its own going for five minutes. The language model passes on follow-ups
# such as "and the other one?" as they were said, so Claude needs what came before
FOLLOW_SECONDS = 300

# What a command says, and with a queued question, a note for the local language model
Reply = str | tuple[str, str]


def carries_on(found: Inference, project: str | None) -> bool:
    """Whether a question can carry on a conversation in `project`: it isn't clearly about another
    project (`found`), and the dropdown, if set to a project or No project, agrees."""
    if found.candidates:
        return project in found.candidates
    if found.why in ("chosen", "none chosen"):
        return found.project == project
    return found.project is None or found.project == project


@dataclass(frozen=True)
class Pending:
    """A question waiting for you to say which project it's about."""
    text: str
    think: bool
    candidates: list[str]
    asked: float  # monotonic


class Voice:
    """The commands, by action, with what each body holds:

        ask      {"request": ..., "think": false}: a question for Claude
        more     {"request": ...}: a follow-up to the last answer ("tell me more", without a request)
        pick     {"target": ...}: the answer to "which project is that about?"
        latest   what Claude said last, or how the newest question is getting on
        approve  send the newest held question anyway
        cancel   cancel the newest question, or drop one waiting for a project
        updates  {"target": ...}: send updates to a sink or area
        follow   send updates wherever you are
        project  {"target": ...}: put new questions in a project, "automatic" or "no project"
        create   {"target": ...}: make a project and put new questions in it
        status   {"about": ..., "target": optional}: how the services are (see status.Status)
        tool     {"tool": ..., "input": {...}}: one of the local language model's tools (see tools.toolbox)

    `projects()` lists the notes projects, `project_for(text)` says which one a new question goes in,
    and `create_project(name)` makes one, as service.projects.Projects does. `toolbox` has the tools,
    and `status` how the services are."""

    def __init__(self, house: House, jobs: Jobs, projects: Callable[[], list[str]],
                 project_for: Callable[[str], Inference],
                 create_project: Callable[[str], Awaitable[tuple[str, str | None]]], toolbox: Toolbox,
                 status: Status):
        self.house = house
        self.jobs = jobs
        self.projects = projects
        self.project_for = project_for
        self.create_project = create_project
        self.toolbox = toolbox
        self.status = status
        self.pending: Pending | None = None
        # Plugins' claims, asked first about each question for Claude (see plugins.context.Context.claim_questions)
        self.claims: list[Callable[[dict[str, Any]], Awaitable[Reply | None]]] = []
        self.actions: dict[str, Callable[[dict[str, Any]], Awaitable[Reply]]] = {
            "ask": self.ask, "latest": self.latest, "approve": self.approve, "cancel": self.cancel,
            "updates": self.updates, "follow": self.follow, "project": self.project, "pick": self.pick,
            "more": self.more, "create": self.create, "tool": self.tool, "status": self.how_things_are}

    async def act(self, action: str, body: dict[str, Any]) -> tuple[str, str | None]:
        """Do one of the actions. Returns the sentence to say, and the note for the local language
        model, if there is one."""
        reply = await self.actions[action](body)
        return reply if isinstance(reply, tuple) else (reply, None)

    async def ask(self, body: dict[str, Any]) -> Reply:
        request, think = body.get("request"), body.get("think") is True
        if not isinstance(request, str) or not request.strip():
            return "I didn't catch the question."
        if self.house.local_only:
            return LOCAL_ONLY, LOCAL_NOTE
        text = request.strip()
        claimed = await self.claimed({"request": text, "think": think})
        if claimed is not None:
            return claimed
        found = self.project_for(text)
        last = self.recent()
        if last is not None and carries_on(found, last["project"]):
            return self.queue(text, think, last["project"], last["thread"])
        if found.candidates:
            return self.ask_which(text, think, found.candidates)
        return self.queue(text, think, found.project)

    async def claimed(self, body: dict[str, Any]) -> Reply | None:
        """The reply of the first plugin to claim the question, or None."""
        for claim in self.claims:
            reply = await claim(body)
            if reply is not None:
                return reply
        return None

    def recent(self) -> Job | None:
        """Claude's last answer to a question, if it came within FOLLOW_SECONDS."""
        last = self.jobs.latest_answered(("quick", "think"))
        if last is None or not last["finished"]:
            return None
        age = datetime.now().astimezone() - datetime.fromisoformat(last["finished"])
        return last if age.total_seconds() < FOLLOW_SECONDS else None

    def queue(self, text: str, think: bool, project: str | None, thread: int | None = None) -> Reply:
        """Queue a question and say so, with a note for the language model, or say why it wasn't."""
        try:
            job_id, held = self.jobs.add("think" if think else "quick", text, thread, project)
        except PrivacyGatewayError:
            return "I can't ask Claude right now: the privacy check isn't working, so nothing was sent."
        except ValueError:
            return "Sorry, I couldn't queue that for Claude."
        if held:
            return (f"That mentions {spoken_list(held)}, so I've held it. "
                    "Say send it anyway to send it, or cancel that.")
        if think:
            return "Okay, Claude will think it over. I'll tell you when it answers.", THINK_NOTE
        self.house.answers.expect(job_id)
        return random.choice(ACKNOWLEDGEMENTS), QUICK_NOTE

    def ask_which(self, text: str, think: bool, candidates: list[str]) -> Reply:
        """Hold a question until you say which project it's about. The satellite asks and listens for
        the answer, if there is one; otherwise the reply asks, and you answer with "the ... one"."""
        self.pending = Pending(text, think, candidates, time.monotonic())
        question = f"Is that about {spoken_list(candidates, 'or')}?"
        prompt = (f"Claude's dispatcher has just asked the user whether their question is about "
                  f"{spoken_list(candidates, 'or')}. When they answer, call the script claude_pick_project with the "
                  f"project they named, written exactly as one of: {', '.join(candidates)}; or with \"no project\" "
                  f"if they say neither. Then say only what it returns.")
        if self.house.converse(question, prompt):
            return HOLD_ON
        return f"{question} Say the {candidates[0]} one, or neither."

    async def pick(self, body: dict[str, Any]) -> Reply:
        target = body.get("target")
        pending = self.pending
        if pending is None or time.monotonic() - pending.asked > PICK_WAIT:
            self.pending = None
            return "There's no question waiting for a project."
        if not isinstance(target, str) or not target.strip():
            return f"Is it {spoken_list(pending.candidates, 'or')}?"
        if self.house.local_only:
            self.pending = None
            return LOCAL_ONLY, LOCAL_NOTE
        heard = re.sub(r"^\s*(it's|it is|for|in|about)?\s*(the\s+)?|\s+(one|project)\s*$", "", target.strip(), flags=re.IGNORECASE)
        if same(heard) in ("neither", "none", "noproject", "neitherofthem", "noneofthem"):
            self.pending = None
            return self.queue(pending.text, pending.think, None)
        try:
            projects = self.projects()
        except NotesError:
            projects = pending.candidates
        project = next((p for p in [*pending.candidates, *projects] if same(p) == same(heard)), None)
        if project is None:
            return f"I don't know a project called {heard}. Is it {spoken_list(pending.candidates, 'or')}?"
        self.pending = None
        return self.queue(pending.text, pending.think, project)

    async def more(self, body: dict[str, Any]) -> Reply:
        """A follow-up to the last answer, in its thread, project and kind, so Claude has the
        conversation so far."""
        request = body.get("request")
        text = request.strip() if isinstance(request, str) and request.strip() else "Tell me more about that."
        if self.house.local_only:
            return LOCAL_ONLY, LOCAL_NOTE
        claimed = await self.claimed({"request": text, "think": False, "more": True})
        if claimed is not None:
            return claimed
        last = self.jobs.latest_answered(("quick", "think"))
        if last is None:
            return "There's nothing to follow up yet."
        return self.queue(text, last["kind"] == "think", last["project"], last["thread"])

    async def latest(self, body: dict[str, Any]) -> Reply:
        done = self.jobs.latest("done")
        newest = self.jobs.latest()
        if newest and (done is None or newest["id"] > done["id"]):
            # Only the newest question's state. An older answer read out with it is about something
            # else, and the local language model took one for an error in the new question.
            state = {"held": "Your last question is waiting for you to say send it anyway.",
                     "queued": "Claude hasn't started on your last question yet.",
                     "running": "Claude is still working on your last question.",
                     "failed": "Claude couldn't answer your last question."}.get(newest["status"])
            if state:
                return state
        if done is None:
            return "Claude hasn't answered anything yet."
        return said(done)

    async def approve(self, body: dict[str, Any]) -> Reply:
        if self.house.local_only:
            return "Local only is on, so nothing was sent to Claude."
        try:
            job = self.jobs.approve(self.jobs.latest_id("held"))
        except (NotFound, Conflict):
            return "There's nothing waiting to be sent."
        if job["kind"] == "quick":
            self.house.answers.expect(job["id"])
        return "Okay, I've sent it to Claude."

    async def cancel(self, body: dict[str, Any]) -> Reply:
        if self.pending is not None:
            self.pending = None
            return "Okay, I've dropped that question."
        try:
            await self.jobs.cancel(self.jobs.latest_id("queued", "held", "running"))
        except (NotFound, Conflict):
            return "There's nothing for Claude to cancel."
        return "Okay, I've cancelled it."

    async def updates(self, body: dict[str, Any]) -> Reply:
        target = body.get("target")
        if not isinstance(target, str) or not target.strip():
            return "Where should Claude's updates go?"
        try:
            option = await self.house.selects.choose(target.strip())
        except AnnounceError as err:
            if err.status == 404:
                return f"I don't know a speaker or room called {target.strip()}."
            return "Sorry, I couldn't change where Claude's updates go."
        if option == FOLLOW_ME:
            return "Okay, Claude's updates will follow you."
        return f"Okay, Claude's updates will go to {option}."

    async def follow(self, body: dict[str, Any]) -> Reply:
        return await self.updates({"target": FOLLOW_ME})

    async def project(self, body: dict[str, Any]) -> Reply:
        target = body.get("target")
        if not isinstance(target, str) or not target.strip():
            return "Which project should Claude work on?"
        try:
            option = await self.house.selects.choose_project(target.strip())
        except AnnounceError as err:
            if err.status == 404:
                return f"I don't know a project called {target.strip()}."
            return "Sorry, I couldn't change Claude's project."
        if option == AUTOMATIC:
            return "Okay, Claude will work out the project from each question."
        if option == NO_PROJECT:
            return "Okay, Claude's questions won't go in a project."
        return f"Okay, Claude's questions will go in {option}."

    async def create(self, body: dict[str, Any]) -> Reply:
        target = body.get("target")
        name = re.sub(r"^\s*((a|an|the|new)\s+)+|\s+project\s*$", "", target.strip(), flags=re.IGNORECASE) if isinstance(target, str) else ""
        if not name.strip():
            return "What should the new project be called?"
        outcome, folder = await self.create_project(name.strip())
        named = folder.replace("-", " ") if folder else name.strip()
        return {"made": f"Okay, I've made the {named} project, and Claude's questions will go in it.",
                "exists": f"There's already a project called {named}, so Claude's questions will go in that.",
                "named": "That name has a real name in it, which can't go in Claude's notes. Try another.",
                "unnamed": "A project name needs letters or numbers in it."}.get(outcome, "Sorry, I couldn't make that project.")

    async def how_things_are(self, body: dict[str, Any]) -> Reply:
        return await self.status.say(str(body.get("about") or ""), str(body.get("target") or "").strip())

    async def tool(self, body: dict[str, Any]) -> Reply:
        """What the tool says isn't for reading out as it is, so the note tells the model to answer from it."""
        name = body.get("tool")
        if not isinstance(name, str) or not name.strip():
            return "Which tool?"
        said = await self.toolbox.use(name.strip(), body.get("input"))
        if said.asking:
            return HOLD_ON, CONFIRM_NOTE
        return (f"That didn't work: {said.text}.", TOOL_FAILED_NOTE) if said.failed else (said.text, TOOL_NOTE)