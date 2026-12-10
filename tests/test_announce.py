"""Choosing where to speak, and speaking there, against a fake Home Assistant. All names are made up."""

# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false, reportAttributeAccessIssue=false

import argparse, asyncio, json, logging, os, time
from datetime import time as clock
from types import SimpleNamespace as NS

import pytest
import yaml
from aiohttp import web

import announce, claude, homeassistant, jobs
from dispatcher import Dispatcher
from voice import ACKNOWLEDGEMENTS, LOCAL_NOTE, LOCAL_ONLY, QUICK_NOTE, THINK_NOTE

TOKEN = "fake-token"

TARGETS = {
    "sinks": [
        {"name": "Study satellite", "kind": "satellite", "entity": "assist_satellite.study", "area": "Study"},
        {"name": "Den satellite", "kind": "satellite", "entity": "assist_satellite.den", "area": "Den"},
        {"name": "Den speaker", "kind": "media_player", "entity": "media_player.den", "area": "Den",
         "aliases": ["the big speaker"], "announce": True},
        {"name": "Porch speaker", "kind": "media_player", "entity": "media_player.porch", "tts": "tts.other"},
        {"name": "Phone", "kind": "phone", "entity": "notify.mobile_app_phone"},
        {"name": "Phone notification", "kind": "notify", "entity": "notify.mobile_app_phone"}
    ],
    "areas": {"Den": "Den speaker"},
    "default": "Phone"
}


def router(tmp_path, targets=TARGETS):
    path = tmp_path / "targets.yaml"
    path.write_text(yaml.safe_dump(targets))
    r = announce.Router(str(path))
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
    speaker = announce.Choice(r.targets.sink("Den speaker"), "area")
    satellite = announce.Choice(r.targets.sink("Den satellite"), "satellite")
    phone = announce.Choice(r.targets.sink("Phone"), "default")
    assert r.fallback(speaker, "assist_satellite.den", NOON) == announce.Choice(r.targets.sink("Den satellite"), "fallback")
    assert r.fallback(satellite, "assist_satellite.den", NOON).sink.name == "Phone"
    assert r.fallback(speaker, None, NOON).sink.name == "Phone"
    assert r.fallback(phone, None, NOON) is None


def test_a_fallback_never_breaks_quiet_hours(tmp_path):
    r = router(tmp_path, {**TARGETS, "quiet_hours": {"start": "22:00", "end": "07:00", "sink": "Phone notification"},
                          "default": "Phone notification"})
    quiet = announce.Choice(r.targets.sink("Phone notification"), "quiet")
    speaker = announce.Choice(r.targets.sink("Den speaker"), "override")
    assert r.fallback(quiet, "assist_satellite.den", clock(23, 0)) is None
    assert r.fallback(speaker, "assist_satellite.den", clock(23, 0)).sink.name == "Phone notification"
    assert r.fallback(speaker, "assist_satellite.den", NOON).sink.name == "Den satellite"


def test_quiet_hours_within_one_day(tmp_path):
    quiet = announce.Quiet(clock(13, 0), clock(15, 0), "x")
    assert quiet.active(clock(14, 0)) and not quiet.active(clock(15, 0)) and not quiet.active(clock(12, 0))


def test_unquoted_times_in_yaml(tmp_path):
    path = tmp_path / "targets.yaml"
    path.write_text(yaml.safe_dump(TARGETS) + "quiet_hours: {start: 22:00, end: 7:30, sink: Phone}\n")
    r = announce.Router(str(path))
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
    with pytest.raises(announce.TargetsError, match=message):
        announce.Router(str(path)).load()


def test_a_missing_file_is_refused(tmp_path):
    with pytest.raises(announce.TargetsError, match="copy config/targets.example.yaml"):
        announce.Router(str(tmp_path / "targets.yaml")).load()


def test_changes_are_picked_up(tmp_path):
    r = router(tmp_path)
    assert not r.load()
    (tmp_path / "targets.yaml").write_text(yaml.safe_dump({**TARGETS, "default": "Porch speaker"}))
    os.utime(tmp_path / "targets.yaml", (1, 1))
    assert r.load() and r.resolve(None, None, NOON).sink.name == "Porch speaker"


def test_the_example_is_valid():
    path = os.path.join(os.path.dirname(__file__), "..", "config", "targets.example.yaml")
    announce.Router(path).load()


# How each kind is called

def test_calls(tmp_path):
    t = router(tmp_path).targets
    assert announce.call(t.sink("Study satellite"), "hi", t.tts) == (
        "assist_satellite", "announce", {"entity_id": "assist_satellite.study", "message": "hi"})
    assert announce.call(t.sink("Study satellite"), "hi", t.tts, chime=False) == (
        "assist_satellite", "announce", {"entity_id": "assist_satellite.study", "message": "hi", "preannounce": False})
    assert announce.call(t.sink("Den speaker"), "a b&c", t.tts) == ("media_player", "play_media", {
        "entity_id": "media_player.den", "announce": True, "media_content_type": "music",
        "media_content_id": "media-source://tts/tts.chatterbox?message=a%20b%26c"})
    assert announce.call(t.sink("Porch speaker"), "hi", t.tts) == (
        "tts", "speak", {"entity_id": "tts.other", "media_player_entity_id": "media_player.porch", "message": "hi"})
    assert announce.call(t.sink("Phone"), "hi", t.tts) == (
        "notify", "mobile_app_phone", {"message": "TTS", "data": {"tts_text": "hi"}})
    assert announce.call(t.sink("Phone notification"), "hi", t.tts, "Doorbell") == (
        "notify", "mobile_app_phone", {"title": "Doorbell", "message": "hi"})


# A fake Home Assistant

