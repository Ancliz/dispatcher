"""Conversation mode: while it's on, the satellite keeps listening after every reply, so you can talk
without the wake word.

A switch in Home Assistant (an input_boolean) turns it on and off, by voice ("let's talk", "that's
all") or by hand. While it's on, each time the satellite you last spoke to goes quiet, the
dispatcher has it listen again with assist_satellite.start_conversation, opened with a near-silent
clip instead of speech. A listen that hears nothing ends quietly if the satellite's "pipeline ended"
sound is silent, and the next one starts straight away. After a few minutes without anything said,
or if listening again fails, it turns the switch off.

A reply can be stopped while it's spoken (linux-voice-assistant listens for "stop" then), and the satellite
goes quiet and is asked to listen like after any other. The interrupter (../interrupter) stops it when you
talk over it, and then has it asked at once.

Between one listen and the next the microphone is closed for about a second, so words started then
can be lost. The wake word still works in that time.
"""

import asyncio, io, logging, time, wave
from collections.abc import Callable
from typing import Any, Protocol

from dispatcher.homeassistant import HomeAssistantError

log = logging.getLogger("dispatcher.talk")

# How long the satellite has to stay quiet before it's asked to listen again, so a listen it starts
# itself (after a reply that asks something) isn't doubled: linux-voice-assistant waits half a second
# after a reply before it opens the microphone. Two listens at once can leave it stuck, listening
# without sending audio, until it restarts.
SETTLE = 1.0

# An idle sooner than this after a listen opened isn't the listen ending: Home Assistant reports the
# clip's request finished just after the listen it led to has started. The listen is left alone then,
# for as long as a listen can last (`listen_seconds`), as Home Assistant may not report it ending.
STALE = 1.0

# After you interrupt a reply, the satellite is known not to be about to listen by itself, so it's asked to
# as soon as it's quiet, not after SETTLE. The pause lets Home Assistant finish ending an announcement. That
# holds for an idle up to INTERRUPTED seconds after the interruption, which can be heard of first
PROMPT = 0.1
INTERRUPTED = 2.0

# How long a satellite has to start a listen it was asked for. Home Assistant shows it idle between
# the clip and the listen (linux-voice-assistant waits half a second before it opens the microphone),
# and asking again in that gap cancels the listen, so the idle is ignored until this has passed
GRACE = 3.0

# More listens than this within RAPID_SECONDS means they're ending at once, not being listened to,
# so conversation mode turns itself off instead of asking again and again
RAPID_LISTENS = 6
RAPID_SECONDS = 10.0

# The clip each listen opens with: a tenth of a second of silence
CLIP_PATH = "/sounds/listening.wav"


class Caller(Protocol):
    """What it needs of homeassistant.Client: calling an action."""
    async def call(self, domain: str, service: str, data: dict[str, Any]) -> Any: ...


def clip() -> bytes:
    """A short silent WAV, for the satellite to play before it listens."""
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\0\0" * 1600)
    return out.getvalue()


