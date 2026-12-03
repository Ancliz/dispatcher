"""Learning names from Home Assistant, against a fake websocket server. All names are made up."""

# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false, reportAttributeAccessIssue=false

import asyncio, json, os

import pytest
from aiohttp import web

import gateway, homeassistant

TOKEN = "fake-token"

REGISTRIES = {
    "config/area_registry/list": [{"area_id": "sunroom", "name": "Sunroom", "aliases": ["Glass Room"]},
                                  {"area_id": "x", "name": "X"}],
    "config/floor_registry/list": [{"floor_id": "up", "name": "Upper Level", "aliases": []}],
    "config/device_registry/list": [{"id": "d1", "name": "ACME Plug 3000", "name_by_user": "Robin's Lamp Plug"},
                                    {"id": "d2", "name": "Hallway Speaker", "name_by_user": None}],
    "config/entity_registry/list": [{"entity_id": "light.robin_lamp", "name": None, "aliases": ["Reading Light"]},
                                    {"entity_id": "sensor.attic_temp", "name": "Attic Heat", "aliases": []}],
    "get_states": [{"entity_id": "light.robin_lamp", "attributes": {"friendly_name": "Robin Lamp"}},
                   {"entity_id": "person.robin", "attributes": {"friendly_name": "Robin Example"}},
                   {"entity_id": "zone.work", "attributes": {"friendly_name": "Example Works"}},
                   {"entity_id": "sensor.count", "attributes": {"friendly_name": "42"}}],
    "get_config": {"location_name": "Example Cottage"}
}


async def fake_ha(registries=REGISTRIES, token=TOKEN, floors=True):
    """A Home Assistant that answers the commands homeassistant.fetch sends. Returns the runner and its URL."""
    async def websocket(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"type": "auth_required"})
        auth = await ws.receive_json()
        if auth.get("access_token") != token:
            await ws.send_json({"type": "auth_invalid", "message": "Invalid access token"})
            await ws.close()
            return ws
        await ws.send_json({"type": "auth_ok"})
        await ws.send_json({"type": "event", "event": {}})  # noise that must be skipped
        async for message in ws:
            command = json.loads(message.data)
            name = command["type"]
            if name == "config/floor_registry/list" and not floors:
                await ws.send_json({"id": command["id"], "type": "result", "success": False,
                                    "error": {"code": "unknown_command", "message": "Unknown command."}})
            elif name in registries:
                await ws.send_json({"id": command["id"], "type": "result", "success": True, "result": registries[name]})
            else:
                await ws.send_json({"id": command["id"], "type": "result", "success": False,
                                    "error": {"code": "unknown_error", "message": "broken"}})
        return ws

    app = web.Application()
    app.router.add_get("/api/websocket", websocket)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    return runner, f"http://127.0.0.1:{port}"


def fetch(**kwargs):
    token = kwargs.pop("use_token", TOKEN)

    async def main():
        runner, url = await fake_ha(**kwargs)
        try:
            return await homeassistant.fetch(url, token, timeout=5)
        finally:
            await runner.cleanup()
    return asyncio.run(main())


def test_websocket_url():
    assert homeassistant.websocket_url("http://homeassistant.example:8123") == "ws://homeassistant.example:8123/api/websocket"
    assert homeassistant.websocket_url("https://homeassistant.example/") == "wss://homeassistant.example/api/websocket"
    assert homeassistant.websocket_url("ws://homeassistant.example/api/websocket") == "ws://homeassistant.example/api/websocket"


def test_names_by_type():
    found = homeassistant.names(fetch())
    assert found == {
        "room": ["Glass Room", "Sunroom"],
        "floor": ["Upper Level"],
        "device": ["ACME Plug 3000", "Hallway Speaker", "Robin's Lamp Plug"],
        "entity": ["Attic Heat", "light.robin_lamp", "Reading Light", "Robin Lamp", "sensor.attic_temp", "sensor.count"],
        "person": ["Robin Example"],
        "place": ["Example Cottage", "Example Works"]
    }