class FakeHA:
    """Answers REST service calls and state reads, and the websocket commands the watcher sends.
    Records every service call. `push()` sends an event to connected watchers."""

    def __init__(self, states=None, running=True):
        self.calls = []
        self.states = states or {}
        self.running = running
        self.sockets = []
        self.fail = None  # an HTTP status to answer service calls with
        self.failing = set()  # entity ids whose service calls are refused, as a player that can't play is

    async def service(self, request):
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        if self.fail:
            return web.Response(status=self.fail, text="Service not found.")
        domain, service, data = request.match_info["domain"], request.match_info["service"], await request.json()
        self.calls.append((domain, service, data))
        refused = next((v for v in data.values() if isinstance(v, str) and v in self.failing), None)
        if refused:
            return web.json_response({"message": f"Entity {refused} does not support action {domain}.{service}"},
                                     status=400)
        if (domain, service) == ("input_select", "select_option"):
            await self.change(data["entity_id"], data["option"])
        return web.json_response([])

    async def change(self, entity_id, state):
        """Set a state and tell watchers, as Home Assistant does."""
        old = self.states.get(entity_id)
        self.states[entity_id] = state
        await self.push(1, {"event_type": "state_changed", "data": {
            "entity_id": entity_id, "old_state": {"state": old}, "new_state": {"state": state}}})

    async def state(self, request):
        entity_id = request.match_info["entity_id"]
        if entity_id not in self.states:
            return web.json_response({"message": "Entity not found."}, status=404)
        return web.json_response({"entity_id": entity_id, "state": self.states[entity_id]})

    async def websocket(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"type": "auth_required"})
        auth = await ws.receive_json()
        if auth.get("access_token") != TOKEN:
            await ws.send_json({"type": "auth_invalid"})
            await ws.close()
            return ws
        await ws.send_json({"type": "auth_ok"})
        self.sockets.append(ws)
        async for message in ws:
            command = json.loads(message.data)
            if command["type"] == "get_config":
                result = {"state": "RUNNING" if self.running else "NOT_RUNNING"}
                await ws.send_json({"id": command["id"], "type": "result", "success": True, "result": result})
            else:
                await ws.send_json({"id": command["id"], "type": "result", "success": True, "result": None})
        self.sockets.remove(ws)
        return ws

    async def push(self, n, event):
        for ws in self.sockets:
            await ws.send_json({"id": n, "type": "event", "event": event})

    async def wake(self, entity_id, old="idle", new="processing"):
        await self.push(1, {"event_type": "state_changed", "data": {
            "entity_id": entity_id, "old_state": {"state": old}, "new_state": {"state": new}}})

    async def start(self):
        app = web.Application()
        app.router.add_post("/api/services/{domain}/{service}", self.service)
        app.router.add_get("/api/states/{entity_id}", self.state)
        app.router.add_get("/api/websocket", self.websocket)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{self.runner.addresses[0][1]}"
        return self.url

    async def stop(self):
        for ws in list(self.sockets):
            await ws.close()
        await self.runner.cleanup()


async def until(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.01)


# The client

def test_http_url():
    assert homeassistant.http_url("ws://homeassistant.example:8123/api/websocket") == "http://homeassistant.example:8123"
    assert homeassistant.http_url("https://homeassistant.example/") == "https://homeassistant.example"


def test_client_calls_and_reads():
    async def main():
        fake = FakeHA(states={"input_select.x": "Den"})
        client = homeassistant.Client(await fake.start(), TOKEN)
        try:
            await client.call("tts", "speak", {"message": "hi"})
            state, missing = await client.state("input_select.x"), await client.state("input_select.y")
            fake.fail = 400
            with pytest.raises(homeassistant.HomeAssistantError, match="HTTP 400: Service not found"):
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
        client = homeassistant.Client(await fake.start(), TOKEN, timeout=0.5)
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
            with pytest.raises(homeassistant.HomeAssistantError):
                await asyncio.wait_for(task, 5)
        finally:
            task.cancel()
            await client.close()
        return heard

    assert asyncio.run(main()) == ["assist_satellite.den", "assist_satellite.study"]


def test_watch_waits_for_home_assistant_to_start():
    async def main():
        fake = FakeHA(running=False)
        client = homeassistant.Client(await fake.start(), TOKEN)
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


# The dispatcher, end to end

def args(tmp_path, url):
    return argparse.Namespace(
        data=str(tmp_path), ha_url=url, ha_token=TOKEN, concurrency=1, echo_seconds=0, learn_hours=0, mode="capture",
        quick_model="claude-haiku-5-5", quick_effort="low", think_model="claude-opus-5-5", think_effort="high",
        search_uses=0, fallbacks=False, override_entity="input_select.claude_updates_to",
        project_entity="input_select.claude_project", notes=str(tmp_path / "notes"), state_budget=8000,
        conversations=True, url="", talk_entity="input_boolean.claude_conversation", talk_minutes=3,
        local_entity="input_boolean.claude_local_only")


def run_dispatcher(tmp_path, body, states=None, targets=TARGETS):
    """Start a dispatcher against a fake Home Assistant, run `body(dispatcher, fake)`, and stop."""
    (tmp_path / "private").mkdir()
    (tmp_path / "private" / "terms.yaml").write_text("identifiers: {}\n")
    if targets is not None:
        (tmp_path / "targets.yaml").write_text(yaml.safe_dump(targets))

    async def main():
        selects = {"input_select.claude_updates_to": "Follow me", "input_select.claude_project": "Automatic"}
        fake = FakeHA(states={**selects, **(states or {})})
        d = Dispatcher(args(tmp_path, await fake.start()))
        await d.start(None)
        try:
            return await body(d, fake)
        finally:
            await d.stop(None)
            await fake.stop()
    return asyncio.run(main())


def test_options_are_set_when_home_assistant_is_ready(tmp_path):
    async def body(d, fake):
        await until(lambda: fake.calls)
        return fake.calls[0]

    domain, service, data = run_dispatcher(tmp_path, body)
    assert (domain, service, data["entity_id"]) == ("input_select", "set_options", "input_select.claude_updates_to")
    assert data["options"][0] == "Follow me" and "Den" in data["options"]


