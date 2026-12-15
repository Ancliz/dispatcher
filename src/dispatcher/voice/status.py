"""Quick answers about the services themselves, said without the local model: whether it's up and what it's
doing, and what Claude is. Home Assistant matches the question and the answer is put together here, so
they work while the model is busy or down.

ollama-primer, in front of the model, knows what it's doing and words that itself (its GET /status, "say").
Claude's side comes from the jobs, which include Claude Code's."""

import logging, time
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, cast

import aiohttp

from dispatcher.jobs import Job
from dispatcher.jobs.store import Jobs

log = logging.getLogger("dispatcher")

# The primer gives llama-server 2 seconds, so this covers that; Home Assistant gives the whole command 10
PRIMER_SECONDS = 4
# What each question about the model is called in the primer's answer
LLM = {"llm": "reachable", "llm_doing": "doing", "llm_last": "last", "llm_running": "running", "llm_speed": "speed",
       "llm_model": "model", "llm_failure": "failure"}
NO_PRIMER = "I haven't been told where the language model is."
PRIMER_DOWN = "I can't tell: the primer in front of the language model isn't answering."

# Jobs that don't ask Claude anything
NOT_CLAUDE = ("echo", "redact")
NAMES = {"quick": "a quick question", "think": "a think question", "claude_code": "something for Claude Code"}


def length(seconds: float) -> str:
    """A stretch of time as it's said: "8 seconds", "2 minutes", "3 hours"."""
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= (size if unit == "minute" else 1.5 * size):
            count = round(seconds / size)
            return f"{count} {unit}{'' if count == 1 else 's'}"
    count = round(seconds)
    return "under a second" if count < 1 else f"{count} second{'' if count == 1 else 's'}"


def at(stamp: float) -> str:
    """When something was: "at 14:05, 3 minutes ago", with the day if it wasn't today."""
    ago = time.time() - stamp
    if ago < 20:
        return "just now"
    when, now = datetime.fromtimestamp(stamp), datetime.now()
    day = "" if when.date() == now.date() else f" on {when:%A}" if ago < 6 * 86400 else f" on {when.day} {when:%B}"
    return f"at {when.hour}:{when:%M}{day}, {length(ago)} ago"


def stamp(iso: str) -> float:
    return datetime.fromisoformat(iso).timestamp()


def name(job: Job) -> str:
    kind = job["kind"] or ""
    return NAMES.get(kind, kind.replace("_", " "))


class Status:
    """`primer` is ollama-primer's address, or "" for none."""

    def __init__(self, jobs: Jobs, primer: str):
        self.jobs = jobs
        self.primer = primer.rstrip("/")
        self.session: aiohttp.ClientSession | None = None
        self.questions: dict[str, Callable[[str], Awaitable[str]]] = {
            **{about: self.llm(about) for about in LLM}, "thinking": self.thinking,
            "claude": self.plain(self.claude), "claude_last": self.plain(self.claude_last),
            "claude_running": self.plain(self.claude_running), "waiting": self.plain(self.waiting)}

    async def close(self) -> None:
        if self.session is not None:
            await self.session.close()

    async def say(self, about: str, target: str = "") -> str:
        """The answer to a question, one of `questions`, about `target` if it needs one."""
        if about not in self.questions:
            return "I don't know how to check that."
        began = time.monotonic()
        said = await self.questions[about](target)
        seconds = round(time.monotonic() - began, 2)
        log.info("said how things are (%s) in %.1f s", about, seconds,
                 extra={"event": "status_asked", "about": about, "seconds": seconds})
        return said

    @staticmethod
    def plain(say: Callable[[], str]) -> Callable[[str], Awaitable[str]]:
        async def answer(target: str) -> str:
            return say()
        return answer

    # The local model

    async def primer_says(self, what: str) -> str:
        if not self.primer:
            return NO_PRIMER
        if self.session is None:
            self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=PRIMER_SECONDS))
        try:
            async with self.session.get(f"{self.primer}/status") as response:
                body: Any = await response.json(content_type=None)
            said = cast(dict[str, Any], body)["say"][what]
        except (aiohttp.ClientError, TimeoutError, ValueError, KeyError, TypeError) as err:
            log.warning("couldn't ask the primer how the model is: %s", type(err).__name__,
                        extra={"event": "primer_unreachable", "reason": type(err).__name__})
            return PRIMER_DOWN
        return str(said)

    def llm(self, about: str) -> Callable[[str], Awaitable[str]]:
        async def answer(target: str) -> str:
            return await self.primer_says(LLM[about])
        return answer

    async def thinking(self, target: str) -> str:
        """"Is it thinking?": the model, and Claude too if it's working."""
        said = await self.primer_says("doing")
        return f"{said} Claude is working too." if self.working() else said

    # Claude

    def working(self) -> list[Job]:
        """Claude's jobs under way, the longest running first."""
        return [j for j in reversed(self.jobs.recent(0)) if j["status"] == "running" and j["kind"] not in NOT_CLAUDE]

    def claude(self) -> str:
        jobs = [j for j in self.jobs.recent(0) if j["kind"] not in NOT_CLAUDE]
        running, queued = self.working(), sum(j["status"] == "queued" for j in jobs)
        held = " " + self.waiting() if any(j["status"] == "held" for j in jobs) else ""
        if not running:
            return ("Claude hasn't started yet: a question is waiting." if queued else "Claude is idle.") + held
        doing = " and ".join(f"on {name(j)} for {length(time.time() - stamp(j['started'] or j['created']))}" for j in running)
        more = f" {queued} more {'is' if queued == 1 else 'are'} waiting to start." if queued else ""
        return f"Claude is working {doing}.{more}{held}"

    def latest(self) -> Job | None:
        return self.jobs.newest(f"started IS NOT NULL AND kind NOT IN ({', '.join('?' * len(NOT_CLAUDE))})", NOT_CLAUDE)

    def claude_last(self) -> str:
        job = self.latest()
        if job is None:
            return "Claude hasn't had a job yet."
        began = f"Claude's last job was {name(job)}. It started {at(stamp(job['started']))}."
        if job["status"] == "running":
            return f"{began} It's still going."
        if not job["finished"]:
            return began
        took = length(stamp(job["finished"]) - stamp(job["started"]))
        how = {"failed": f"It failed after {took}.", "cancelled": f"It was cancelled after {took}."}
        return f"{began} {how.get(job['status'], f'It took {took}.')}"

    def claude_running(self) -> str:
        if running := self.working():
            return f"{length(time.time() - stamp(running[0]['started'] or running[0]['created']))} so far.".capitalize()
        job = self.latest()
        if job is None or not job["finished"]:
            return "Claude isn't working on anything."
        return f"Claude isn't working on anything. Its last job took {length(stamp(job['finished']) - stamp(job['started']))}."

    def waiting(self) -> str:
        """The questions held until you say to send them."""
        held = sum(j["status"] == "held" for j in self.jobs.recent(0))
        if not held:
            return "Nothing's waiting for you."
        return (f"{'One question is' if held == 1 else f'{held} questions are'} waiting for you to say send it anyway.")