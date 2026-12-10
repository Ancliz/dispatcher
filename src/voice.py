"""The voice commands, as Home Assistant's intent scripts send them to POST /voice.

Each answers with the sentence for the voice assistant to say, so the wording lives here and Home
Assistant only passes commands on. What was asked is never logged.
"""

import random, re, time
from dataclasses import dataclass
from datetime import datetime

from aiohttp import web

import announce, gateway, jobs
import notes
from announcer import AUTOMATIC, LONGEST, NO_PROJECT, AnnounceError, Announcer, json_body, same_name

# Replies to a quick voice question, one picked at random. Each is fixed text, so after its first use
# Home Assistant has its speech cached and it plays at once; the answer's spoken line follows as soon
# as Claude has written it. Keep them short: the answer waits for the satellite to finish
ACKNOWLEDGEMENTS = [
    "On it.",
    "Will do, sir.",
    "I'll get onto it, sir.",
    "Right away, sir.",
    "Leave it with me.",
    "Checking now, sir.",
    "One moment, sir."
]


# Said while the satellite gets ready to ask which project a question is about. Fixed, so it's cached
HOLD_ON = "Hold on."

# Said, and sent to the local language model, when a question would go to Claude while local only is on
LOCAL_ONLY = "Local only is on, so Claude wasn't asked."
LOCAL_NOTE = "Nothing was sent to Claude, because it is switched off. Answer the question yourself instead of saying this."

# Sent to the local language model with the reply to a queued question, never spoken. Without them it
# often fetched Claude's answer or asked again straight after, then answered itself over Claude.
QUICK_NOTE = ("Claude has the question and will say its answer aloud by itself in a moment. "
              "Say only the speech above, then stop: no other tools.")
THINK_NOTE = ("Claude has the question and will say its answer aloud by itself once it has thought it over. "
              "Say only the speech above, then stop: no other tools.")

# How long a question waits for you to say which project it's about, in seconds
PICK_WAIT = 180

# A question asked within this many seconds of Claude's last answer carries on its conversation, the
# way Home Assistant keeps its own going for five minutes. The language model passes on follow-ups
# such as "and the other one?" as they were said, so Claude needs what came before
FOLLOW_SECONDS = 300


def spoken_list(items, last="and"):
    """"a", "a and b", "a, b and c"; or with last="or", "a, b or c"."""
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + f" {last} " + items[-1]


