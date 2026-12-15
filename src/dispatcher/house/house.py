"""House: follows Home Assistant over the websocket while the service runs, if HA_URL and HA_TOKEN are
set, and holds the parts that act on what it hears: the satellites, the dropdowns, the local only
switch and conversation mode, and the speaker and answers that say things."""

import argparse, asyncio, logging, os, time
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

from dispatcher.announce.answers import Answers
from dispatcher.announce.router import Router
from dispatcher.announce.speaker import Speaker
from dispatcher.announce.targets import TargetsError
from dispatcher.homeassistant import HomeAssistantError
from dispatcher.homeassistant.client import Client
from dispatcher.house.satellites import Satellites
from dispatcher.house.selects import Selects
from dispatcher.house.talk import CLIP_PATH, Talk
from dispatcher.jobs.store import Jobs

log = logging.getLogger("dispatcher")

# What counts as yes or no to a question that confirms an action, as Home Assistant's sentence matcher
# reads them. Anything else, or nothing, is no
ANSWERS = {
    "yes": ["yes", "yes please", "yeah", "yep", "do it", "go ahead", "confirm", "confirmed", "sure", "okay",
            "yes do it"],
    "no": ["no", "no thanks", "nope", "don't", "don't do it", "cancel", "stop", "leave it", "never mind"]
}
# Said when the question couldn't be asked at all, so nothing was done
UNASKED = "Sorry, I couldn't ask for a yes, so I've left it."

# How long conversation mode's switch has to change once it's asked to, in seconds
SWITCH_WAIT = 3.0


