"""Conversation mode: while it's on, the satellite keeps listening after every reply, so you can talk
without the wake word.

A switch in Home Assistant (an input_boolean) turns it on and off, by voice ("let's talk", "that's
all") or by hand. While it's on, each time the satellite you last spoke to goes quiet, the
dispatcher has it listen again with assist_satellite.start_conversation, opened with a near-silent
clip instead of speech. A listen that hears nothing ends quietly if the satellite's "pipeline ended"
sound is silent, and the next one starts straight away. After a few minutes without anything said,
or if listening again fails, it turns the switch off.

Between one listen and the next the microphone is closed for about a second, so words started then
can be lost. The wake word still works in that time.
"""

import asyncio, io, logging, time, wave
from collections.abc import Callable
from typing import Any, Protocol

from dispatcher.homeassistant import HomeAssistantError

log = logging.getLogger("dispatcher.talk")

# How long the satellite has to stay quiet before it's asked to listen again, so a listen Home
# Assistant starts itself (after a reply that asks something) isn't doubled
SETTLE = 0.3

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
                 last_satellite: Callable[[], str | None], satellite_state: Callable[[str], str | None]):
        """`entity` is the input_boolean that turns it on; `clip_url` where satellites fetch the clip.
        `last_satellite()` gives the satellite last spoken to, and `satellite_state(entity)` a
        satellite's latest state."""
        self.home = home
        self.entity = entity
        self.clip_url = clip_url
        self.quiet_seconds = quiet_minutes * 60
        self.last_satellite = last_satellite
        self.satellite_state = satellite_state
        self.on = False
        self.satellite: str | None = None
        self.last_speech = 0.0
        self.pending: asyncio.Task[None] | None = None

    def changed(self, entity: str, state: str) -> None:
        """A watched entity changed: the switch, or a satellite."""
        if entity == self.entity:
            if state == "on" and not self.on:
                self.on = True
                self.satellite = self.last_satellite()
                self.last_speech = time.monotonic()
                log.info("conversation mode on, listening on %s", self.satellite,
                         extra={"event": "talk_on", "satellite": self.satellite})
            elif state == "off" and self.on:
                self.on = False
                self.cancel()
                log.info("conversation mode off", extra={"event": "talk_off"})
            return
        if self.on and entity == self.satellite and state == "idle":
            self.cancel()
            self.pending = asyncio.create_task(self.listen_again(), name="talk")

    def keep(self) -> None:
        """Count as something said, so the quiet starts again: while a plugin waits on something slow."""
        if self.on:
            self.last_speech = time.monotonic()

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

    async def listen_again(self) -> None:
        await asyncio.sleep(SETTLE)
        satellite = self.satellite
        if not self.on or satellite is None or self.satellite_state(satellite) != "idle":
            return
        quiet = time.monotonic() - self.last_speech
        if quiet > self.quiet_seconds:
            log.info("nothing said for %.0f s, so conversation mode is off", quiet,
                     extra={"event": "talk_quiet", "seconds": round(quiet)})
            await self.turn_off()
            return
        try:
            await self.home.call("assist_satellite", "start_conversation", {
                "entity_id": satellite, "start_media_id": self.clip_url, "preannounce": False,
                "extra_system_prompt": ""})
        except HomeAssistantError as err:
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