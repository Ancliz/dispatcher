"""Conversation mode tests."""

import asyncio, io, time, wave

import pytest

from dispatcher.homeassistant import HomeAssistantError
from dispatcher.house import talk

SWITCH = "input_boolean.claude_conversation"
CLIP = "http://dispatcher:11437/sounds/listening.wav"


class Home:
    """Records the actions called, and fails them if `fail` is set."""
    def __init__(self):
        self.calls = []
        self.fail = False

    async def call(self, domain, service, data):
        self.calls.append((domain, service, data))
        if self.fail:
            raise HomeAssistantError("no such satellite")


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(talk, "SETTLE", 0.01)


def made(minutes: float = 3):
    states = {"assist_satellite.study": "idle", "assist_satellite.den": "idle"}
    home = Home()
    t = talk.Talk(home, SWITCH, CLIP, minutes, lambda: "assist_satellite.study", states.get)
    return t, home, states


async def settle(t):
    if t.pending:
        await t.pending


def test_while_it_s_on_the_satellite_listens_again_each_time_it_goes_quiet():
    async def main():
        t, home, states = made()
        t.changed("assist_satellite.study", "idle")  # off: nothing
        await settle(t)
        t.changed(SWITCH, "on")
        t.changed("assist_satellite.den", "idle")  # not the satellite it's listening on
        await settle(t)
        t.changed("assist_satellite.study", "idle")
        await settle(t)
        t.heard("assist_satellite.den")  # you moved
        t.changed("assist_satellite.den", "idle")
        await settle(t)
        return home.calls
    assert asyncio.run(main()) == [
        ("assist_satellite", "start_conversation", {"entity_id": "assist_satellite.study", "start_media_id": CLIP,
                                                    "preannounce": False, "extra_system_prompt": ""}),
        ("assist_satellite", "start_conversation", {"entity_id": "assist_satellite.den", "start_media_id": CLIP,
                                                    "preannounce": False, "extra_system_prompt": ""})
    ]


def test_it_leaves_a_satellite_that_s_busy_again_and_stops_when_turned_off():
    async def main():
        t, home, states = made()
        t.changed(SWITCH, "on")
        t.changed("assist_satellite.study", "idle")
        states["assist_satellite.study"] = "listening"  # Home Assistant started a listen itself
        await settle(t)
        states["assist_satellite.study"] = "idle"
        t.changed("assist_satellite.study", "idle")
        t.changed(SWITCH, "off")
        await asyncio.sleep(0.05)
        return home.calls, t.pending
    assert asyncio.run(main()) == ([], None)


def test_after_minutes_without_speech_it_turns_itself_off():
    async def main():
        t, home, states = made(minutes=0.5)
        t.changed(SWITCH, "on")
        t.last_speech = time.monotonic() - 31
        t.changed("assist_satellite.study", "idle")
        await settle(t)
        return home.calls, t.on
    assert asyncio.run(main()) == ([("input_boolean", "turn_off", {"entity_id": SWITCH})], False)


def test_speech_keeps_it_on():
    async def main():
        t, home, states = made(minutes=0.5)
        t.changed(SWITCH, "on")
        t.last_speech = time.monotonic() - 31
        t.heard("assist_satellite.study")
        t.changed("assist_satellite.study", "idle")
        await settle(t)
        return [c[1] for c in home.calls], t.on
    assert asyncio.run(main()) == (["start_conversation"], True)


def test_keep_counts_as_speech_without_moving_the_satellite():
    async def main():
        t, home, states = made(minutes=0.5)
        t.changed(SWITCH, "on")
        t.last_speech = time.monotonic() - 31
        t.keep()
        t.changed("assist_satellite.study", "idle")
        await settle(t)
        return [c[1] for c in home.calls], t.on, t.satellite
    assert asyncio.run(main()) == (["start_conversation"], True, "assist_satellite.study")


def test_if_it_can_t_listen_again_it_turns_itself_off():
    async def main():
        t, home, states = made()
        home.fail = True
        t.changed(SWITCH, "on")
        t.changed("assist_satellite.study", "idle")
        await settle(t)
        return [c[1] for c in home.calls], t.on
    assert asyncio.run(main()) == (["start_conversation", "turn_off"], False)


def test_the_clip_is_a_short_silent_wav():
    with wave.open(io.BytesIO(talk.clip())) as w:
        frames = w.readframes(w.getnframes())
        assert w.getnframes() / w.getframerate() == 0.1 and set(frames) == {0}