class House:
    """Make it inside the event loop. `args` are the service's options, and `projects()` lists the
    notes projects; it may raise NotesError."""

    def __init__(self, args: argparse.Namespace, jobs: Jobs, projects: Callable[[], list[str]]):
        self.args = args
        self.home = Client(args.ha_url, args.ha_token) if args.ha_url and args.ha_token else None
        self.router = Router(os.path.join(args.data, "targets.yaml"))
        self.connected = False
        self.local_only = False  # while the local only switch is on, nothing goes to Claude
        self.speaking: set[asyncio.Task[None]] = set()
        self.satellites = Satellites(jobs)
        self.selects = Selects(self.home, jobs, self.router, projects, args.override_entity, args.project_entity)
        self.speaker = Speaker(self.home, self.router, args.override_entity, self.satellites.last, self.targets_changed)
        self.answers = Answers(self.speaker, jobs, self.satellites.until_quiet, self.spawn)
        self.talk = None
        if self.home and args.url and args.talk_entity:
            self.talk = Talk(self.home, args.talk_entity, args.url.rstrip("/") + CLIP_PATH, args.talk_minutes,
                             self.satellites.last, self.satellites.states.get, args.listen_seconds)
        self.watcher: asyncio.Task[None] | None = None
        self.lister: asyncio.Task[None] | None = None

    def start(self) -> None:
        """Load targets.yaml and follow Home Assistant, if HA_URL and HA_TOKEN are set."""
        if self.home is None:
            return
        try:
            self.router.load()
        except TargetsError:
            pass  # logged; announcing fails until targets.yaml is fixed, and it's read again then
        if self.talk is None:
            log.info("conversation mode is off: set DISPATCH_URL so satellites can reach the dispatcher")
        self.watcher = asyncio.create_task(self.keep_watching(), name="watcher")
        self.lister = asyncio.create_task(self.selects.keep_listing_projects(lambda: self.connected), name="projects")

    async def stop_watching(self) -> None:
        tasks = [t for t in (self.watcher, self.lister) if t]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def stop(self) -> None:
        """Cut short anything still being said, and close the connection. Called after the workers
        have stopped, so no new announcement starts; one cut short isn't said again."""
        for task in list(self.speaking):
            task.cancel()
        await asyncio.gather(*self.speaking, return_exceptions=True)
        if self.home:
            await self.home.close()

    def spawn(self, coroutine: Coroutine[Any, Any, None], name: str) -> None:
        """Run something that speaks in the background; stop() cuts it short."""
        task = asyncio.create_task(coroutine, name=name)
        self.speaking.add(task)
        task.add_done_callback(self.speaking.discard)

    async def targets_changed(self) -> None:
        """targets.yaml was read again, so the override's options may have changed."""
        if self.connected:
            await self.selects.fill()

    async def start_talking(self) -> None:
        """Turn conversation mode on, if there is one. A failure is logged, not raised."""
        if self.home is None or self.talk is None or self.talk.on:
            return
        try:
            await self.home.call("input_boolean", "turn_on", {"entity_id": self.talk.entity})
        except HomeAssistantError as err:
            log.warning("couldn't turn conversation mode on: %s", err,
                        extra={"event": "talk_failed", "satellite": None, "reason": str(err)})

    async def switch_talk(self, on: bool) -> None:
        """Turn conversation mode on or off, and wait until it is. Raises HomeAssistantError if it can't be,
        or if the switch doesn't change: Home Assistant accepts turning on one that doesn't exist."""
        if self.home is None or self.talk is None:
            raise HomeAssistantError("it isn't set up; it needs DISPATCH_URL and Home Assistant")
        if self.talk.on == on:
            self.talk.keep()
            return
        await self.home.call("input_boolean", "turn_on" if on else "turn_off", {"entity_id": self.talk.entity})
        deadline = time.monotonic() + SWITCH_WAIT
        while self.talk.on != on:
            if time.monotonic() > deadline:
                log.warning("%s didn't turn %s", self.talk.entity, "on" if on else "off",
                            extra={"event": "talk_failed", "satellite": None, "reason": "the switch didn't change"})
                raise HomeAssistantError("its switch in Home Assistant didn't change")
            await asyncio.sleep(0.05)

    def keep_talking(self) -> None:
        if self.talk is not None:
            self.talk.keep()

    def converse(self, message: str, prompt: str) -> bool:
        """Have the satellite last spoken to say `message` and listen for the answer, without the wake
        word, once it's finished what it's saying. `prompt` tells the language model what the answer is
        for, if it gets it. Returns False if there's no satellite to do it, so nothing was started."""
        satellite = self.satellites.last()
        if self.home is None or not self.connected or not satellite:
            return False
        self.spawn(self.ask_on(satellite, message, prompt), "conversation")
        return True

    async def ask_on(self, satellite: str, message: str, prompt: str) -> None:
        assert self.home is not None
        await self.satellites.until_quiet()
        try:
            await self.home.call("assist_satellite", "start_conversation", {
                "entity_id": satellite, "start_message": message, "preannounce": False, "extra_system_prompt": prompt})
        except HomeAssistantError as err:
            log.error("couldn't ask on %s: %s", satellite, err,
                      extra={"event": "conversation_failed", "satellite": satellite, "reason": str(err)})
            return
        log.info("asked on %s and listened", satellite, extra={"event": "conversation", "satellite": satellite})

    def confirm(self, question: str, then: Callable[[bool | None], Awaitable[str]]) -> bool:
        """Have the satellite last spoken to ask `question` and listen for yes or no, once it's finished
        what it's saying, then say what `then(answer)` returns there: answer is True for yes, False for
        no, and None for anything else or nothing, or if the question couldn't be asked. The answer is
        heard by Home Assistant and comes back here, so the language model can't give it. Returns False
        if there's no satellite to ask on, and then `then` isn't called."""
        satellite = self.satellites.last()
        if self.home is None or not self.connected or not satellite:
            return False
        self.spawn(self.confirm_on(satellite, question, then), "confirm")
        return True

    async def confirm_on(self, satellite: str, question: str, then: Callable[[bool | None], Awaitable[str]]) -> None:
        assert self.home is not None
        await self.satellites.until_quiet()
        try:
            heard = await self.home.ask(satellite, question, ANSWERS)
        except HomeAssistantError as err:
            log.error("couldn't ask on %s: %s", satellite, err,
                      extra={"event": "confirm_failed", "satellite": satellite, "reason": str(err)})
            await then(None)
            message = UNASKED
        else:
            message = await then({"yes": True, "no": False}.get(heard or ""))
        try:
            await self.home.call("assist_satellite", "announce", {"entity_id": satellite, "message": message,
                                                                  "preannounce": False})
        except HomeAssistantError as err:
            log.error("couldn't say the outcome on %s: %s", satellite, err,
                      extra={"event": "announce_failed", "satellite": satellite, "reason": str(err)})

    async def switched_on(self, entity: str) -> bool:
        """Whether a switch that asks for more care is on. One that doesn't exist is off; one that can't
        be read counts as on, so a fault never means less care."""
        if self.home is None:
            return True
        try:
            state = await self.home.state(entity)
        except HomeAssistantError as err:
            log.warning("couldn't read %s, so it counts as on: %s", entity, err,
                        extra={"event": "switch_unknown", "entity": entity, "reason": str(err)})
            return True
        return state not in (None, "off")

    async def keep_watching(self) -> None:
        """Follow Home Assistant for as long as the service runs. Reconnects after 5 s, backing off to a
        minute while it keeps failing. A problem is logged when it changes, not on every retry."""
        assert self.home is not None
        args = self.args
        watched: frozenset[str] = frozenset([args.override_entity, args.project_entity,
                                             *([self.talk.entity] if self.talk else []),
                                             *([args.local_entity] if args.local_entity else [])])
        delay, last = 5, None
        while True:
            began = time.monotonic()
            reason = "the connection ended"
            try:
                await self.home.watch(self.ready, self.heard, watched, self.changed)
            except HomeAssistantError as err:
                reason = str(err)
            was = self.connected
            self.connected = False
            if time.monotonic() - began > 60:
                delay = 5  # it was up a while, so this is a new problem
            if was or reason != last:
                log.warning("not following Home Assistant: %s; retrying", reason,
                            extra={"event": "ha_lost", "reason": reason})
            last = reason
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)

    async def ready(self) -> None:
        """Home Assistant is connected and has finished starting."""
        if not self.connected:
            log.info("following Home Assistant", extra={"event": "ha_connected"})
        self.connected = True
        await self.selects.fill()
        await self.read_local_only()
        await self.read_talk()

    async def read_talk(self) -> None:
        """Read conversation mode's switch, which may have been left on by the last run."""
        if self.talk is None or self.home is None:
            return
        try:
            state = await self.home.state(self.talk.entity)
        except HomeAssistantError as err:
            log.warning("couldn't read %s: %s", self.talk.entity, err,
                        extra={"event": "talk_failed", "satellite": None, "reason": str(err)})
            return
        await self.talk.sync(state or "unknown")

    async def read_local_only(self) -> None:
        """Read the local only switch, whose changes are followed from then on. Unreadable, it's left as it was."""
        if not self.args.local_entity or self.home is None:
            return
        try:
            state = await self.home.state(self.args.local_entity)
        except HomeAssistantError as err:
            log.warning("couldn't read %s: %s", self.args.local_entity, err,
                        extra={"event": "local_unknown", "reason": str(err)})
            return
        self.set_local_only(state == "on")

    def set_local_only(self, on: bool) -> None:
        if on != self.local_only:
            log.info("local only %s: questions %s", "on" if on else "off",
                     "aren't sent to Claude" if on else "go to Claude again", extra={"event": "local_only", "on": on})
        self.local_only = on

    def heard(self, satellite: str) -> None:
        """A satellite started processing a command, so you're near it."""
        self.satellites.heard(satellite)
        if self.talk:
            self.talk.heard(satellite)

    def changed(self, entity: str, state: str) -> None:
        """A watched entity changed: a satellite, conversation mode's or local only's switch, or one of
        the dropdowns, set by voice or in Home Assistant."""
        if entity.startswith("assist_satellite."):
            self.satellites.changed(entity, state)
            if self.talk:
                self.talk.changed(entity, state)
        elif self.talk and entity == self.talk.entity:
            self.talk.changed(entity, state)
        elif self.args.local_entity and entity == self.args.local_entity:
            self.set_local_only(state == "on")  # unavailable counts as off, so Claude isn't lost with the switch
        elif state not in ("unknown", "unavailable"):
            self.selects.changed(entity, state)