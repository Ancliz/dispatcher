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

def test_the_idle_between_the_clip_and_the_listen_doesn_t_ask_again(monkeypatch):
    monkeypatch.setattr(talk, "GRACE", 0.3)
    monkeypatch.setattr(talk, "STALE", 0.05)

    async def main():
        t, home, states = made()
        t.changed(SWITCH, "on")
        t.changed("assist_satellite.study", "idle")
        await settle(t)
        t.changed("assist_satellite.study", "responding")  # the clip playing
        t.changed("assist_satellite.study", "idle")  # the clip has played; the listen hasn't opened yet
        await asyncio.sleep(0.05)
        states["assist_satellite.study"] = "listening"
        t.changed("assist_satellite.study", "listening")
        await settle(t)
        await asyncio.sleep(0.1)  # the listen stays open a while
        states["assist_satellite.study"] = "idle"
        t.changed("assist_satellite.study", "idle")  # that listen ended: ask for the next
        await settle(t)
        return [c[1] for c in home.calls]
    assert asyncio.run(main()) == ["start_conversation", "start_conversation"]


def test_a_listen_that_never_starts_is_asked_for_again_after_the_grace(monkeypatch):
    monkeypatch.setattr(talk, "GRACE", 0.05)

    async def main():
        t, home, states = made()
        t.changed(SWITCH, "on")
        t.changed("assist_satellite.study", "idle")
        await settle(t)
        t.changed("assist_satellite.study", "idle")
        await settle(t)
        return [c[1] for c in home.calls]
    assert asyncio.run(main()) == ["start_conversation", "start_conversation"]


def test_listens_that_end_at_once_turn_it_off(monkeypatch):
    monkeypatch.setattr(talk, "GRACE", 0)
    monkeypatch.setattr(talk, "STALE", 0)

    async def main():
        t, home, states = made()
        t.changed(SWITCH, "on")
        for _ in range(talk.RAPID_LISTENS + 1):
            t.changed("assist_satellite.study", "listening")
            t.changed("assist_satellite.study", "idle")
            await settle(t)
        return [c[1] for c in home.calls], t.on
    calls, on = asyncio.run(main())
    assert calls == ["start_conversation"] * talk.RAPID_LISTENS + ["turn_off"] and not on

def test_a_switch_left_on_by_the_last_run_is_turned_off_and_one_turned_off_unseen_stops_it():
    async def main():
        t, home, states = made()
        await t.sync("on")  # left on: the next "let's talk" would change nothing
        left = list(home.calls)
        home.calls.clear()
        t.changed(SWITCH, "on")
        await t.sync("on")  # on and talking: kept
        kept = t.on
        await t.sync("off")  # turned off while disconnected
        return left, kept, t.on, home.calls
    assert asyncio.run(main()) == ([("input_boolean", "turn_off", {"entity_id": SWITCH})], True, False, [])


def test_an_idle_just_after_the_listen_opened_leaves_it_alone():
    async def main():
        t, home, states = made()
        t.listen_seconds = 0.2
        t.changed(SWITCH, "on")
        t.changed("assist_satellite.study", "listening")
        t.changed("assist_satellite.study", "idle")  # Home Assistant finishing the clip, not the listen ending
        await asyncio.sleep(0.1)
        early = list(home.calls)
        await settle(t)  # it never reported the listen ending: asked again once a listen can't still be open
        return early, [c[1] for c in home.calls]
    assert asyncio.run(main()) == ([], ["start_conversation"])

def stopped(t, states, then=("idle", "responding")):
    """A reply stopped while it was still being written: Home Assistant goes idle when the satellite says
    it's finished, then to responding once the reply is written, and never back."""
    for state in ("processing", *then):
        states["assist_satellite.study"] = state
        t.changed("assist_satellite.study", state)


def test_a_reply_stopped_while_it_s_still_being_written_is_listened_after():
    async def main():
        t, home, states = made()
        t.changed(SWITCH, "on")
        stopped(t, states)
        await settle(t)
        early = [c[1] for c in home.calls]
        # An ordinary reply that's still being spoken isn't cut off
        t.asked = None
        stopped(t, states, ("responding",))
        await settle(t)
        return early, [c[1] for c in home.calls]
    assert asyncio.run(main()) == (["start_conversation"], ["start_conversation"])


def test_an_announcement_just_after_a_stopped_reply_doesn_t_end_the_conversation():
    async def main():
        t, home, states = made()
        t.changed(SWITCH, "on")
        home.fail = True  # Home Assistant refuses while it's announcing
        stopped(t, states)
        await settle(t)
        refused = t.on
        home.fail = False
        states["assist_satellite.study"] = "idle"
        t.changed("assist_satellite.study", "idle")  # the announcement has finished
        await settle(t)
        return refused, t.on, [c[1] for c in home.calls]
    assert asyncio.run(main()) == (True, True, ["start_conversation", "start_conversation"])


def test_after_an_interruption_it_listens_without_the_usual_wait(monkeypatch):
    monkeypatch.setattr(talk, "SETTLE", 5)
    monkeypatch.setattr(talk, "PROMPT", 0.01)

    async def main():
        t, home, states = made()
        off = t.interrupt()
        t.changed(SWITCH, "on")
        stopped(t, states, ("responding",))
        said = t.interrupt()  # heard of before Home Assistant says it's idle
        early = list(home.calls)
        stopped(t, states, ("responding", "idle"))
        await asyncio.wait_for(settle(t), 1)
        first = len(home.calls)
        t.changed("assist_satellite.study", "listening")
        stopped(t, states, ("idle",))  # or after it, with the usual wait already begun
        t.interrupt()
        await asyncio.wait_for(settle(t), 1)
        return off, said, early, first, [c[1] for c in home.calls]
    assert asyncio.run(main()) == (False, True, [], 1, ["start_conversation"] * 2)


def test_an_interruption_doesn_t_ask_twice(monkeypatch):
    monkeypatch.setattr(talk, "PROMPT", 0.01)

    async def main():
        t, home, states = made()
        t.changed(SWITCH, "on")
        stopped(t, states, ("idle",))
        await settle(t)  # asked to listen; it hasn't started yet
        t.interrupt()
        await asyncio.sleep(0.05)
        return [c[1] for c in home.calls]
    assert asyncio.run(main()) == ["start_conversation"]