def carries_on(found, project):
    """Whether a question can carry on a conversation in `project`: it isn't clearly about another
    project (`found`, a notes.Inference), and the dropdown, if set to a project or No project,
    agrees."""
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
    def __init__(self, announcer: Announcer, project_for=lambda text: notes.Inference(None, "none chosen"),
                 create_project=None):
        """`project_for` says which notes project a new question goes in (a notes.Inference).
        `create_project(name)` makes one and puts new questions in it, and is awaited for (outcome,
        folder), as Dispatcher.create_project describes."""
        self.announcer = announcer
        self.project_for = project_for
        self.create_project = create_project
        self.pending: Pending | None = None
        self.jobs: jobs.Jobs | None = None  # set once the job store exists

    async def handle(self, request):
        """What Home Assistant's voice commands call. Always answers 200 with {"speech": ...}, the
        sentence to say, because Home Assistant's rest_command can't read the body of an error. When a
        question has been queued, "note" tells the local language model what happens next.
        {"action": "ask", "request": ..., "think": false}, "latest", "approve", "cancel",
        {"action": "updates", "target": ...}, "follow", {"action": "project", "target": ...}, where
        the target is a project, "automatic" or "no project", and {"action": "pick", "target": ...},
        the answer to "which project is that about?", {"action": "more", "request": ...}, a
        follow-up to the last answer ("tell me more" without a request), and {"action": "create",
        "target": ...}, a new project to make and put questions in."""
        body = await json_body(request)
        action = body.get("action") if body else None
        handlers = {"ask": self.ask, "latest": self.latest, "approve": self.approve,
                    "cancel": self.cancel, "updates": self.updates, "follow": self.follow, "project": self.project,
                    "pick": self.pick, "more": self.more, "create": self.create}
        if action not in handlers:
            return web.json_response({"error": f"'action' must be one of {', '.join(handlers)}"}, status=400)
        assert body is not None
        result = await handlers[action](body)
        speech, note = result if isinstance(result, tuple) else (result, None)
        return web.json_response({"speech": speech, **({"note": note} if note else {})})

    async def ask(self, body):
        text, think = body.get("request"), body.get("think") is True
        if not isinstance(text, str) or not text.strip():
            return "I didn't catch the question."
        if self.announcer.local_only:
            return LOCAL_ONLY, LOCAL_NOTE
        found = self.project_for(text.strip())
        last = self.recent()
        if last is not None and carries_on(found, last["project"]):
            return self.queue(text.strip(), think, last["project"], last["thread"])
        if found.candidates:
            return self.ask_which(text.strip(), think, found.candidates)
        return self.queue(text.strip(), think, found.project)

    def recent(self):
        """Claude's last answer to a question, if it came within FOLLOW_SECONDS."""
        assert self.jobs is not None
        last = self.jobs.latest_answered(("quick", "think"))
        if last is None or not last["finished"]:
            return None
        age = datetime.now().astimezone() - datetime.fromisoformat(last["finished"])
        return last if age.total_seconds() < FOLLOW_SECONDS else None

    def queue(self, text, think, project, thread=None):
        """Queue a question and say so, with a note for the language model, or say why it wasn't."""
        assert self.jobs is not None
        try:
            job_id, held = self.jobs.add("think" if think else "quick", text, thread, project)
        except gateway.GatewayError:
            return "I can't ask Claude right now: the privacy check isn't working, so nothing was sent."
        except ValueError:
            return "Sorry, I couldn't queue that for Claude."
        if held:
            return (f"That mentions {spoken_list(held)}, so I've held it. "
                    "Say send it anyway to send it, or cancel that.")
        if think:
            return "Okay, Claude will think it over. I'll tell you when it answers.", THINK_NOTE
        self.announcer.expect(job_id)
        return random.choice(ACKNOWLEDGEMENTS), QUICK_NOTE

    def ask_which(self, text, think, candidates):
        """Hold a question until you say which project it's about. The satellite asks and listens for
        the answer, if there is one; otherwise the reply asks, and you answer with "the ... one"."""
        self.pending = Pending(text, think, candidates, time.monotonic())
        question = f"Is that about {spoken_list(candidates, 'or')}?"
        prompt = (f"Claude's dispatcher has just asked the user whether their question is about "
                  f"{spoken_list(candidates, 'or')}. When they answer, call the script claude_pick_project with the "
                  f"project they named, written exactly as one of: {', '.join(candidates)}; or with \"no project\" "
                  f"if they say neither. Then say only what it returns.")
        if self.announcer.converse(question, prompt):
            return HOLD_ON
        return f"{question} Say the {candidates[0]} one, or neither."

    async def pick(self, body):
        target = body.get("target")
        pending = self.pending
        if pending is None or time.monotonic() - pending.asked > PICK_WAIT:
            self.pending = None
            return "There's no question waiting for a project."
        if not isinstance(target, str) or not target.strip():
            return f"Is it {spoken_list(pending.candidates, 'or')}?"
        if self.announcer.local_only:
            self.pending = None
            return LOCAL_ONLY, LOCAL_NOTE
        heard = re.sub(r"^\s*(it's|it is|for|in|about)?\s*(the\s+)?|\s+(one|project)\s*$", "", target.strip(), flags=re.IGNORECASE)
        if same_name(heard) in ("neither", "none", "noproject", "neitherofthem", "noneofthem"):
            self.pending = None
            return self.queue(pending.text, pending.think, None)
        try:
            projects = self.announcer.projects()
        except notes.NotesError:
            projects = pending.candidates
        project = next((p for p in [*pending.candidates, *projects] if same_name(p) == same_name(heard)), None)
        if project is None:
            return f"I don't know a project called {heard}. Is it {spoken_list(pending.candidates, 'or')}?"
        self.pending = None
        return self.queue(pending.text, pending.think, project)

    async def more(self, body):
        """A follow-up to the last answer, in its thread, project and kind, so Claude has the
        conversation so far."""
        assert self.jobs is not None
        request = body.get("request")
        text = request.strip() if isinstance(request, str) and request.strip() else "Tell me more about that."
        if self.announcer.local_only:
            return LOCAL_ONLY, LOCAL_NOTE
        last = self.jobs.latest_answered(("quick", "think"))
        if last is None:
            return "There's nothing to follow up yet."
        return self.queue(text, last["kind"] == "think", last["project"], last["thread"])

    async def latest(self, body):
        assert self.jobs is not None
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
        return (done["say"] or done["result"] or "").strip()[:LONGEST]

    async def approve(self, body):
        assert self.jobs is not None
        if self.announcer.local_only:
            return "Local only is on, so nothing was sent to Claude."
        try:
            job = self.jobs.approve(self.newest("held"))
        except (jobs.NotFound, jobs.Conflict):
            return "There's nothing waiting to be sent."
        if job["kind"] == "quick":
            self.announcer.expect(job["id"])
        return "Okay, I've sent it to Claude."

    async def cancel(self, body):
        assert self.jobs is not None
        if self.pending is not None:
            self.pending = None
            return "Okay, I've dropped that question."
        try:
            await self.jobs.cancel(self.newest("queued", "held", "running"))
        except (jobs.NotFound, jobs.Conflict):
            return "There's nothing for Claude to cancel."
        return "Okay, I've cancelled it."

    async def updates(self, body):
        target = body.get("target")
        if not isinstance(target, str) or not target.strip():
            return "Where should Claude's updates go?"
        try:
            option = await self.announcer.choose(target.strip())
        except AnnounceError as err:
            if err.status == 404:
                return f"I don't know a speaker or room called {target.strip()}."
            return "Sorry, I couldn't change where Claude's updates go."
        if option == announce.FOLLOW_ME:
            return "Okay, Claude's updates will follow you."
        return f"Okay, Claude's updates will go to {option}."

    async def follow(self, body):
        return await self.updates({"target": announce.FOLLOW_ME})

    async def project(self, body):
        target = body.get("target")
        if not isinstance(target, str) or not target.strip():
            return "Which project should Claude work on?"
        try:
            option = await self.announcer.choose_project(target.strip())
        except AnnounceError as err:
            if err.status == 404:
                return f"I don't know a project called {target.strip()}."
            return "Sorry, I couldn't change Claude's project."
        if option == AUTOMATIC:
            return "Okay, Claude will work out the project from each question."
        if option == NO_PROJECT:
            return "Okay, Claude's questions won't go in a project."
        return f"Okay, Claude's questions will go in {option}."

    async def create(self, body):
        target = body.get("target")
        name = re.sub(r"^\s*((a|an|the|new)\s+)+|\s+project\s*$", "", target.strip(), flags=re.IGNORECASE) if isinstance(target, str) else ""
        if not name.strip():
            return "What should the new project be called?"
        if self.create_project is None:
            return "Sorry, I can't make projects here."
        outcome, folder = await self.create_project(name.strip())
        said = folder.replace("-", " ") if folder else name.strip()
        return {"made": f"Okay, I've made the {said} project, and Claude's questions will go in it.",
                "exists": f"There's already a project called {said}, so Claude's questions will go in that.",
                "named": "That name has a real name in it, which can't go in Claude's notes. Try another.",
                "unnamed": "A project name needs letters or numbers in it."}.get(outcome, "Sorry, I couldn't make that project.")

    def newest(self, *statuses):
        """The id of the newest job with one of `statuses`. Raises jobs.NotFound if there's none."""
        assert self.jobs is not None
        job = self.jobs.latest(*statuses)
        if job is None:
            raise jobs.NotFound("no such job")
        return job["id"]