def test_a_finished_job_is_spoken_where_you_last_were(tmp_path):
    async def body(d, fake):
        await until(lambda: d.announcer.ha_connected)
        await fake.wake("assist_satellite.den")
        await until(lambda: d.jobs.recall("last_satellite") == "assist_satellite.den")
        await fake.change("assist_satellite.den", "idle")  # finished replying, or the answer waits for it
        job_id, _ = d.jobs.add("echo", "the answer")
        await until(lambda: d.jobs.get(job_id)["announced"])
        return fake.calls[-1], d.jobs.get(job_id)

    (domain, service, data), job = run_dispatcher(tmp_path, body, states={"input_select.claude_updates_to": "Follow me"})
    assert (domain, service, data["entity_id"]) == ("media_player", "play_media", "media_player.den")
    assert data["media_content_id"].endswith("message=the%20answer")
    assert job["sink"] == "Den speaker"


def test_the_last_satellite_survives_a_restart(tmp_path):
    async def first(d, fake):
        await until(lambda: d.announcer.ha_connected)
        await fake.wake("assist_satellite.study")
        await until(lambda: d.jobs.recall("last_satellite"))
    run_dispatcher(tmp_path, first)
    store = jobs.Jobs(str(tmp_path / "jobs.db"), {}, 1)
    assert store.recall("last_satellite") == "assist_satellite.study"


def test_a_failed_job_says_so(tmp_path):
    async def body(d, fake):
        await until(lambda: d.announcer.ha_connected)
        d.jobs.kinds["boom"] = jobs.Kind(boom, announce=True)
        job_id, _ = d.jobs.add("boom", "anything")
        await until(lambda: d.jobs.get(job_id)["announced"])
        return fake.calls[-1]

    _, _, data = run_dispatcher(tmp_path, body)
    assert data["data"]["tts_text"] == "Sorry, I couldn't get an answer to that."


async def boom(request):
    raise jobs.JobError("nope")


def test_unannounced_kinds_stay_quiet(tmp_path):
    async def body(d, fake):
        await until(lambda: d.announcer.ha_connected)
        await until(lambda: len(fake.calls) == 2)  # set_options on both dropdowns
        job_id, _ = d.jobs.add("redact", "hello")
        await until(lambda: d.jobs.get(job_id)["status"] == "done")
        await asyncio.sleep(0.1)
        return len(fake.calls), d.jobs.get(job_id)["announced"]

    assert run_dispatcher(tmp_path, body) == (2, None)


def post(d, body):
    """Call the /announce handler directly with a JSON body."""
    class Request:
        async def read(self):
            return json.dumps(body).encode()
    return d.announcer.announce_request(Request())


def test_announce_endpoint(tmp_path):
    async def body(d, fake):
        await until(lambda: d.announcer.ha_connected)
        followed = await post(d, {"message": "dinner's ready"})
        asked = await post(d, {"message": "hi", "sink": "porch_speaker", "title": "x"})
        unknown = await post(d, {"message": "hi", "sink": "Garage"})
        empty = await post(d, {"message": " "})
        return [(r.status, json.loads(r.body)) for r in (followed, asked, unknown, empty)], fake.calls[-1]

    responses, last = run_dispatcher(tmp_path, body, states={"input_select.claude_updates_to": "Study"})
    assert responses[0] == (200, {"sink": "Study satellite", "reason": "override"})
    assert responses[1] == (200, {"sink": "Porch speaker", "reason": "asked"})
    assert responses[2][0] == 404 and responses[3][0] == 400
    assert last[0:2] == ("tts", "speak")


def test_an_announcement_falls_back_and_says_so(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="dispatcher")

    async def body(d, fake):
        await until(lambda: d.announcer.ha_connected)
        d.jobs.remember("last_satellite", "assist_satellite.den")
        fake.failing.add("media_player.den")
        fell_back = await post(d, {"message": "dinner's ready"})
        asked = await post(d, {"message": "hi", "sink": "Den speaker"})
        return (fell_back.status, json.loads(fell_back.body)), asked.status, fake.calls[-2]

    fell_back, asked, call = run_dispatcher(tmp_path, body)
    assert fell_back == (200, {"sink": "Den satellite", "reason": "fallback"})
    assert call[0:2] == ("assist_satellite", "announce") and call[2]["entity_id"] == "assist_satellite.den"
    assert asked == 502  # a sink asked for by name isn't swapped for another
    events = {r.event: r for r in caplog.records if hasattr(r, "event")}
    assert events["announce_failed"].sink == "Den speaker"
    assert events["announce_fallback"].sink == "Den satellite" and events["announce_fallback"].failed == "Den speaker"
    assert events["announced"].fell_back_from == "Den speaker"
    assert "announced on Den satellite (fell back from Den speaker)" in caplog.text


def test_announce_without_targets(tmp_path):
    async def body(d, fake):
        r = await post(d, {"message": "hi"})
        return r.status, json.loads(r.body)["error"]

    status, error = run_dispatcher(tmp_path, body, targets=None)
    assert status == 503 and "targets.yaml doesn't exist" in error


def test_home_assistant_refusing_is_reported(tmp_path):
    async def body(d, fake):
        await until(lambda: d.announcer.ha_connected)
        fake.fail = 500
        r = await post(d, {"message": "hi"})
        return r.status

    assert run_dispatcher(tmp_path, body) == 502


def test_metrics_show_announcing(tmp_path):
    async def body(d, fake):
        await until(lambda: d.announcer.ha_connected)
        connected = (await d.metrics(None)).text
        (tmp_path / "targets.yaml").write_text("sinks: nope")
        os.utime(tmp_path / "targets.yaml", (1, 1))
        broken = (await d.metrics(None)).text
        return connected, broken

    connected, broken = run_dispatcher(tmp_path, body)
    assert "dispatcher_ha_connected 1" in connected and "dispatcher_targets_ready 1" in connected
    assert "dispatcher_targets_ready 0" in broken


