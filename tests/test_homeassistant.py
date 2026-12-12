"""Home Assistant's API: reading the home's names, calling services and following events, against fake
Home Assistants. All names are made up."""

# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false, reportAttributeAccessIssue=false

import asyncio, json

import pytest
from aiohttp import web

from dispatcher.homeassistant import HomeAssistantError
from dispatcher.homeassistant.client import Client, http_url, websocket_url
from dispatcher.homeassistant.names import changes, fetch, names, single_words, union
from support import TOKEN, FakeHA, until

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


async def registry_server(registries=REGISTRIES, token=TOKEN, floors=True):
    """A Home Assistant that answers the commands names.fetch sends. Returns the runner and its URL."""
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


def read(**kwargs):
    token = kwargs.pop("use_token", TOKEN)

    async def main():
        runner, url = await registry_server(**kwargs)
        try:
            return await fetch(url, token, timeout=5)
        finally:
            await runner.cleanup()
    return asyncio.run(main())


# The home's names

def test_websocket_url():
    assert websocket_url("http://homeassistant.example:8123") == "ws://homeassistant.example:8123/api/websocket"
    assert websocket_url("https://homeassistant.example/") == "wss://homeassistant.example/api/websocket"
    assert websocket_url("ws://homeassistant.example/api/websocket") == "ws://homeassistant.example/api/websocket"


def test_names_by_type():
    found = names(read())
    assert found == {
        "room": ["Glass Room", "Sunroom"],
        "floor": ["Upper Level"],
        "device": ["ACME Plug 3000", "Hallway Speaker", "Robin's Lamp Plug"],
        "entity": ["Attic Heat", "light.robin_lamp", "Reading Light", "Robin Lamp", "sensor.attic_temp", "sensor.count"],
        "person": ["Robin Example"],
        "place": ["Example Cottage", "Example Works"]
    }


def test_short_and_numeric_names_are_skipped():
    found = names(read())
    every = [n for kind in found.values() for n in kind]
    assert "X" not in every and "42" not in every


def test_older_home_assistant_without_floors():
    assert names(read(floors=False))["floor"] == []


def test_bad_token():
    with pytest.raises(HomeAssistantError, match="token was refused"):
        read(use_token="wrong")


def test_a_failed_command():
    registries = {k: v for k, v in REGISTRIES.items() if k != "get_states"}
    with pytest.raises(HomeAssistantError, match="get_states failed: broken"):
        read(registries=registries)


def test_unreachable():
    with pytest.raises(HomeAssistantError, match="cannot read"):
        asyncio.run(fetch("http://127.0.0.1:9", TOKEN, timeout=2))


def test_union_keeps_old_names():
    old = {"device": ["Old Plug"], "room": ["Sunroom"]}
    new = {"device": ["New Plug"], "room": ["sunroom"]}
    assert union(old, new) == {"device": ["New Plug", "Old Plug"], "room": ["sunroom"]}
    assert changes(old, new) == (1, 1)


def test_single_words():
    found = {"room": ["Sunroom", "Glass Room"], "entity": ["light.robin_lamp", "Lamp"]}
    assert single_words(found) == ["Lamp", "Sunroom"]


# The client

def test_http_url():
    assert http_url("ws://homeassistant.example:8123/api/websocket") == "http://homeassistant.example:8123"
    assert http_url("https://homeassistant.example/") == "https://homeassistant.example"


def test_client_calls_and_reads():
    async def main():
        fake = FakeHA(states={"input_select.x": "Den"})
        client = Client(await fake.start(), TOKEN)
        try:
            await client.call("tts", "speak", {"message": "hi"})
            state, missing = await client.state("input_select.x"), await client.state("input_select.y")
            fake.fail = 400
            with pytest.raises(HomeAssistantError, match="HTTP 400: Service not found"):
                await client.call("notify", "nothing", {})
        finally:
            await client.close()
            await fake.stop()
        return fake.calls, state, missing

    calls, state, missing = asyncio.run(main())
    assert calls == [("tts", "speak", {"message": "hi"})]
    assert (state, missing) == ("Den", None)


def test_watch_reports_satellites_that_start_processing():
    async def main():
        fake = FakeHA()
        # A short timeout, to show it only limits requests, not how long the websocket stays open
        client = Client(await fake.start(), TOKEN, timeout=0.5)
        ready, heard = [], []

        async def on_ready():
            ready.append(True)
        task = asyncio.create_task(client.watch(on_ready, heard.append))
        try:
            await until(lambda: ready)
            await asyncio.sleep(0.8)
            await fake.wake("assist_satellite.den")
            await fake.wake("assist_satellite.den", old="processing", new="processing")  # an attribute change
            await fake.wake("assist_satellite.den", old="processing", new="responding")
            await fake.wake("light.den")
            await fake.wake("assist_satellite.study")
            await until(lambda: len(heard) == 2)
            await fake.stop()
            with pytest.raises(HomeAssistantError):
                await asyncio.wait_for(task, 5)
        finally:
            task.cancel()
            await client.close()
        return heard

    assert asyncio.run(main()) == ["assist_satellite.den", "assist_satellite.study"]


def test_watch_reports_changes_to_watched_entities_and_satellites():
    async def main():
        fake = FakeHA()
        client = Client(await fake.start(), TOKEN)
        changed = []

        async def on_ready():
            pass
        task = asyncio.create_task(client.watch(on_ready, lambda _: None, frozenset(["input_boolean.x"]),
                                                lambda entity, state: changed.append((entity, state))))
        try:
            await until(lambda: fake.sockets)
            await fake.change("input_boolean.x", "on")
            await fake.change("input_boolean.x", "on")  # not a change
            await fake.change("input_boolean.y", "on")  # not watched
            await fake.wake("assist_satellite.den")
            await until(lambda: len(changed) == 2)
            await asyncio.sleep(0.1)
        finally:
            task.cancel()
            await client.close()
            await fake.stop()
        return changed

    assert asyncio.run(main()) == [("input_boolean.x", "on"), ("assist_satellite.den", "processing")]


def test_watch_waits_for_home_assistant_to_start():
    async def main():
        fake = FakeHA(running=False)
        client = Client(await fake.start(), TOKEN)
        ready = []

        async def on_ready():
            ready.append(True)
        task = asyncio.create_task(client.watch(on_ready, lambda _: None))
        try:
            await until(lambda: fake.sockets)
            await asyncio.sleep(0.2)
            before = list(ready)
            await fake.push(2, {"event_type": "homeassistant_started", "data": {}})
            await until(lambda: ready)
        finally:
            task.cancel()
            await client.close()
            await fake.stop()
        return before

    assert asyncio.run(main()) == []