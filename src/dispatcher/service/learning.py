"""Learner: reads the home's names from Home Assistant when the service starts and every
DISPATCH_LEARN_HOURS, and adds them to learned.json, so the gateway replaces them too."""

import asyncio, logging, os, time

from dispatcher.homeassistant import HomeAssistantError
from dispatcher.homeassistant.names import changes, fetch, names, union
from dispatcher.privacy import PrivacyGatewayError
from dispatcher.privacy.files import read_learned, save_learned

log = logging.getLogger("dispatcher")


class Learner:
    def __init__(self, url: str, token: str, path: str, hours: float):
        """`path` is learned.json."""
        self.url = url
        self.token = token
        self.path = path
        self.hours = hours
        self.last: float | None = None  # Unix time of the last successful learn, for metrics

    async def learn(self) -> None:
        """Read the names, and add the new ones to learned.json."""
        found = names(await fetch(self.url, self.token))
        try:
            old = read_learned(self.path)
        except PrivacyGatewayError as err:
            log.warning("starting learned.json afresh: %s", err, extra={"event": "learn_reset"})
            old = {}
        added, missing = changes(old, found)
        merged = union(old, found)
        if added or not os.path.exists(self.path):
            save_learned(self.path, merged)
        self.last = time.time()
        counts = {kind: len(values) for kind, values in merged.items()}
        # Counts only: the names themselves never go in the log
        log.info("learned %d name(s) from Home Assistant, %d new; %d no longer there but kept",
                 sum(counts.values()), added, missing,
                 extra={"event": "learned", "names": sum(counts.values()), "new": added, "missing": missing,
                        "types": counts})

    async def run(self) -> None:
        """Learn now and every DISPATCH_LEARN_HOURS. After a failure, try again in 5 minutes."""
        while True:
            try:
                await self.learn()
                delay = self.hours * 3600
            except HomeAssistantError as err:
                log.warning("cannot learn names from Home Assistant: %s", err, extra={"event": "learn_failed", "reason": str(err)})
                delay = min(300, self.hours * 3600)
            except OSError as err:
                log.error("cannot save learned names: %s", err, extra={"event": "learn_failed", "reason": str(err)})
                delay = min(300, self.hours * 3600)
            await asyncio.sleep(delay)