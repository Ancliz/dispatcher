"""The redaction gateway, and the private files it works from. Every name, address and number here is made
up."""

# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false, reportAttributeAccessIssue=false

import json, os

import pytest

from dispatcher.privacy import PrivacyGatewayError
from dispatcher.privacy.files import read_learned, save_learned
from dispatcher.privacy.gateway import PrivacyGateway
from dispatcher.privacy.patterns import looks_random

TERMS = """
identifiers:
  host: [fileserver, render-box]
  person: [Robin Example, Robin]
  room: [Sunroom]
  device: [Sunroom Speaker]
  network: [ExampleNet-5G]
architecture:
  - Home Assistant
  - Zigbee2MQTT
ignore:
  - Light
"""


@pytest.fixture
def gw(tmp_path):
    (tmp_path / "terms.yaml").write_text(TERMS)
    return PrivacyGateway(str(tmp_path))


def redact(gw, text):
    return gw.redact(text).text


# Identifiers from the term list

def test_terms_are_replaced_with_typed_placeholders(gw):
    assert redact(gw, "Robin wants fileserver backed up") == "<PERSON-1> wants <HOST-1> backed up"


def test_matching_ignores_case(gw):
    assert redact(gw, "FILESERVER and Fileserver") == "<HOST-1> and <HOST-1>"


def test_separators_match_each_other(gw):
    out = gw.redact("render box, render-box, render_box and renderbox")
    assert out.text == "<HOST-1>, <HOST-1>, <HOST-1> and <HOST-1>"


def test_whole_words_only(gw):
    assert redact(gw, "robinson and fileservers are fine") == "robinson and fileservers are fine"


def test_longest_term_wins(gw):
    out = gw.redact("ask Robin Example about the Sunroom Speaker")
    assert out.text == "ask <PERSON-1> about the <DEVICE-1>"
    assert out.replaced == {"<PERSON-1>": "Robin Example", "<DEVICE-1>": "Sunroom Speaker"}


def test_placeholders_are_stable_across_calls_and_restarts(gw, tmp_path):
    first = gw.redact("fileserver then render-box")
    again = PrivacyGateway(str(tmp_path)).redact("render-box then fileserver")
    assert first.text == "<HOST-1> then <HOST-2>"
    assert again.text == "<HOST-2> then <HOST-1>"


def test_ignored_words_are_kept(tmp_path):
    (tmp_path / "terms.yaml").write_text("identifiers:\n  device: [Light, Sunroom Light]\nignore: [light]")
    gw = PrivacyGateway(str(tmp_path))
    assert redact(gw, "turn on the Light in the Sunroom Light") == "turn on the Light in the <DEVICE-1>"


def test_numbers_continue_per_type(gw):
    gw.redact("Robin")
    assert redact(gw, "Robin Example and Robin") == "<PERSON-2> and <PERSON-1>"


# Patterns

@pytest.mark.parametrize("text, expected", [
    ("ping 192.168.1.20 now", "ping <IP-1> now"),
    ("10.0.0.5/24 and 172.20.3.4", "<IP-1> and <IP-2>"),
    ("open 192.168.1.20:8123 please", "open <IP-1> please"),
    ("tailscale 100.101.102.103", "tailscale <IP-1>"),
    ("loopback 127.0.0.1.", "loopback <IP-1>."),
    ("v6 fd12:3456:789a::1 and fe80::1ff:fe23:4567:890a", "v6 <IP-1> and <IP-2>"),
    ("global 2001:db8:85a3:0:0:8a2e:370:7334", "global <IP-1>"),
    ("mac aa:bb:cc:dd:ee:0f or AA-BB-CC-DD-EE-0F", "mac <MAC-1> or <MAC-2>"),
    ("zigbee 00:12:4b:00:1c:aa:bb:cc", "zigbee <MAC-1>"),
    ("mail robin@example.com", "mail <EMAIL-1>"),
    ("call 0412 345 678 or +61 2 9876 5432 or (02) 9876 5432", "call <PHONE-1> or <PHONE-2> or <PHONE-3>"),
    ("at -33.8688, 151.2093 today", "at <COORDINATES-1> today"),
    ("latitude: -33.8688\nlongitude: 151.2093", "latitude: <COORDINATES-1>\nlongitude: <COORDINATES-2>"),
    ("see http://nas.lan:5000/photos", "see <HOST-1>/photos"),
    ("ssh admin:pw@media.local", "ssh <HOST-1>"),
    ("printer.home.arpa and box.tail1234.ts.net", "<HOST-1> and <HOST-2>"),
    ("password: hunter22 and api_key=abcd", "password: <SECRET-1> and api_key=<SECRET-2>"),
    ("key sk-ant-api03-Zx9Qm2Lp7Rt4Vw8Yb1Nc6Hd3", "key <SECRET-1>"),
    ("id 3f2a9c1e-7b4d-4e8a-9f6c-2d1b0a9e8c7f", "id <SECRET-1>")
])
def test_patterns(gw, text, expected):
    assert redact(gw, text) == expected