class Talk:
    def __init__(self, home: Caller, entity: str, clip_url: str, quiet_minutes: float,
                 last_satellite: Callable[[], str | None], satellite_state: Callable[[str], str | None],
                 listen_seconds: float = 15):
        """`entity` is the input_boolean that turns it on; `clip_url` where satellites fetch the clip.
        `last_satellite()` gives the satellite last spoken to, and `satellite_state(entity)` a
        satellite's latest state. `listen_seconds` is the longest Home Assistant listens for."""
        self.home = home
        self.entity = entity
        self.clip_url = clip_url
        self.quiet_seconds = quiet_minutes * 60
        self.last_satellite = last_satellite
        self.satellite_state = satellite_state
        self.listen_seconds = listen_seconds
        self.on = False
        self.satellite: str | None = None
        self.last_speech = 0.0
        self.pending: asyncio.Task[None] | None = None
        # The satellite last asked to listen and when; cleared when it starts
        self.asked: tuple[str, float] | None = None
        self.asks: list[float] = []
        # When the satellite last started listening
        self.opened = 0.0
        self.states: dict[str, str] = {}  # satellite -> its latest state
        # Whether the satellite went quiet before its reply was all written, so the reply was stopped.
        # Home Assistant says responding once it's written, with nothing playing, and never idle again
        self.stopped = False
        self.interrupted = float("-inf")  # when a reply was last interrupted, until it's been asked to listen

    def changed(self, entity: str, state: str) -> None:
        """A watched entity changed: the switch, or a satellite."""
        if entity == self.entity:
            if state == "on" and not self.on:
                self.on = True
                self.satellite = self.last_satellite()
                self.last_speech = time.monotonic()
                self.asked = None
                self.asks = []
                log.info("conversation mode on, listening on %s", self.satellite,
                         extra={"event": "talk_on", "satellite": self.satellite})
            elif state == "off" and self.on:
                self.on = False
                self.cancel()
                log.info("conversation mode off", extra={"event": "talk_off"})
            return
        before, self.states[entity] = self.states.get(entity), state
        if self.on and entity == self.satellite:
            if state == "idle":
                self.cancel()
                self.stopped = before == "processing"
                stale = time.monotonic() - self.opened < STALE
                prompt = time.monotonic() - self.interrupted < INTERRUPTED
                wait = PROMPT if prompt else self.listen_seconds if stale else SETTLE
                self.pending = asyncio.create_task(self.listen_again(wait), name="talk")
            elif state in ("listening", "processing"):
                # The listen asked for has started. Not "responding": that's the clip playing before it
                self.asked = None
                self.stopped = False
                if state == "listening":
                    self.opened = time.monotonic()

    async def sync(self, state: str) -> None:
        """Home Assistant (re)connected and the switch reads `state`. On while this isn't talking, it was
        left on by a dispatcher that stopped mid-conversation: turned off, so the next "let's talk" turns
        it on again (it's an input_boolean, so turning on one already on changes nothing)."""
        if state == "on" and not self.on:
            log.info("conversation mode was left on, so it's off until it's turned on again",
                     extra={"event": "talk_reset"})
            await self.turn_off()
        elif state != "on" and self.on:
            self.changed(self.entity, "off")

    def keep(self) -> None:
        """Count as something said, so the quiet starts again: while a plugin waits on something slow."""
        if self.on:
            self.last_speech = time.monotonic()

    def interrupt(self) -> bool:
        """You spoke over a reply and the satellite has stopped it: have it listen as soon as it's quiet.
        Only for a satellite that isn't about to listen by itself, as two listens at once can leave it
        stuck. Returns whether conversation mode is on, so it will."""
        if not self.on or self.satellite is None:
            return False
        log.info("interrupted on %s", self.satellite, extra={"event": "talk_interrupted", "satellite": self.satellite})
        self.last_speech = self.interrupted = time.monotonic()
        if self.asked is None and self.quiet(self.satellite):
            self.cancel()
            self.pending = asyncio.create_task(self.listen_again(PROMPT), name="talk")
        return True

    def heard(self, satellite: str) -> None:
        """A satellite started processing a command: something was said, so the quiet starts again,
        and listening follows you to that satellite."""
        if self.on:
            self.last_speech = time.monotonic()
            self.satellite = satellite

    def cancel(self) -> None:
        if self.pending is not None and not self.pending.done():
            self.pending.cancel()
        self.pending = None

    def quiet(self, satellite: str) -> bool:
        """Whether the satellite is doing nothing: idle, or only said to be responding (see `stopped`)."""
        state = self.satellite_state(satellite)
        return state == "idle" or (self.stopped and state == "responding")

    async def listen_again(self, wait: float) -> None:
        await asyncio.sleep(wait)
        satellite = self.satellite
        if not self.on or satellite is None or not self.quiet(satellite):
            return
        if self.asked is not None and self.asked[0] == satellite:
            wait = GRACE - (time.monotonic() - self.asked[1])
            if wait > 0:
                # Still starting the listen asked for: if it never does, ask again after the grace
                await asyncio.sleep(wait)
                if not self.on or self.satellite != satellite or not self.quiet(satellite):
                    return
                log.debug("%s didn't start listening, so asking again", satellite)
        now = time.monotonic()
        self.asks = [a for a in self.asks if now - a < RAPID_SECONDS] + [now]
        if len(self.asks) > RAPID_LISTENS:
            log.error("%s keeps ending its listens at once, so conversation mode is off", satellite,
                      extra={"event": "talk_failed", "satellite": satellite, "reason": "listens ending at once"})
            await self.turn_off()
            return
        quiet = time.monotonic() - self.last_speech
        if quiet > self.quiet_seconds:
            log.info("nothing said for %.0f s, so conversation mode is off", quiet,
                     extra={"event": "talk_quiet", "seconds": round(quiet)})
            await self.turn_off()
            return
        # Set before the call, which can last until the clip has played
        self.asked = (satellite, now)
        stopped, self.stopped = self.stopped, False
        self.interrupted = float("-inf")
        try:
            await self.home.call("assist_satellite", "start_conversation", {
                "entity_id": satellite, "start_media_id": self.clip_url, "preannounce": False,
                "extra_system_prompt": ""})
        except HomeAssistantError as err:
            self.asked = None
            if stopped and self.satellite_state(satellite) == "responding":
                # It was really responding: an announcement came just after the reply. It ends in an idle
                log.info("%s is speaking again, so it listens after that", satellite,
                         extra={"event": "talk_waiting", "satellite": satellite})
                return
            log.error("couldn't listen again on %s, so conversation mode is off: %s", satellite, err,
                      extra={"event": "talk_failed", "satellite": satellite, "reason": str(err)})
            await self.turn_off()
            return
        log.debug("listening again on %s", satellite)

    async def turn_off(self) -> None:
        self.on = False
        try:
            await self.home.call("input_boolean", "turn_off", {"entity_id": self.entity})
        except HomeAssistantError as err:
            log.warning("couldn't turn %s off: %s", self.entity, err,
                        extra={"event": "talk_failed", "reason": str(err)})