def override(d, target):
    class Request:
        async def read(self):
            return json.dumps({"target": target}).encode()
    return d.announcer.override(Request())


def test_override_by_voice(tmp_path):
    async def body(d, fake):
        await until(lambda: d.announcer.ha_connected)
        alias, area, back, unknown = [await override(d, t) for t in ("the big speaker", "study", "follow me", "Garage")]
        return [(r.status, json.loads(r.body)) for r in (alias, area, back, unknown)], fake.calls

    responses, calls = run_dispatcher(tmp_path, body, states={"input_select.claude_updates_to": "Follow me"})
    assert responses[0] == (200, {"option": "Den speaker", "follow": False})
    assert responses[1] == (200, {"option": "Study", "follow": False})
    assert responses[2] == (200, {"option": "Follow me", "follow": True})
    assert responses[3][0] == 404
    selected = [c[2]["option"] for c in calls if c[1] == "select_option"]
    assert selected == ["Den speaker", "Study", "Follow me"]


def test_a_choice_made_in_home_assistant_is_remembered(tmp_path):
    async def body(d, fake):
        await until(lambda: d.announcer.ha_connected)
        await fake.change("input_select.claude_updates_to", "Porch speaker")
        await until(lambda: d.jobs.recall("override") == "Porch speaker")
        await fake.change("input_select.claude_updates_to", "unavailable")
        await asyncio.sleep(0.1)
        return d.jobs.recall("override")

    assert run_dispatcher(tmp_path, body, states={"input_select.claude_updates_to": "Follow me"}) == "Porch speaker"


def test_the_override_is_put_back_after_home_assistant_restarts(tmp_path):
    async def first(d, fake):
        await until(lambda: d.announcer.ha_connected)
        await override(d, "porch speaker")
    run_dispatcher(tmp_path, first, states={"input_select.claude_updates_to": "Follow me"})

    # Home Assistant restarted meanwhile, so the select is back on its first option
    async def second(d, fake):
        await until(lambda: fake.states["input_select.claude_updates_to"] == "Porch speaker")
        return [c[1] for c in fake.calls if c[2]["entity_id"] == "input_select.claude_updates_to"]
    (tmp_path / "private" / "terms.yaml").unlink()
    (tmp_path / "private").rmdir()
    assert run_dispatcher(tmp_path, second, states={"input_select.claude_updates_to": "Follow me"}) == ["set_options", "select_option"]

# Voice commands

async def slow_kind(request):
    await asyncio.sleep(30)
    return ""

def say(d, **body):
    """What /voice answers for this body: the speech, or the status if it isn't 200."""
    class Request:
        async def read(self):
            return json.dumps(body).encode()

    async def call():
        r = await d.voice.handle(Request())
        return json.loads(r.body)["speech"] if r.status == 200 else r.status
    return call()


def test_voice_note_for_the_language_model(tmp_path):
    async def body(d, fake):
        class Request:
            def __init__(self, **body):
                self.body = body

            async def read(self):
                return json.dumps(self.body).encode()

        async def answer(**body):
            return json.loads((await d.voice.handle(Request(**body))).body)
        return (await answer(action="ask", request="why is the sky blue"),
                await answer(action="ask", request="plan my week", think=True),
                await answer(action="ask", request=" "))

    quick, think, empty = run_dispatcher(tmp_path, body)
    assert quick["speech"] in ACKNOWLEDGEMENTS and quick["note"] == QUICK_NOTE
    assert think["note"] == THINK_NOTE
    assert empty == {"speech": "I didn't catch the question."}


def test_voice_local_only(tmp_path):
    async def body(d, fake):
        await until(lambda: d.announcer.local_only)  # read once Home Assistant is ready
        job_id, _ = d.jobs.add("echo", "the answer")
        await until(lambda: d.jobs.get(job_id)["status"] == "done")
        local = await say(d, action="ask", request="why is the sky blue")
        more = await say(d, action="more", request="and at sunset?")
        newest_while_local = d.jobs.latest()["request"]
        await fake.change("input_boolean.claude_local_only", "off")
        await until(lambda: not d.announcer.local_only)
        asked = await say(d, action="ask", request="why is the sky blue")
        return local, more, newest_while_local, asked, d.jobs.latest()["request"]

    local, more, newest_while_local, asked, newest = run_dispatcher(
        tmp_path, body, states={"input_boolean.claude_local_only": "on"})
    assert local == more == LOCAL_ONLY
    assert newest_while_local == "the answer"  # nothing was queued
    assert asked in ACKNOWLEDGEMENTS and newest == "why is the sky blue"


def test_voice_local_only_note(tmp_path):
    async def body(d, fake):
        class Request:
            async def read(self):
                return json.dumps({"action": "ask", "request": "why is the sky blue"}).encode()
        await until(lambda: d.announcer.local_only)
        return json.loads((await d.voice.handle(Request())).body), d.jobs.latest()

    answer, newest = run_dispatcher(tmp_path, body, states={"input_boolean.claude_local_only": "on"})
    assert answer == {"speech": LOCAL_ONLY, "note": LOCAL_NOTE} and newest is None


def test_voice_asking_and_holding(tmp_path):
    async def body(d, fake):
        quick = await say(d, action="ask", request="why is the sky blue")
        think = await say(d, action="ask", request="plan my week", think=True)
        (tmp_path / "private" / "terms.yaml").write_text("architecture: [Zigbee2MQTT, Proxmox]")
        os.utime(tmp_path / "private" / "terms.yaml", (1, 1))
        held = await say(d, action="ask", request="why do zigbee2mqtt and proxmox fight")
        empty = await say(d, action="ask", request=" ")
        approved = await say(d, action="approve")
        again = await say(d, action="approve")
        return quick, think, held, empty, approved, again

    quick, think, held, empty, approved, again = run_dispatcher(tmp_path, body)
    assert quick in ACKNOWLEDGEMENTS
    assert think == "Okay, Claude will think it over. I'll tell you when it answers."
    assert held == ("That mentions Zigbee2MQTT and Proxmox, so I've held it. "
                    "Say send it anyway to send it, or cancel that.")
    assert empty == "I didn't catch the question."
    assert approved == "Okay, I've sent it to Claude."
    assert again == "There's nothing waiting to be sent."