def test_jwt(gw):
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
    assert redact(gw, f"token {jwt} end") == "token <TOKEN-1> end"


@pytest.mark.parametrize("text", [
    "public 8.8.8.8 and 1.1.1.1 are fine",
    "version 1.2.3 and 10.4 are fine",
    "meet at 12:30:45",
    "std::vector and self::method",
    "test_interrupted_jobs_run_again_on_start",
    "internationalization_and_localization",
    "the token count was 12",
    "pi is 3.14159",
    "files in /home/user/repos/project/src",
    "call 1300 123 456"
])
def test_leaves_ordinary_text_alone(gw, text):
    assert redact(gw, text) == text


def test_looks_random():
    assert looks_random("Zx9Qm2Lp7Rt4Vw8Yb1Nc6Hd3")
    assert not looks_random("aaaaaaaaaaaa1111111111111")
    assert not looks_random("NoDigitsInThisLongCamelCaseName")
    # A note's file name or link is words, not a key; a UUID's parts mix letters and digits
    assert not looks_random("0001-separate-iot-network")
    assert not looks_random("decisions/0001-water-early-morning")
    assert looks_random("f47ac10b-58cc-4372-a567-0e02b2c3d479")
    assert looks_random("Zx9Qm2Lp/7Rt4Vw8Y/b1Nc6Hd3")


def test_a_name_inside_a_slug_is_still_found(gw):
    assert redact(gw, "see decisions/0003-fix-fileserver-fans.md") == "see decisions/0003-fix-<HOST-1>-fans.md"


# Architecture terms

def test_architecture_terms_are_reported_not_replaced(gw):
    out = gw.redact("my home assistant talks to zigbee2mqtt")
    assert out.text == "my home assistant talks to zigbee2mqtt"
    assert out.architecture == ["Home Assistant", "Zigbee2MQTT"]


def test_architecture_inside_an_identifier_is_not_reported(tmp_path):
    (tmp_path / "terms.yaml").write_text("identifiers:\n  host: [Home Assistant Box]\narchitecture: [Home Assistant]")
    out = PrivacyGateway(str(tmp_path)).redact("restart Home Assistant Box")
    assert out.text == "restart <HOST-1>"
    assert out.architecture == []


# Restoring

def test_restore(gw):
    out = gw.redact("Robin asked about fileserver at 192.168.1.20")
    assert gw.restore(out.text) == "Robin asked about fileserver at 192.168.1.20"


def test_restore_without_brackets_and_unknown_placeholders(gw):
    gw.redact("fileserver")
    assert gw.restore("HOST-1 is fine, <HOST-9> and COVID-19 are left") == "fileserver is fine, <HOST-9> and COVID-19 are left"


def test_placeholders_in_input_are_left_alone(gw):
    gw.redact("fileserver")
    assert redact(gw, "follow up on <HOST-1> and fileserver") == "follow up on <HOST-1> and <HOST-1>"


def test_restore_keeps_the_first_spelling(gw):
    gw.redact("FileServer")
    assert gw.restore(redact(gw, "fileserver")) == "FileServer"


# Dry runs and saving

def test_dry_run_saves_nothing(gw, tmp_path):
    assert gw.redact("fileserver", save=False).text == "<HOST-1>"
    assert not (tmp_path / "placeholders.json").exists()
    assert redact(gw, "render-box") == "<HOST-1>"


def test_map_file(gw, tmp_path):
    gw.redact("Robin at 10.0.0.5")
    assert json.loads((tmp_path / "placeholders.json").read_text()) == {"PERSON-1": "Robin", "IP-1": "10.0.0.5"}


def test_counts(gw):
    assert gw.redact("Robin, fileserver, render-box").counts() == {"person": 1, "host": 2}


def test_terms_are_reread_when_they_change(gw, tmp_path):
    assert redact(gw, "Moss") == "Moss"
    path = tmp_path / "terms.yaml"
    path.write_text(TERMS.replace("[Sunroom]", "[Sunroom, Moss]"))
    os.utime(path, (1, 1))
    assert redact(gw, "Moss") == "<ROOM-1>"


# Failing closed

def test_missing_terms_file_fails(tmp_path):
    with pytest.raises(PrivacyGatewayError, match="doesn't exist"):
        PrivacyGateway(str(tmp_path)).redact("hello")


