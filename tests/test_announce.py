"""Choosing where to speak, and how each sink is called. All names are made up."""

# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false, reportAttributeAccessIssue=false

import os
from datetime import time as clock

import pytest
import yaml

from dispatcher.announce.router import Choice, Router
from dispatcher.announce.targets import Quiet, TargetsError, call
from support import TARGETS


def router(tmp_path, targets=TARGETS):
    path = tmp_path / "targets.yaml"
    path.write_text(yaml.safe_dump(targets))
    r = Router(str(path))
    r.load()
    return r


NOON = clock(12, 0)


# Choosing a sink

def test_default_when_nothing_is_known(tmp_path):
    choice = router(tmp_path).resolve(None, None, NOON)
    assert (choice.sink.name, choice.reason) == ("Phone", "default")


def test_the_area_of_the_last_satellite_wins(tmp_path):
    choice = router(tmp_path).resolve("Follow me", "assist_satellite.den", NOON)
    assert (choice.sink.name, choice.reason) == ("Den speaker", "area")


def test_a_satellite_in_an_area_without_a_preferred_sink_speaks_itself(tmp_path):
    choice = router(tmp_path).resolve(None, "assist_satellite.study", NOON)
    assert (choice.sink.name, choice.reason) == ("Study satellite", "satellite")


def test_an_unlisted_satellite_falls_back_to_the_default(tmp_path):
    assert router(tmp_path).resolve(None, "assist_satellite.attic", NOON).reason == "default"


def test_the_override_beats_the_satellite(tmp_path):
    r = router(tmp_path)
    assert r.resolve("Porch speaker", "assist_satellite.den", NOON).sink.name == "Porch speaker"
    assert r.resolve("the-big speaker", None, NOON).sink.name == "Den speaker"  # an alias, loosely spelled
    assert r.resolve("den", None, NOON).sink.name == "Den speaker"  # an area: its preferred sink
    assert r.resolve("study", None, NOON).sink.name == "Study satellite"  # an area without one


def test_an_unknown_override_is_ignored(tmp_path):
    choice = router(tmp_path).resolve("Garage", "assist_satellite.study", NOON)
    assert choice.reason == "satellite"


def test_quiet_hours_send_a_notification_instead(tmp_path):
    r = router(tmp_path, {**TARGETS, "quiet_hours": {"start": "22:00", "end": "07:00", "sink": "Phone notification"}})
    assert r.resolve(None, "assist_satellite.den", clock(23, 30)).reason == "quiet"
    assert r.resolve(None, "assist_satellite.den", clock(6, 59)).sink.name == "Phone notification"
    assert r.resolve(None, "assist_satellite.den", clock(7, 0)).reason == "area"
    # A notification is already quiet, so it's kept, with its reason
    assert r.resolve("Phone notification", None, clock(23, 0)).reason == "override"


def test_a_failed_sink_falls_back_to_the_satellite_then_the_default(tmp_path):
    r = router(tmp_path)
    speaker = Choice(r.targets.sink("Den speaker"), "area")
    satellite = Choice(r.targets.sink("Den satellite"), "satellite")
    phone = Choice(r.targets.sink("Phone"), "default")
    assert r.fallback(speaker, "assist_satellite.den", NOON) == Choice(r.targets.sink("Den satellite"), "fallback")
    assert r.fallback(satellite, "assist_satellite.den", NOON).sink.name == "Phone"
    assert r.fallback(speaker, None, NOON).sink.name == "Phone"
    assert r.fallback(phone, None, NOON) is None


def test_a_fallback_never_breaks_quiet_hours(tmp_path):
    r = router(tmp_path, {**TARGETS, "quiet_hours": {"start": "22:00", "end": "07:00", "sink": "Phone notification"},
                          "default": "Phone notification"})
    quiet = Choice(r.targets.sink("Phone notification"), "quiet")
    speaker = Choice(r.targets.sink("Den speaker"), "override")
    assert r.fallback(quiet, "assist_satellite.den", clock(23, 0)) is None
    assert r.fallback(speaker, "assist_satellite.den", clock(23, 0)).sink.name == "Phone notification"
    assert r.fallback(speaker, "assist_satellite.den", NOON).sink.name == "Den satellite"


def test_quiet_hours_within_one_day(tmp_path):
    quiet = Quiet(clock(13, 0), clock(15, 0), "x")
    assert quiet.active(clock(14, 0)) and not quiet.active(clock(15, 0)) and not quiet.active(clock(12, 0))


