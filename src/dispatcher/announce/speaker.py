"""Speaker: says a message where the router chooses, or on a sink asked for by name, and falls back
once to another sink if the one chosen refuses."""

import logging, time
from collections.abc import Awaitable, Callable
from datetime import datetime

from dispatcher.announce import AnnounceError
from dispatcher.announce.router import Choice, Router
from dispatcher.announce.targets import TargetsError, call
from dispatcher.homeassistant import HomeAssistantError
from dispatcher.homeassistant.client import Client

log = logging.getLogger("dispatcher")


class Speaker:
    """`home` is None when HA_URL and HA_TOKEN aren't set. `last_satellite()` gives the satellite last
    spoken to, and `targets_changed()` is awaited when targets.yaml has been read again."""

    def __init__(self, home: Client | None, router: Router, override_entity: str,
                 last_satellite: Callable[[], str | None], targets_changed: Callable[[], Awaitable[None]]):
        self.home = home
        self.router = router
        self.override_entity = override_entity
        self.last_satellite = last_satellite
        self.targets_changed = targets_changed

    async def speak(self, message: str, sink: str | None = None, title: str = "Claude", chime: bool = True) -> Choice:
        """Say `message` where the router chooses, or on `sink` (a sink, alias or area) if given; on a
        satellite, after its chime unless `chime` is false. Returns the Choice. Raises AnnounceError if
        nothing was said. The message is never logged."""
        if self.home is None:
            raise AnnounceError("set HA_URL and HA_TOKEN to announce anything")
        try:
            if self.router.load():
                await self.targets_changed()
        except TargetsError as err:
            raise AnnounceError(str(err)) from None
        if sink is not None:
            found = self.router.find(sink)
            if found is None:
                raise AnnounceError(f"{sink!r} isn't a sink, alias or area in targets.yaml", status=404)
            choice = Choice(found, "asked")
        else:
            try:
                override = await self.home.state(self.override_entity)
            except HomeAssistantError as err:
                self.unsaid(str(err))
                raise AnnounceError(str(err), status=502) from None
            choice = self.router.resolve(override, self.last_satellite(), datetime.now().time())
        failed = None  # the sink that couldn't say it, when this is a fallback
        while True:
            domain, service, data = call(choice.sink, message, self.router.targets.tts, title, chime)
            began = time.monotonic()
            try:
                await self.home.call(domain, service, data)
                break
            except HomeAssistantError as err:
                self.unsaid(str(err), choice)
                # A sink the router chose gets one more try elsewhere, so the answer isn't lost; one asked
                # for by name doesn't
                fallback = None
                if sink is None and choice.reason != "fallback":
                    fallback = self.router.fallback(choice, self.last_satellite(), datetime.now().time())
                if fallback is None:
                    raise AnnounceError(str(err), status=502) from None
                log.warning("falling back to %s, since %s couldn't say it", fallback.sink.name, choice.sink.name,
                            extra={"event": "announce_fallback", "sink": fallback.sink.name, "failed": choice.sink.name})
                failed, choice = choice.sink.name, fallback
        seconds = round(time.monotonic() - began, 3)
        log.info("announced on %s (%s) in %.1f s", choice.sink.name,
                 f"fell back from {failed}" if failed else choice.reason, seconds,
                 extra={"event": "announced", "sink": choice.sink.name, "sink_kind": choice.sink.kind,
                        "reason": choice.reason, "seconds": seconds, "chars": len(message),
                        **({"fell_back_from": failed} if failed else {})})
        return choice

    def unsaid(self, reason: str, choice: Choice | None = None) -> None:
        where = f" on {choice.sink.name}" if choice else ""
        log.error("couldn't announce%s: %s", where, reason,
                  extra={"event": "announce_failed", "reason": reason, **({"sink": choice.sink.name} if choice else {})})