def test_short_and_numeric_names_are_skipped():
    found = homeassistant.names(fetch())
    every = [n for names in found.values() for n in names]
    assert "X" not in every and "42" not in every


def test_older_home_assistant_without_floors():
    assert homeassistant.names(fetch(floors=False))["floor"] == []


def test_bad_token():
    with pytest.raises(homeassistant.HomeAssistantError, match="token was refused"):
        fetch(use_token="wrong")


def test_a_failed_command():
    registries = {k: v for k, v in REGISTRIES.items() if k != "get_states"}
    with pytest.raises(homeassistant.HomeAssistantError, match="get_states failed: broken"):
        fetch(registries=registries)


def test_unreachable():
    with pytest.raises(homeassistant.HomeAssistantError, match="cannot read"):
        asyncio.run(homeassistant.fetch("http://127.0.0.1:9", TOKEN, timeout=2))


def test_union_keeps_old_names():
    old = {"device": ["Old Plug"], "room": ["Sunroom"]}
    new = {"device": ["New Plug"], "room": ["sunroom"]}
    assert homeassistant.union(old, new) == {"device": ["New Plug", "Old Plug"], "room": ["sunroom"]}
    assert homeassistant.changes(old, new) == (1, 1)


def test_single_words():
    found = {"room": ["Sunroom", "Glass Room"], "entity": ["light.robin_lamp", "Lamp"]}
    assert homeassistant.single_words(found) == ["Lamp", "Sunroom"]


def test_save_is_readable_by_the_gateway(tmp_path):
    path = str(tmp_path / "learned.json")
    homeassistant.save_learned(path, {"room": ["Sunroom"]})
    assert gateway.read_learned(path) == {"room": ["Sunroom"]}
    assert json.loads(open(path).read())["learned"]


# The gateway with learned names

def setup_gateway(tmp_path, learned, terms="identifiers:\n  person: [Robin]\nignore: [Lamp]"):
    (tmp_path / "terms.yaml").write_text(terms)
    if learned is not None:
        homeassistant.save_learned(str(tmp_path / "learned.json"), learned)
    return gateway.Gateway(str(tmp_path))


def test_learned_names_are_replaced(tmp_path):
    gw = setup_gateway(tmp_path, {"room": ["Sunroom"], "entity": ["light.robin_lamp"]})
    out = gw.redact("is light.robin_lamp on in the Sunroom")
    assert out.text == "is <ENTITY-1> on in the <ROOM-1>"
    assert gw.terms.learned == 2


def test_ignore_applies_to_learned_names(tmp_path):
    gw = setup_gateway(tmp_path, {"device": ["Lamp"]})
    assert gw.redact("the Lamp").text == "the Lamp"


def test_terms_win_over_learned_duplicates(tmp_path):
    gw = setup_gateway(tmp_path, {"room": ["robin"]})
    assert gw.redact("Robin").text == "<PERSON-1>"
    assert gw.terms.learned == 0


def test_no_learned_file_is_fine(tmp_path):
    gw = setup_gateway(tmp_path, None)
    assert gw.redact("Robin").text == "<PERSON-1>"


def test_a_malformed_learned_file_fails_closed(tmp_path):
    gw = setup_gateway(tmp_path, None)
    (tmp_path / "learned.json").write_text('{"identifiers": {"room": "Sunroom"}}')
    with pytest.raises(gateway.GatewayError, match="list of strings"):
        gw.redact("hello")


def test_new_learned_names_are_picked_up(tmp_path):
    gw = setup_gateway(tmp_path, {"room": ["Sunroom"]})
    assert gw.redact("Attic").text == "Attic"
    homeassistant.save_learned(str(tmp_path / "learned.json"), {"room": ["Sunroom", "Attic"]})
    os.utime(tmp_path / "learned.json", (1, 1))
    assert gw.redact("Attic").text == "<ROOM-1>"