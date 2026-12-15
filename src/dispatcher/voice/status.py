"""Quick answers about the services themselves, said without the local model: whether it's up and what it's
doing, what Claude is, and whether anything in the house is down. Home Assistant matches the question and the answer is put together here, so
they work while the model is busy or down.

ollama-primer, in front of the model, knows what it's doing and words that itself (its GET /status, "say").
Claude's side comes from the jobs, which include Claude Code's, and the house's from Prometheus."""

import asyncio, logging, time
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, cast

import aiohttp

from dispatcher.jobs import Job
from dispatcher.jobs.store import Jobs
from dispatcher.tools import ToolError
from dispatcher.tools.monitoring import Monitoring

log = logging.getLogger("dispatcher")

# The primer gives llama-server 2 seconds, so this covers that; Home Assistant gives the whole command 10
PRIMER_SECONDS = 4
# The services are several queries, so they're given this long in all
SERVICES_SECONDS = 8
# Problems read out, of however many there are
READ_OUT = 3
# What each question about the model is called in the primer's answer
LLM = {"llm": "reachable", "llm_doing": "doing", "llm_last": "last", "llm_running": "running", "llm_speed": "speed",
       "llm_model": "model", "llm_failure": "failure"}
NO_PRIMER = "I haven't been told where the language model is."
PRIMER_OLD = "I can't tell: the primer in front of the language model is too old to say. It needs updating."
PRIMER_DOWN = "I can't tell: the primer in front of the language model isn't answering."
NO_PROMETHEUS = "I haven't been told where Prometheus is, so I can't check."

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

    def __init__(self, jobs: Jobs, primer: str, monitoring: Monitoring):
        self.jobs = jobs
        self.primer = primer.rstrip("/")
        self.monitoring = monitoring
        self.session: aiohttp.ClientSession | None = None
        self.questions: dict[str, Callable[[str], Awaitable[str]]] = {
            **{about: self.llm(about) for about in LLM}, "thinking": self.thinking,
            "claude": self.plain(self.claude), "claude_last": self.plain(self.claude_last),
            "claude_running": self.plain(self.claude_running), "waiting": self.plain(self.waiting),
            "services": self.services, "machine": self.machine, "machine_restart": self.machine_restart,
            "report": self.report}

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
        return (await self.ask_primer(what))[0]

    async def ask_primer(self, what: str) -> tuple[str, bool]:
        """The primer's sentence, and whether the model is up."""
        if not self.primer:
            return NO_PRIMER, False
        if self.session is None:
            self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=PRIMER_SECONDS))
        try:
            async with self.session.get(f"{self.primer}/status") as response:
                body: Any = await response.json(content_type=None) if response.status != 404 else {}
            known = cast(dict[str, Any], body)
            said = known.get("say", {}).get(what)
            if said is None:  # from before /status, or before this question
                log.warning("the primer is too old to say how the model is (%s)", what,
                            extra={"event": "primer_outdated", "version": known.get("version"), "about": what})
                return PRIMER_OLD, False
            return str(said), known.get("server") == "up"
        except (aiohttp.ClientError, TimeoutError, ValueError, AttributeError) as err:
            log.warning("couldn't ask the primer how the model is: %s", type(err).__name__,
                        extra={"event": "primer_unreachable", "reason": type(err).__name__})
            return PRIMER_DOWN, False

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

    # The house

    async def checked(self, check: Callable[[], Awaitable[str]]) -> str:
        """What a check of Prometheus says, or why it couldn't be done."""
        if not self.monitoring.prometheus:
            return NO_PROMETHEUS
        try:
            async with asyncio.timeout(SERVICES_SECONDS):
                return await check()
        except ToolError as err:
            return f"I can't check: {str(err).partition(' (')[0]}."  # without the error's name
        except TimeoutError:
            return "I can't check: Prometheus is taking too long."

    async def services(self, target: str) -> str:
        async def check() -> str:
            found = await self.monitoring.problems()
            if not found:
                return "Everything's up."
            more = len(found) - READ_OUT
            rest = f", and {more} more" if more > 0 else ""
            return f"{len(found)} problem{'' if len(found) == 1 else 's'}: {'; '.join(found[:READ_OUT])}{rest}."
        return await self.checked(check)

    async def machine(self, target: str) -> str:
        async def check() -> str:
            found = await self.monitoring.machine(target)
            if found is None:
                return f"I don't know a machine called {target}."
            name, up, boot = found
            if not up:
                return f"{name} isn't reporting, so it's down or cut off."
            return f"{name} is up" + (f", and has been for {length(time.time() - boot)}." if boot else ".")
        return await self.checked(check)

    async def machine_restart(self, target: str) -> str:
        async def check() -> str:
            found = await self.monitoring.machine(target)
            if found is None:
                return f"I don't know a machine called {target}."
            name, up, boot = found
            gone = "" if up else " It isn't reporting now."
            return (f"{name} last started {at(boot)}." if boot else f"I can't tell when {name} last started.") + gone
        return await self.checked(check)

    async def report(self, target: str) -> str:
        """The model, Claude and the house's services, whatever's wrong first."""
        (model, up), services = await asyncio.gather(self.ask_primer("reachable"), self.services(""))
        said = [(services == "Everything's up.", services), (up, model), (True, self.claude())]
        return " ".join(text for _, text in sorted(said, key=lambda s: s[0]))