class HeldBackStream:
    """Writes the spoken line, then holds back the rest of the answer until `finish` is set."""
    def __init__(self, finish):
        self.finish = finish

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def __aiter__(self):
        yield NS(type="text", text="SAY: Because of the sea")
        yield NS(type="text", text="ward wind.\n")
        await self.finish.wait()
        yield NS(type="text", text="\nThe full answer.")

    async def get_final_message(self):
        usage = NS(input_tokens=1, output_tokens=1, cache_read_input_tokens=0, cache_creation_input_tokens=0)
        return NS(content=[NS(type="text", text="SAY: Because of the seaward wind.\n\nThe full answer.")],
                  stop_reason="end_turn", model="claude-haiku-5-5", usage=usage, stop_details=None)


async def no_close():
    pass


def announcements(fake):
    return [call for call in fake.calls if call[0] != "input_select"]


def test_voice_says_on_it_then_the_spoken_line_once_the_satellite_has_finished(tmp_path):
    async def body(d, fake):
        await until(lambda: d.announcer.ha_connected)
        await fake.wake("assist_satellite.study")
        await until(lambda: d.jobs.recall("last_satellite") == "assist_satellite.study")
        finish = asyncio.Event()
        d.claude.mode = "forward"
        d.claude.client = NS(beta=NS(messages=NS(stream=lambda **request: HeldBackStream(finish))), close=no_close)
        speech = await say(d, action="ask", request="why is the sky blue")
        await fake.change("assist_satellite.study", "responding")  # saying "On it"
        job_id = d.jobs.latest()["id"]
        await until(lambda: job_id in d.announcer.followed)
        await asyncio.sleep(0.1)
        while_replying = announcements(fake)
        await fake.change("assist_satellite.study", "idle")
        await until(lambda: d.jobs.get(job_id)["announced"])
        running = d.jobs.get(job_id)["status"]
        finish.set()
        await until(lambda: d.jobs.get(job_id)["status"] == "done")
        await asyncio.sleep(0.1)
        return speech, while_replying, running, d.jobs.get(job_id), announcements(fake)

    speech, while_replying, running, job, said = run_dispatcher(tmp_path, body)
    assert speech in ACKNOWLEDGEMENTS
    assert while_replying == []  # didn't cut off the reply
    assert running == "running"  # said before the rest of the answer was written
    assert (job["result"], job["sink"]) == ("The full answer.", "Study satellite")
    assert said == [("assist_satellite", "announce", {"entity_id": "assist_satellite.study",
                                                      "message": "Because of the seaward wind.", "preannounce": False})]


def test_an_announced_answer_waits_for_the_satellite_to_finish_talking(tmp_path):
    async def body(d, fake):
        await until(lambda: d.announcer.ha_connected)
        await fake.wake("assist_satellite.study")
        await until(lambda: d.jobs.recall("last_satellite") == "assist_satellite.study")
        await fake.change("assist_satellite.study", "responding")  # the local model is still talking
        job_id, _ = d.jobs.add("think", "why is the sky blue")  # not a voice follow-up, so announced
        await until(lambda: d.jobs.get(job_id)["status"] == "done")
        await asyncio.sleep(0.1)
        while_replying = announcements(fake)
        await fake.change("assist_satellite.study", "idle")
        await until(lambda: d.jobs.get(job_id)["announced"])
        return while_replying, [c[1] for c in announcements(fake)]

    while_replying, said = run_dispatcher(tmp_path, body)
    assert while_replying == [] and said == ["announce"]


def test_voice_follows_up_a_failure_and_think_waits_for_the_whole_answer(tmp_path):
    async def body(d, fake):
        await until(lambda: d.announcer.ha_connected)
        d.jobs.kinds["quick"] = jobs.Kind(boom, announce=True)
        speech = await say(d, action="ask", request="why is the sky blue")
        job_id = d.jobs.latest()["id"]
        await until(lambda: d.jobs.get(job_id)["announced"])
        think = await say(d, action="ask", request="plan my week", think=True)
        return speech, d.jobs.get(job_id)["sink"], announcements(fake), think, d.announcer.asked_by_voice

    speech, sink, said, think, waiting = run_dispatcher(tmp_path, body)
    assert speech in ACKNOWLEDGEMENTS and sink == "Phone"
    assert said[-1][2]["data"]["tts_text"] == "Sorry, I couldn't get an answer to that."
    assert think == "Okay, Claude will think it over. I'll tell you when it answers."
    assert list(waiting) == []  # think isn't followed up


def test_voice_cancelling(tmp_path):
    async def body(d, fake):
        nothing = await say(d, action="cancel")
        d.jobs.kinds["slow"] = jobs.Kind(slow_kind)
        job_id, _ = d.jobs.add("slow", "x")
        await until(lambda: d.jobs.get(job_id)["status"] == "running")
        cancelled = await say(d, action="cancel")
        return nothing, cancelled, d.jobs.get(job_id)["status"]

    assert run_dispatcher(tmp_path, body) == ("There's nothing for Claude to cancel.", "Okay, I've cancelled it.", "cancelled")


def test_voice_what_did_claude_say(tmp_path):
    async def body(d, fake):
        before = await say(d, action="latest")
        job_id, _ = d.jobs.add("echo", "the answer")
        await until(lambda: d.jobs.get(job_id)["status"] == "done")
        answer = await say(d, action="latest")
        d.jobs.kinds["slow"] = jobs.Kind(slow_kind)
        slow, _ = d.jobs.add("slow", "x")
        await until(lambda: d.jobs.get(slow)["status"] == "running")
        busy = await say(d, action="latest")
        await d.jobs.cancel(slow)
        return before, answer, busy

    before, answer, busy = run_dispatcher(tmp_path, body)
    assert before == "Claude hasn't answered anything yet."
    assert answer == "the answer"
    assert busy == "Claude is still working on your last question."


