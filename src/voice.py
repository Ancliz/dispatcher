"""The voice commands, as Home Assistant's intent scripts send them to POST /voice.

Each answers with the sentence for the voice assistant to say, so the wording lives here and Home
Assistant only passes commands on. What was asked is never logged.
"""

import random

from aiohttp import web

import announce, gateway, jobs
from announcer import LONGEST, AnnounceError, Announcer, json_body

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


def spoken_list(items):
    """"a", "a and b", "a, b and c"."""
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


class Voice:
    def __init__(self, announcer: Announcer):
        self.announcer = announcer
        self.jobs: jobs.Jobs | None = None  # set once the job store exists

    async def handle(self, request):
        """What Home Assistant's voice commands call. Always answers 200 with {"speech": ...}, the
        sentence to say, because Home Assistant's rest_command can't read the body of an error.
        {"action": "ask", "request": ..., "think": false}, "latest", "approve", "cancel",
        {"action": "updates", "target": ...} and "follow"."""
        body = await json_body(request)
        action = body.get("action") if body else None
        handlers = {"ask": self.ask, "latest": self.latest, "approve": self.approve,
                    "cancel": self.cancel, "updates": self.updates, "follow": self.follow}
        if action not in handlers:
            return web.json_response({"error": f"'action' must be one of {', '.join(handlers)}"}, status=400)
        assert body is not None
        return web.json_response({"speech": await handlers[action](body)})

    async def ask(self, body):
        text, think = body.get("request"), body.get("think") is True
        if not isinstance(text, str) or not text.strip():
            return "I didn't catch the question."
        assert self.jobs is not None
        try:
            job_id, held = self.jobs.add("think" if think else "quick", text.strip(), project=self.announcer.project())
        except gateway.GatewayError:
            return "I can't ask Claude right now: the privacy check isn't working, so nothing was sent."
        except ValueError:
            return "Sorry, I couldn't queue that for Claude."
        if held:
            return (f"That mentions {spoken_list(held)}, so I've held it. "
                    "Say send it anyway to send it, or cancel that.")
        if think:
            return "Okay, Claude will think it over. I'll tell you when it answers."
        self.announcer.expect(job_id)
        return random.choice(ACKNOWLEDGEMENTS)

    async def latest(self, body):
        assert self.jobs is not None
        done = self.jobs.latest("done")
        newest = self.jobs.latest()
        before = ""
        if newest and (done is None or newest["id"] > done["id"]):
            before = {"held": "Your last question is waiting for you to say send it anyway. ",
                      "queued": "Claude hasn't started on your last question yet. ",
                      "running": "Claude is still working on your last question. ",
                      "failed": "Claude couldn't answer your last question. "}.get(newest["status"], "")
        if done is None:
            return before + ("" if before else "Claude hasn't answered anything yet.")
        answer = (done["say"] or done["result"] or "").strip()[:LONGEST]
        return before + ("Before that, Claude said: " if before else "") + answer

    async def approve(self, body):
        assert self.jobs is not None
        try:
            job = self.jobs.approve(self.newest("held"))
        except (jobs.NotFound, jobs.Conflict):
            return "There's nothing waiting to be sent."
        if job["kind"] == "quick":
            self.announcer.expect(job["id"])
        return "Okay, I've sent it to Claude."

    async def cancel(self, body):
        assert self.jobs is not None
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

    def newest(self, *statuses):
        """The id of the newest job with one of `statuses`. Raises jobs.NotFound if there's none."""
        assert self.jobs is not None
        job = self.jobs.latest(*statuses)
        if job is None:
            raise jobs.NotFound("no such job")
        return job["id"]