def test_unquoted_times_in_yaml(tmp_path):
    path = tmp_path / "targets.yaml"
    path.write_text(yaml.safe_dump(TARGETS) + "quiet_hours: {start: 22:00, end: 7:30, sink: Phone}\n")
    r = Router(str(path))
    r.load()
    assert (r.targets.quiet.start, r.targets.quiet.end) == (clock(22, 0), clock(7, 30))


def test_spoken_targets_become_options(tmp_path):
    r = router(tmp_path)
    assert r.option("the big speaker") == "Den speaker"  # an alias: its sink's name
    assert r.option("porch-speaker") == "Porch speaker"
    assert r.option("den") == "Den"  # an area, spelled as the options spell it
    assert r.option("STUDY") == "Study"
    assert r.option("follow me") == "Follow me"
    assert r.option("Garage") is None


def test_options_list_every_sink_and_area_once(tmp_path):
    assert router(tmp_path).options() == ["Follow me", "Study satellite", "Den satellite", "Den speaker",
                                          "Porch speaker", "Phone", "Phone notification", "Den", "Study"]


# Checking targets.yaml

@pytest.mark.parametrize("change, message", [
    ({"default": "Nowhere"}, "default names 'Nowhere'"),
    ({"areas": {"Den": "Nowhere"}}, "isn't a sink"),
    ({"areas": {"Phone": "Den speaker"}}, "also the name of sink"),
    ({"sinks": []}, "at least one sink"),
    ({"sinks": [{"name": "A", "kind": "radio", "entity": "media_player.a"}]}, "kind must be one of"),
    ({"sinks": [{"name": "A", "kind": "satellite", "entity": "media_player.a"}]}, "must be assist_satellite"),
    ({"sinks": [{"name": "A", "kind": "phone", "entity": "notify.a", "announce": True}]}, "only applies to media_player"),
    ({"sinks": [{"name": "A", "kind": "phone", "entity": "notify.a", "colour": "red"}]}, "unknown keys: colour"),
    ({"sinks": [{"name": "A", "kind": "phone", "entity": "notify.a"},
                {"name": "B", "kind": "phone", "entity": "notify.b", "aliases": ["a"]}], "default": "A"},
     "already used by sink 'A'"),
    ({"quiet_hours": {"start": "late", "end": "07:00", "sink": "Phone"}}, "must be a time"),
    ({"volume": 5}, "unknown sections: volume")
])
def test_mistakes_are_refused(tmp_path, change, message):
    path = tmp_path / "targets.yaml"
    path.write_text(yaml.safe_dump({**TARGETS, **change}))
    with pytest.raises(TargetsError, match=message):
        Router(str(path)).load()


def test_a_missing_file_is_refused(tmp_path):
    with pytest.raises(TargetsError, match="copy config/targets.example.yaml"):
        Router(str(tmp_path / "targets.yaml")).load()


def test_changes_are_picked_up(tmp_path):
    r = router(tmp_path)
    assert not r.load()
    (tmp_path / "targets.yaml").write_text(yaml.safe_dump({**TARGETS, "default": "Porch speaker"}))
    os.utime(tmp_path / "targets.yaml", (1, 1))
    assert r.load() and r.resolve(None, None, NOON).sink.name == "Porch speaker"


def test_the_example_is_valid():
    path = os.path.join(os.path.dirname(__file__), "..", "config", "targets.example.yaml")
    Router(path).load()


# How each kind is called

def test_calls(tmp_path):
    t = router(tmp_path).targets
    assert call(t.sink("Study satellite"), "hi", t.tts) == (
        "assist_satellite", "announce", {"entity_id": "assist_satellite.study", "message": "hi"})
    assert call(t.sink("Study satellite"), "hi", t.tts, chime=False) == (
        "assist_satellite", "announce", {"entity_id": "assist_satellite.study", "message": "hi", "preannounce": False})
    assert call(t.sink("Den speaker"), "a b&c", t.tts) == ("media_player", "play_media", {
        "entity_id": "media_player.den", "announce": True, "media_content_type": "music",
        "media_content_id": "media-source://tts/tts.chatterbox?message=a%20b%26c"})
    assert call(t.sink("Porch speaker"), "hi", t.tts) == (
        "tts", "speak", {"entity_id": "tts.other", "media_player_entity_id": "media_player.porch", "message": "hi"})
    assert call(t.sink("Phone"), "hi", t.tts) == (
        "notify", "mobile_app_phone", {"message": "TTS", "data": {"tts_text": "hi"}})
    assert call(t.sink("Phone notification"), "hi", t.tts, "Doorbell") == (
        "notify", "mobile_app_phone", {"title": "Doorbell", "message": "hi"})