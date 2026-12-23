"""What the end-to-end tests share: a fake Home Assistant, a dispatcher running against it, and ways to
call the dispatcher's API. All names are made up."""

# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false, reportAttributeAccessIssue=false

import argparse, asyncio, json, os, time
from typing import Any, cast

import yaml
from aiohttp import web

from dispatcher.homeassistant import HAAccess
from dispatcher.jobs import JobError
from dispatcher.service.api import Api
from dispatcher.service.app import Dispatcher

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
        self.answer = None  # the answer id ask_question hears, or None for one that matched nothing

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
        if domain == "input_boolean" and data["entity_id"] in self.states:  # one that doesn't exist is ignored
            await self.change(data["entity_id"], "on" if service == "turn_on" else "off")
        if "return_response" in request.query:
            heard = {"id": self.answer, "sentence": self.answer or "purple", "slots": {}}
            return web.json_response({"changed_states": [], "service_response": heard})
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


def args(tmp_path):
    return argparse.Namespace(
        data=str(tmp_path), concurrency=1, echo_seconds=0, learn_hours=0, mode="capture",
        quick_model="claude-haiku-5-5", quick_effort="low", think_model="claude-opus-5-5", think_effort="high",
        search_uses=0, fallbacks=False, override_entity="input_select.claude_updates_to",
        project_entity="input_select.claude_project", notes=str(tmp_path / "notes"), state_budget=8000,
        conversations=True, url="", talk_entity="input_boolean.claude_conversation", talk_minutes=3, listen_seconds=15,
        local_entity="input_boolean.claude_local_only", plugins=[], prometheus_url="", loki_url="", primer_url="",
        embeddings=False, models=str(tmp_path / "models"), models_offline=True, mcp_token="")


def run_dispatcher(tmp_path, body, states=None, targets=TARGETS, plugins=(), **options):
    """Start a dispatcher against a fake Home Assistant, with the plugins named and any other service
    `options`, run `body(dispatcher, fake)`, and stop."""
    (tmp_path / "private").mkdir()
    (tmp_path / "private" / "terms.yaml").write_text("identifiers: {}\n")
    if targets is not None:
        (tmp_path / "targets.yaml").write_text(yaml.safe_dump(targets))

    async def main():
        selects = {"input_select.claude_updates_to": "Follow me", "input_select.claude_project": "Automatic"}
        fake = FakeHA(states={**selects, **(states or {})})
        ha = HAAccess(await fake.start(), TOKEN)
        d = Dispatcher(argparse.Namespace(**{**vars(args(tmp_path)), "plugins": list(plugins), **options}), ha)
        await d.start()
        try:
            return await body(d, fake)
        finally:
            await d.stop()
            await fake.stop()
    return asyncio.run(main())


class Request:
    """A request with a JSON body, as far as the API's handlers read one."""
    def __init__(self, body: object):
        self.body = body

    async def read(self) -> bytes:
        return json.dumps(self.body).encode()


def request(body: object = None) -> Any:
    """A request to hand an API handler, with this JSON body."""
    return Request(body)


def answered(response: web.Response) -> Any:
    """An API response's JSON."""
    return json.loads(cast(bytes, response.body))


async def answer(d, **body) -> Any:
    """What /voice answers for this body, as JSON, or the status if it isn't 200."""
    r = await Api(d).voice(request(body))
    return answered(r) if r.status == 200 else r.status


async def say(d, **body) -> Any:
    """What /voice says for this body, or the status if it isn't 200."""
    reply = await answer(d, **body)
    return reply["speech"] if isinstance(reply, dict) else reply


def post(d, body):
    """Call /announce with a JSON body."""
    return Api(d).announce(request(body))


def override(d, target):
    """Call /override for a target."""
    return Api(d).override(request({"target": target}))


def announcements(fake):
    return [call for call in fake.calls if call[0] != "input_select"]


def projects(tmp_path, *names):
    for name in names:
        (tmp_path / "notes" / name / "decisions").mkdir(parents=True)


def two_projects(tmp_path):
    for name in ["homelab", "garden"]:
        folder = tmp_path / "notes" / name
        folder.mkdir(parents=True)
        (folder / "state.md").write_text("The pump backups run on <HOST-7>.")


def sent(tmp_path):
    """The first message of each request captured instead of being sent to Claude, oldest first."""
    names = sorted(os.listdir(tmp_path / "captures"))
    return [json.loads((tmp_path / "captures" / n).read_text())["request"]["messages"][0]["content"] for n in names]


async def slow_kind(job):
    await asyncio.sleep(30)
    return ""


async def boom(job):
    raise JobError("nope")