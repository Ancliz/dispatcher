"""Answers: says finished jobs. A quick voice question's spoken line follows the acknowledgement as soon
as Claude has written it, without the chime; anything else is announced once it's done. Either waits
for the satellite last spoken to to finish what it's saying first, so it isn't cut off."""

import logging, time
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

from dispatcher.announce import AnnounceError
from dispatcher.announce.speaker import Speaker
from dispatcher.jobs import Job
from dispatcher.jobs.store import Jobs

log = logging.getLogger("dispatcher")

# Spoken when a job fails; the error itself is in the job, for reading
FAILED = "Sorry, I couldn't get an answer to that."

# Longer than any SAY: line; a cap so a long result (from echo, say) isn't read out for minutes
LONGEST = 1000


def said(job: Job) -> str:
    """A finished job's spoken line, or its result if it has none, cut to LONGEST."""
    return (job["say"] or job["result"] or "").strip()[:LONGEST]


def spoken(job: Job) -> str:
    """What to say for a finished job: its spoken line (or result), or that it failed."""
    if job["status"] == "done":
        return said(job) or "Done."
    return FAILED


class Answers:
    """`until_quiet()` waits for the satellite last spoken to to finish, and `spawn(coroutine, name)`
    runs something that speaks in the background."""

    def __init__(self, speaker: Speaker, jobs: Jobs, until_quiet: Callable[[], Awaitable[float]],
                 spawn: Callable[[Coroutine[Any, Any, None], str], None]):
        self.speaker = speaker
        self.jobs = jobs
        self.until_quiet = until_quiet
        self.spawn = spawn
        self.asked_by_voice: dict[int, float] = {}  # quick job id -> when it was acknowledged (monotonic)
        self.followed: set[int] = set()  # jobs whose spoken line followed the acknowledgement, so not announced again

    def expect(self, job_id: int) -> None:
        """A quick question was just acknowledged by voice, so its answer follows straight away."""
        self.asked_by_voice[job_id] = time.monotonic()

    def follow_up(self, job_id: int, message: str) -> bool:
        """Say a quick voice question's answer straight after the acknowledgement, without the chime.
        Returns whether the job was asked by voice, so this is its announcement."""
        asked = self.asked_by_voice.pop(job_id, None)
        if asked is None:
            return False
        self.followed.add(job_id)
        self.spawn(self.say(job_id, message, asked), f"follow-up-{job_id}")
        return True

    def finished(self, job: Job) -> None:
        """Called by the job store as each announced kind of job ends done or failed. A quick voice
        question whose spoken line has already followed the acknowledgement isn't announced again; one
        that never had a spoken line (it failed, say) follows up now."""
        if job["id"] in self.followed:
            self.followed.discard(job["id"])
            return
        if self.follow_up(job["id"], spoken(job)):
            return
        self.spawn(self.say(job["id"], spoken(job)), f"announce-{job['id']}")

    async def say(self, job_id: int, message: str, asked: float | None = None) -> None:
        """Say a job's answer once the satellite is quiet: as a follow-up if `asked` (when the question
        was acknowledged, monotonic), or announced with the chime."""
        waited = await self.until_quiet()
        # Until it was asked for; speak() returns once a satellite has finished saying it
        seconds = None if asked is None else round(time.monotonic() - asked, 3)
        try:
            choice = await self.speaker.speak(message, chime=asked is None)
        except AnnounceError as err:
            if err.status == 503:
                # Logged once by the router, or announcing isn't set up; not an error for every job
                log.debug("job %d wasn't %s: %s", job_id, "announced" if asked is None else "followed up", err)
            return
        if seconds is not None:
            log.info("followed up job %d %.1f s after saying it's on it", job_id, seconds,
                     extra={"event": "followed_up", "job": job_id, "seconds": seconds, "waited": waited,
                            "sink": choice.sink.name})
        self.jobs.announced(job_id, choice.sink.name)