def test_voice_choosing_where_updates_go(tmp_path):
    async def body(d, fake):
        await until(lambda: d.announcer.ha_connected)
        return [await say(d, action="updates", target=t) for t in ("the big speaker", "the den", "Garage")] + \
               [await say(d, action="follow"), await say(d, action="dance")]

    assert run_dispatcher(tmp_path, body, states={"input_select.claude_updates_to": "Follow me"}) == [
        "Okay, Claude's updates will go to Den speaker.",
        "Okay, Claude's updates will go to Den.",
        "I don't know a speaker or room called Garage.",
        "Okay, Claude's updates will follow you.",
        400
    ]

# The notes project

def projects(tmp_path, *names):
    for name in names:
        (tmp_path / "notes" / name / "decisions").mkdir(parents=True)


def test_the_project_dropdown_lists_the_notes_projects(tmp_path):
    projects(tmp_path, "homelab", "garden")

    async def body(d, fake):
        await until(lambda: any(c[2]["entity_id"] == "input_select.claude_project" for c in fake.calls))
        return [c[2]["options"] for c in fake.calls if c[2]["entity_id"] == "input_select.claude_project"][0]

    assert run_dispatcher(tmp_path, body) == ["Automatic", "No project", "garden", "homelab"]


def test_a_voice_question_belongs_to_the_chosen_project(tmp_path):
    projects(tmp_path, "homelab")

    async def body(d, fake):
        await until(lambda: d.announcer.ha_connected)
        await say(d, action="ask", request="why is the sky blue")
        await fake.change("input_select.claude_project", "homelab")
        await until(lambda: d.jobs.recall("project") == "homelab")
        await say(d, action="ask", request="when do backups run")
        await fake.change("input_select.claude_project", "No project")
        await until(lambda: d.jobs.recall("project") == "No project")
        await say(d, action="ask", request="what's for dinner")
        return [d.jobs.get(n)["project"] for n in (1, 2, 3)]

    assert run_dispatcher(tmp_path, body, states={"input_select.claude_project": "No project"}) == [None, "homelab", None]


def test_the_project_is_put_back_after_home_assistant_restarts(tmp_path):
    projects(tmp_path, "homelab")

    async def first(d, fake):
        await until(lambda: d.announcer.ha_connected)
        await fake.change("input_select.claude_project", "homelab")
        await until(lambda: d.jobs.recall("project") == "homelab")
    run_dispatcher(tmp_path, first)

    async def second(d, fake):
        await until(lambda: fake.states["input_select.claude_project"] == "homelab")
        return True
    (tmp_path / "private" / "terms.yaml").unlink()
    (tmp_path / "private").rmdir()
    assert run_dispatcher(tmp_path, second)


def test_a_job_can_name_a_project(tmp_path):
    projects(tmp_path, "homelab")

    async def body(d, fake):
        class Request:
            def __init__(self, body):
                self.body = body

            async def read(self):
                return json.dumps(self.body).encode()

        good = await d.add_job(Request({"kind": "echo", "request": "hi", "project": "homelab"}))
        bad = await d.add_job(Request({"kind": "echo", "request": "hi", "project": "nope"}))
        return good.status, d.jobs.get(1)["project"], bad.status, json.loads(bad.body)["error"]

    good, project, bad, error = run_dispatcher(tmp_path, body)
    assert (good, project, bad) == (202, "homelab", 400)
    assert "no project 'nope'" in error

def test_a_missing_dropdown_is_reported_not_filled(tmp_path, caplog):
    async def body(d, fake):
        del fake.states["input_select.claude_project"]
        await until(lambda: d.announcer.ha_connected)
        await until(lambda: "claude_project doesn't exist" in caplog.text)
        return [c[2]["entity_id"] for c in fake.calls]

    assert run_dispatcher(tmp_path, body) == ["input_select.claude_updates_to"]

# Briefing from the notes

def sent(tmp_path):
    """The messages of the requests captured instead of being sent to Claude, oldest first."""
    names = sorted(os.listdir(tmp_path / "captures"))
    return [json.loads((tmp_path / "captures" / n).read_text())["request"]["messages"][0]["content"] for n in names]


def test_a_job_in_a_project_is_briefed_from_its_notes(tmp_path, caplog):
    folder = tmp_path / "notes" / "homelab"
    (folder / "decisions").mkdir(parents=True)
    (folder / "state.md").write_text("Robin looks after the backups.")
    (folder / "decisions" / "0001-nightly-backups.md").write_text(
        "---\nproject: homelab\ndate: 2026-12-04\nstatus: accepted\n---\n# Back up nightly\n\nBackups run at two.")

    async def body(d, fake):
        (tmp_path / "private" / "terms.yaml").write_text("identifiers:\n  person: [Robin]")
        d.args.state_budget = 10
        job_id, _ = d.jobs.add("quick", "when do backups run", project="homelab")
        await until(lambda: d.jobs.get(job_id)["status"] == "done")
        plain, _ = d.jobs.add("quick", "when do backups run")
        await until(lambda: d.jobs.get(plain)["status"] == "done")
        return sent(tmp_path)

    (background, text), plain = run_dispatcher(tmp_path, body)
    assert plain.startswith("It's ") and plain.endswith(".\n\nwhen do backups run")  # no project, no brief
    assert background == {"type": "text", "cache_control": {"type": "ephemeral"},
                          "text": "Background on the project homelab, as it stands now:\n\n<PERSON-1> looks after the backups."}
    assert text["text"].startswith("It's ")
    assert "\n\nDecisions made before in homelab that may bear on this:\n\nDecision 0001" in text["text"]
    assert text["text"].endswith("The question:\n\nwhen do backups run")
    assert "homelab's notes had 1 real name(s) in them" in caplog.text
    assert "homelab/state.md is 30 characters, over its budget of 10" in caplog.text