@pytest.mark.parametrize("content, message", [
    ("- just a list", "must be a mapping"),
    ("identifiers: [a, b]", "must map each type"),
    ("identifiers:\n  Host: [a]", "lowercase"),
    ("identifiers:\n  host: a", "list of strings"),
    ("architecture: [1, 2]", "list of strings"),
    ("extra: [a]", "unknown sections"),
    ("identifiers: [unclosed", "cannot read")
])
def test_bad_terms_fail(tmp_path, content, message):
    (tmp_path / "terms.yaml").write_text(content)
    with pytest.raises(PrivacyGatewayError, match=message):
        PrivacyGateway(str(tmp_path)).redact("hello")


def test_terms_deleted_after_loading_fails(gw, tmp_path):
    gw.redact("hello")
    (tmp_path / "terms.yaml").unlink()
    with pytest.raises(PrivacyGatewayError):
        gw.redact("hello")


def test_bad_map_file_fails(tmp_path):
    (tmp_path / "terms.yaml").write_text(TERMS)
    (tmp_path / "placeholders.json").write_text('{"not a placeholder": "x"}')
    with pytest.raises(PrivacyGatewayError, match="must map placeholders"):
        PrivacyGateway(str(tmp_path))


def test_unsaveable_map_fails_and_forgets(gw, tmp_path, monkeypatch):
    def broken(*args):
        raise OSError("disk full")
    monkeypatch.setattr(os, "replace", broken)
    with pytest.raises(PrivacyGatewayError, match="cannot save"):
        gw.redact("fileserver")
    assert gw.placeholders == {}


def test_unexpected_errors_become_gateway_errors(gw, monkeypatch):
    def broken(text):
        raise KeyError("bug")
    monkeypatch.setattr(gw, "choose", broken)
    with pytest.raises(PrivacyGatewayError, match="redaction failed: KeyError"):
        gw.redact("fileserver")

def test_punctuation_next_to_names(gw):
    assert redact(gw, "(fileserver), fileserver's disk, \"Robin\".") == "(<HOST-1>), <HOST-1>'s disk, \"<PERSON-1>\"."


def test_multiline_and_unicode(gw):
    assert redact(gw, "Grüße an Robin\n— Sunroom ✓") == "Grüße an <PERSON-1>\n— <ROOM-1> ✓"


def test_several_texts_are_redacted_in_one_pass(gw):
    (question, answer), out = gw.redact_parts("is fileserver up", "Robin says\x00 yes")
    assert (question, answer) == ("is <HOST-1> up", "<PERSON-1> says yes")
    assert out.replaced == {"<HOST-1>": "fileserver", "<PERSON-1>": "Robin"}


# Names learned from Home Assistant

def test_learned_names_are_saved_with_when(tmp_path):
    path = str(tmp_path / "learned.json")
    save_learned(path, {"room": ["Sunroom"]})
    assert read_learned(path) == {"room": ["Sunroom"]}
    assert json.loads(open(path).read())["learned"]
    assert not (tmp_path / "learned.json.tmp").exists()


def learning(tmp_path, learned, terms="identifiers:\n  person: [Robin]\nignore: [Lamp]"):
    (tmp_path / "terms.yaml").write_text(terms)
    if learned is not None:
        save_learned(str(tmp_path / "learned.json"), learned)
    return PrivacyGateway(str(tmp_path))


def test_learned_names_are_replaced(tmp_path):
    gw = learning(tmp_path, {"room": ["Sunroom"], "entity": ["light.robin_lamp"]})
    out = gw.redact("is light.robin_lamp on in the Sunroom")
    assert out.text == "is <ENTITY-1> on in the <ROOM-1>"
    assert gw.terms.learned == 2


def test_ignore_applies_to_learned_names(tmp_path):
    gw = learning(tmp_path, {"device": ["Lamp"]})
    assert gw.redact("the Lamp").text == "the Lamp"


def test_terms_win_over_learned_duplicates(tmp_path):
    gw = learning(tmp_path, {"room": ["robin"]})
    assert gw.redact("Robin").text == "<PERSON-1>"
    assert gw.terms.learned == 0


def test_no_learned_file_is_fine(tmp_path):
    gw = learning(tmp_path, None)
    assert gw.redact("Robin").text == "<PERSON-1>"


def test_a_malformed_learned_file_fails_closed(tmp_path):
    gw = learning(tmp_path, None)
    (tmp_path / "learned.json").write_text('{"identifiers": {"room": "Sunroom"}}')
    with pytest.raises(PrivacyGatewayError, match="list of strings"):
        gw.redact("hello")


def test_new_learned_names_are_picked_up(tmp_path):
    gw = learning(tmp_path, {"room": ["Sunroom"]})
    assert gw.redact("Attic").text == "Attic"
    save_learned(str(tmp_path / "learned.json"), {"room": ["Sunroom", "Attic"]})
    os.utime(tmp_path / "learned.json", (1, 1))
    assert gw.redact("Attic").text == "<ROOM-1>"