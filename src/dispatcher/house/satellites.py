"""Satellites: what each voice satellite is doing, and the one last spoken to, which is where you are.
That one is remembered across restarts."""

import asyncio, logging

from dispatcher.jobs.store import Jobs

log = logging.getLogger("dispatcher")

# A satellite in one of these states is busy with a command, so a follow-up waits for it to finish
BUSY = ("listening", "processing", "responding")

# The longest a follow-up waits for the satellite, in seconds, in case its state never comes back
QUIET_WAIT = 15


class Satellites:
    """Keeps the satellite last spoken to in the job store's state, as last_satellite."""

    def __init__(self, jobs: Jobs):
        self.jobs = jobs
        self.states: dict[str, str] = {}  # assist satellite -> its state
        self.moved = asyncio.Event()

    def last(self) -> str | None:
        """The satellite last spoken to."""
        return self.jobs.recall("last_satellite")

    def heard(self, satellite: str) -> None:
        """A satellite started processing a command, so you're near it."""
        if self.last() != satellite:
            log.info("last spoken to %s", satellite, extra={"event": "heard", "satellite": satellite})
        else:
            log.debug("last spoken to %s again", satellite)
        self.jobs.remember("last_satellite", satellite)

    def changed(self, satellite: str, state: str) -> None:
        self.states[satellite] = state
        self.moved.set()

    async def until_quiet(self) -> float:
        """Wait, up to QUIET_WAIT seconds, for the satellite last spoken to to finish what it's doing, so
        an answer doesn't cut off its reply. Returns the seconds waited."""
        satellite = self.last()
        loop = asyncio.get_running_loop()
        began = loop.time()
        while self.states.get(satellite or "") in BUSY:
            left = began + QUIET_WAIT - loop.time()
            if left <= 0:
                log.warning("%s was still %s after %d s, so the answer goes ahead", satellite,
                            self.states.get(satellite or ""), QUIET_WAIT,
                            extra={"event": "satellite_busy", "satellite": satellite})
                break
            self.moved.clear()
            try:
                await asyncio.wait_for(self.moved.wait(), left)
            except TimeoutError:
                pass
        return round(loop.time() - began, 3)