def test_a_job_whose_notes_are_broken_goes_without_them(tmp_path, caplog):
    (tmp_path / "notes" / "homelab" / "decisions").mkdir(parents=True)
    (tmp_path / "notes" / "homelab" / "decisions" / "0001-bad.md").write_text("no frontmatter")

    async def body(d, fake):
        job_id, _ = d.jobs.add("quick", "when do backups run", project="homelab")
        await until(lambda: d.jobs.get(job_id)["status"] == "done")
        return sent(tmp_path)

    [sent_text] = run_dispatcher(tmp_path, body)
    assert sent_text.endswith("\n\nwhen do backups run")
    assert "goes without its notes: homelab/decisions/0001-bad.md" in caplog.text

# Choosing the project

def test_voice_switches_the_project(tmp_path):
    projects(tmp_path, "home-lab")

    async def body(d, fake):
        await until(lambda: d.announcer.ha_connected)
        said = [await say(d, action="project", target=t) for t in ["the Home Lab project", "no project", "automatic", "garden", ""]]
        return said, fake.states["input_select.claude_project"]

    said, state = run_dispatcher(tmp_path, body)
    assert said == ["Okay, Claude's questions will go in home-lab.", "Okay, Claude's questions won't go in a project.",
                    "Okay, Claude will work out the project from each question.", "I don't know a project called garden.",
                    "Which project should Claude work on?"]
    assert state == "Automatic"


def test_automatic_works_out_the_project_and_carries_it_on(tmp_path):
    folder = tmp_path / "notes" / "homelab"
    folder.mkdir(parents=True)
    (folder / "state.md").write_text("Nightly backups of <HOST-1> go offsite weekly.")
    projects(tmp_path, "garden")

    async def body(d, fake):
        await until(lambda: d.announcer.ha_connected)
        asked = ["what's new in the garden", "are the offsite backups running", "carry on with that",
                 "why is the sky blue"]
        for text in asked:
            await say(d, action="ask", request=text)
        await say(d, action="project", target="garden")
        await say(d, action="ask", request="are the offsite backups running")
        return [d.jobs.get(n)["project"] for n in range(1, 6)]

    assert run_dispatcher(tmp_path, body) == ["garden", "homelab", "homelab", None, "garden"]

def two_projects(tmp_path):
    for name in ["homelab", "garden"]:
        folder = tmp_path / "notes" / name
        folder.mkdir(parents=True)
        (folder / "state.md").write_text("The pump backups run on <HOST-7>.")


def test_an_ambiguous_question_asks_which_project_on_the_satellite(tmp_path):
    two_projects(tmp_path)

    async def body(d, fake):
        await until(lambda: d.announcer.ha_connected)
        await fake.wake("assist_satellite.study")
        await until(lambda: d.jobs.recall("last_satellite") == "assist_satellite.study")
        reply = await say(d, action="ask", request="are the pump backups running")
        await asyncio.sleep(0.1)
        waited = [c for c in fake.calls if c[1] == "start_conversation"]  # still saying "Hold on."
        await fake.change("assist_satellite.study", "idle")
        await until(lambda: any(c[1] == "start_conversation" for c in fake.calls))
        assert waited == []
        asked = [c[2] for c in fake.calls if c[1] == "start_conversation"][0]
        nothing_yet = d.jobs.latest()
        wrong = await say(d, action="pick", target="the orchard one")
        picked = await say(d, action="pick", target="the Garden one")
        again = await say(d, action="pick", target="garden")
        return reply, asked, nothing_yet, wrong, picked, d.jobs.latest()["project"], again

    reply, asked, nothing_yet, wrong, picked, project, again = run_dispatcher(tmp_path, body)
    assert reply == "Hold on."
    assert asked["entity_id"] == "assist_satellite.study" and asked["preannounce"] is False
    assert asked["start_message"] == "Is that about garden or homelab?"
    assert "claude_pick_project" in asked["extra_system_prompt"] and "garden, homelab" in asked["extra_system_prompt"]
    assert nothing_yet is None  # nothing is queued until you say
    assert wrong == "I don't know a project called orchard. Is it garden or homelab?"
    assert picked in ACKNOWLEDGEMENTS and project == "garden"
    assert again == "There's no question waiting for a project."


def test_neither_and_cancel_and_no_satellite(tmp_path):
    two_projects(tmp_path)

    async def body(d, fake):
        await until(lambda: d.announcer.ha_connected)
        asked = await say(d, action="ask", request="are the pump backups running")  # no satellite heard yet
        neither = await say(d, action="pick", target="neither of them")
        project = d.jobs.latest()["project"]
        await say(d, action="ask", request="are the pump backups running")
        dropped = await say(d, action="cancel")
        return asked, neither, project, dropped, d.jobs.latest()["id"]

    asked, neither, project, dropped, last = run_dispatcher(tmp_path, body)
    assert asked == "Is that about garden or homelab? Say the garden one, or neither."
    assert neither in ACKNOWLEDGEMENTS and project is None
    assert dropped == "Okay, I've dropped that question." and last == 1

# Proposed decisions

def test_an_answer_s_proposed_decision_is_written_to_its_project(tmp_path, caplog):
    projects(tmp_path, "homelab")
    caplog.set_level("INFO")

    async def body(d, fake):
        (tmp_path / "private" / "terms.yaml").write_text("identifiers:\n  person: [Robin]")

        async def answering(route, text, **given):
            return claude.Answer("Run a cable.", "It's the fix.", {},
                                 claude.Memory("Cable for <HOST-1>", "Robin will run it.", None))
        d.claude.ask = answering
        job_id, _ = d.jobs.add("quick", "fix it", project="homelab")
        await until(lambda: d.jobs.get(job_id)["status"] == "done")
        loose, _ = d.jobs.add("quick", "fix it")
        await until(lambda: d.jobs.get(loose)["status"] == "done")
        return d.jobs.get(job_id)["result"], d.jobs.get(loose)["result"]

    result, loose = run_dispatcher(tmp_path, body)
    assert result == "It's the fix.\n\n*(Proposed as decision homelab/0001-cable-for-host-1.md, for review.)*"
    assert loose == "It's the fix."  # no project, so nothing kept
    written = (tmp_path / "notes" / "homelab" / "decisions" / "0001-cable-for-host-1.md").read_text()
    assert "status: proposed\nproposed_by: job 1\n" in written
    assert written.endswith("# Cable for <HOST-1>\n\n<PERSON-1> will run it.")  # a name that slipped in is redacted
    assert "job 2 proposed a decision but has no project" in caplog.text

# Follow-up threads

def test_tell_me_more_continues_the_last_answer_s_thread_with_its_history(tmp_path):
    projects(tmp_path, "homelab")

    async def body(d, fake):
        nothing = await say(d, action="more")
        first, _ = d.jobs.add("quick", "first question", project="homelab")
        await until(lambda: d.jobs.get(first)["status"] == "done")
        more = await say(d, action="more")
        await until(lambda: d.jobs.latest()["status"] == "done")
        follow = await say(d, action="more", request="and a third")
        await until(lambda: d.jobs.latest()["status"] == "done")
        for _ in range(2):
            d.jobs.add("quick", "again", thread=first)
            await until(lambda: d.jobs.latest()["status"] == "done")
        return nothing, more, follow, [(j["thread"], j["project"], j["request"]) for j in map(d.jobs.get, range(1, 4))]

    nothing, more, follow, made = run_dispatcher(tmp_path, body)
    assert nothing == "There's nothing to follow up yet."
    assert more in ACKNOWLEDGEMENTS and follow in ACKNOWLEDGEMENTS
    assert made == [(1, "homelab", "first question"), (1, "homelab", "Tell me more about that."), (1, "homelab", "and a third")]
    # The second question has the first as a turn; the third has both; the fifth sums up the first two
    capture = sorted(os.listdir(tmp_path / "captures"))
    messages = [json.loads((tmp_path / "captures" / n).read_text())["request"]["messages"] for n in capture]
    assert [m["role"] for m in messages[1]] == ["user", "assistant", "user"]
    assert messages[1][0]["content"][-1]["text"] == "first question"
    assert messages[1][1]["content"][0]["text"].startswith("SAY: Captured; nothing was sent.")
    assert [m["role"] for m in messages[2]] == ["user", "assistant", "user", "assistant", "user"]
    assert messages[4][0]["content"][-1]["text"].startswith("Earlier in this conversation, in short:\n\n- Asked: first question")
    assert len(messages[4]) == 5  # two in full, the rest summed up

def test_a_question_soon_after_an_answer_carries_on_its_conversation(tmp_path):
    two_projects(tmp_path)

    async def body(d, fake):
        async def ask(request):
            await say(d, action="ask", request=request)
            await until(lambda: d.jobs.latest()["status"] == "done")
            return d.jobs.latest()

        garden = await ask("how is the garden project going")
        follow = await ask("and the other one")
        homelab = await ask("how is the homelab project going")
        d.jobs.db.execute("UPDATE jobs SET finished = '2026-01-01T00:00:00.000+00:00' WHERE id = ?", (homelab["id"],))
        later = await ask("and the other one")
        return [(j["thread"], j["project"]) for j in (garden, follow, homelab, later)]

    assert run_dispatcher(tmp_path, body) == [(1, "garden"), (1, "garden"), (3, "homelab"), (4, None)]

# Conversation logs

def test_each_answer_is_added_to_the_day_s_conversation_log(tmp_path):
    projects(tmp_path, "homelab")

    async def body(d, fake):
        (tmp_path / "private" / "terms.yaml").write_text("identifiers:\n  person: [Robin]")
        first, _ = d.jobs.add("quick", "why is Robin's sky blue")
        await until(lambda: d.jobs.get(first)["status"] == "done")
        d.args.conversations = False
        second, _ = d.jobs.add("quick", "not logged")
        await until(lambda: d.jobs.get(second)["status"] == "done")
        folder = tmp_path / "notes" / "conversations"
        return [(f.name, f.read_text()) for f in folder.iterdir()], (tmp_path / "private" / "placeholders.json").read_text()

    logs, placeholders = run_dispatcher(tmp_path, body)
    assert len(logs) == 1 and logs[0][0] == f"{time.strftime('%Y-%m-%d')}.md"
    assert "\n\n## " in logs[0][1] and "· conversation 1\n\n**You:** why is <PERSON-1>'s sky blue\n\n**Claude:** " in logs[0][1]
    assert "Robin" not in logs[0][1] and "not logged" not in logs[0][1] and "Robin" in placeholders

# Making projects by voice

def test_a_project_made_by_voice_is_listed_and_chosen(tmp_path):
    projects(tmp_path, "homelab")

    async def body(d, fake):
        await until(lambda: d.announcer.ha_connected)
        (tmp_path / "private" / "terms.yaml").write_text("identifiers:\n  person: [Robin]")
        made = await say(d, action="create", target="a new Ollama project")
        options = [c[2]["options"] for c in fake.calls if c[2]["entity_id"] == "input_select.claude_project" and "options" in c[2]][-1]
        await until(lambda: d.announcer.project_choice() == "ollama")
        again = await say(d, action="create", target="ollama")
        named = await say(d, action="create", target="Robin's stuff")
        empty = await say(d, action="create", target="  ")
        return made, options, again, named, empty

    made, options, again, named, empty = run_dispatcher(tmp_path, body)
    assert made == "Okay, I've made the ollama project, and Claude's questions will go in it."
    assert options == ["Automatic", "No project", "homelab", "ollama"]
    assert again == "There's already a project called ollama, so Claude's questions will go in that."
    assert named == "That name has a real name in it, which can't go in Claude's notes. Try another."
    assert empty == "What should the new project be called?"
    assert not (tmp_path / "notes" / "robin-s-stuff").exists()