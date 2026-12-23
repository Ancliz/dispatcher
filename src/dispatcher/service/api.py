"""The HTTP API, and the web app that serves it. Every endpoint answers JSON, apart from /metrics and
the clip satellites play before listening again."""

import argparse, json, logging
from typing import Any, cast

from aiohttp import web

from dispatcher.announce import AnnounceError
from dispatcher.announce.router import FOLLOW_ME
from dispatcher.homeassistant import HAAccess
from dispatcher.house.talk import CLIP_PATH, clip
from dispatcher.jobs import Conflict, NotFound
from dispatcher.jobs.store import STATUSES
from dispatcher.notes import NotesError
from dispatcher.privacy import PrivacyGatewayError
from dispatcher.service import VERSION
from dispatcher.service.app import Dispatcher
from dispatcher.service.metrics import render

log = logging.getLogger("dispatcher")


async def json_body(request: web.Request) -> dict[str, Any] | None:
    """The request's JSON object, or None if it isn't one."""
    try:
        body: object = json.loads(await request.read())
    except ValueError:
        return None
    return cast(dict[str, Any], body) if isinstance(body, dict) else None


def error(reason: str, status: int) -> web.Response:
    return web.json_response({"error": reason}, status=status)


def reject(reason: str, status: int = 400) -> web.Response:
    """Refuse a job. The reason is logged, but never the request text, which isn't redacted yet."""
    log.info("rejected a job: %s", reason, extra={"event": "rejected", "reason": reason})
    return error(reason, status)


def refused(err: NotFound | Conflict) -> web.Response:
    """A job that isn't there (404), or can't be changed (409)."""
    return error(str(err), 404 if isinstance(err, NotFound) else 409)


class Api:
    def __init__(self, dispatcher: Dispatcher):
        self.dispatcher = dispatcher
        self.jobs = dispatcher.jobs
        self.clip = clip()  # a short silent WAV

    def add_routes(self, app: web.Application) -> None:
        app.router.add_get("/health", self.health)
        app.router.add_get("/metrics", self.metrics)
        app.router.add_post("/jobs", self.add_job)
        app.router.add_get("/jobs/latest", self.latest_job)
        app.router.add_get(r"/jobs/{id:\d+}", self.get_job)
        app.router.add_post(r"/jobs/{id:\d+|latest}/approve", self.approve_job)
        app.router.add_post(r"/jobs/{id:\d+|latest}/cancel", self.cancel_job)
        app.router.add_post("/announce", self.announce)
        app.router.add_post("/override", self.override)
        app.router.add_post("/voice", self.voice)
        app.router.add_get("/talk", self.talking)
        app.router.add_post("/talk/interrupted", self.interrupted)
        app.router.add_post("/conversations/local", self.local_turn)
        app.router.add_post("/recall", self.recall)
        app.router.add_get(CLIP_PATH, self.listening)
        if self.dispatcher.memory_server is not None:
            self.dispatcher.memory_server.add_routes(app)

    async def health(self, request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "version": VERSION, "started": self.dispatcher.started,
                                  "plugins": list(self.dispatcher.plugins.loaded)})

    async def metrics(self, request: web.Request) -> web.Response:
        return web.Response(text=render(self.dispatcher), content_type="text/plain", charset="utf-8")

    async def add_job(self, request: web.Request) -> web.Response:
        """Queue a job and answer at once with its id; the result is fetched later."""
        body = await json_body(request)
        if body is None:
            return reject("the request body must be a JSON object")
        kind, text, thread, project = body.get("kind"), body.get("request"), body.get("thread"), body.get("project")
        if not isinstance(kind, str) or not isinstance(text, str) or not text.strip():
            return reject("'kind' and 'request' must be non-empty strings")
        if thread is not None and (not isinstance(thread, int) or isinstance(thread, bool)):
            return reject("'thread' must be a job id")
        if project is not None:
            try:
                if not isinstance(project, str):
                    raise NotesError("'project' must be a string")
                self.dispatcher.notes.check_project(project)
            except NotesError as err:
                return reject(str(err))
        try:
            job_id, held = self.jobs.add(kind, text, thread, project)
        except ValueError as err:
            return reject(str(err))
        except PrivacyGatewayError:
            return reject("the redaction gateway can't run, so nothing was queued; see the log", status=503)
        answer: dict[str, Any] = {"id": job_id, "status": "held" if held else "queued"}
        if held:
            answer["held_for"] = held
        return web.json_response(answer, status=202, headers={"Location": f"/jobs/{job_id}"})

    def target(self, request: web.Request, *statuses: str) -> int:
        """The job a URL names: its id, or 'latest' for the newest with one of `statuses`."""
        name = request.match_info["id"]
        return int(name) if name != "latest" else self.jobs.latest_id(*statuses)

    async def approve_job(self, request: web.Request) -> web.Response:
        """Send one held job anyway. 'latest' approves the newest held job ("send it anyway")."""
        try:
            return web.json_response(self.jobs.approve(self.target(request, "held")))
        except (NotFound, Conflict) as err:
            return refused(err)

    async def cancel_job(self, request: web.Request) -> web.Response:
        """Cancel one job. 'latest' cancels the newest job that hasn't finished ("cancel that")."""
        try:
            return web.json_response(await self.jobs.cancel(self.target(request, "queued", "held", "running")))
        except (NotFound, Conflict) as err:
            return refused(err)

    async def get_job(self, request: web.Request) -> web.Response:
        job = self.jobs.get(int(request.match_info["id"]))
        if job is None:
            return error("no such job", 404)
        return web.json_response(job)

    async def latest_job(self, request: web.Request) -> web.Response:
        """The newest job, or with ?status=done the newest finished one ("what did claude say")."""
        status = request.query.get("status")
        if status is not None and status not in STATUSES:
            return error(f"status must be one of {', '.join(STATUSES)}", 400)
        job = self.jobs.latest(*([status] if status else []))
        if job is None:
            return error("no jobs yet", 404)
        return web.json_response(job)

    async def announce(self, request: web.Request) -> web.Response:
        """Say something wherever you are, or on a named sink. For automations as well as the
        dispatcher."""
        body = await json_body(request)
        if body is None:
            return error("the request body must be a JSON object", 400)
        message, sink, title = body.get("message"), body.get("sink"), body.get("title", "Claude")
        if not isinstance(message, str) or not message.strip():
            return error("'message' must be a non-empty string", 400)
        if sink is not None and (not isinstance(sink, str) or not sink.strip()):
            return error("'sink' must be a non-empty string", 400)
        if not isinstance(title, str):
            return error("'title' must be a string", 400)
        try:
            choice = await self.dispatcher.house.speaker.speak(message.strip(), sink, title)
        except AnnounceError as err:
            return error(str(err), err.status)
        return web.json_response({"sink": choice.sink.name, "reason": choice.reason})

    async def override(self, request: web.Request) -> web.Response:
        """Send updates to one place, or back to wherever you are: {"target": "the lounge"} or
        {"target": "Follow me"}. The answer says which option was chosen."""
        target = (await json_body(request) or {}).get("target")
        if not isinstance(target, str) or not target.strip():
            return error("'target' must be a non-empty string", 400)
        try:
            option = await self.dispatcher.house.selects.choose(target.strip())
        except AnnounceError as err:
            return error(str(err), err.status)
        return web.json_response({"option": option, "follow": option == FOLLOW_ME})

    async def talking(self, request: web.Request) -> web.Response:
        """Whether conversation mode is on, and the satellite it's listening on: {"on", "satellite"}."""
        talk = self.dispatcher.house.talk
        on = talk is not None and talk.on
        return web.json_response({"on": on, "satellite": talk.satellite if talk is not None and on else None})

    async def interrupted(self, request: web.Request) -> web.Response:
        """You talked over a reply, and the interrupter has stopped it: listen now. {"listening"} says
        whether it will, which it won't with conversation mode off."""
        talk = self.dispatcher.house.talk
        return web.json_response({"listening": talk is not None and talk.interrupt()})

    async def voice(self, request: web.Request) -> web.Response:
        """What Home Assistant's voice commands call, with an action and what it needs (see
        voice.commands.Voice). Always answers 200 with {"speech": ...}, the sentence to say, because
        Home Assistant's rest_command can't read the body of an error; only an unknown action is
        refused. When a question has been queued, "note" tells the local language model what happens next."""
        body = await json_body(request) or {}
        voice = self.dispatcher.voice
        action = body.get("action")
        if not isinstance(action, str) or action not in voice.actions:
            return error(f"'action' must be one of {', '.join(voice.actions)}", 400)
        speech, note = await voice.act(action, body)
        return web.json_response({"speech": speech, **({"note": note} if note else {})})

    async def local_turn(self, request: web.Request) -> web.Response:
        """A turn the local language model finished, from ollama-primer: {"question", "reply", "tools"
        (the names of the tools it called on the way), "turn" (1 for the first in Home Assistant's
        conversation)}. Added to the day's conversation log if it's an answer; the reply says whether."""
        body = await json_body(request)
        if body is None:
            return error("the request body must be a JSON object", 400)
        question, reply, tools, turn = body.get("question"), body.get("reply"), body.get("tools", []), body.get("turn", 1)
        if not isinstance(question, str) or not question.strip() or not isinstance(reply, str) or not reply.strip():
            return error("'question' and 'reply' must be non-empty strings", 400)
        if not isinstance(tools, list) or not all(isinstance(t, str) for t in cast(list[Any], tools)):
            return error("'tools' must be a list of tool names", 400)
        if not isinstance(turn, int) or isinstance(turn, bool) or turn < 1:
            return error("'turn' must be a whole number from 1", 400)
        outcome = self.dispatcher.local.add(question.strip(), reply.strip(), cast(list[str], tools), turn)
        return web.json_response({"outcome": outcome})

    async def recall(self, request: web.Request) -> web.Response:
        """Earlier notes a question clearly refers to, for ollama-primer to add to it before the local
        model reads it: {"question"} gives {"note", "ids"}, with note "" when nothing is recalled. Always
        200, so a problem only means nothing is added."""
        body = await json_body(request) or {}
        question = body.get("question")
        if not isinstance(question, str) or not question.strip():
            return web.json_response({"note": "", "ids": []})
        note, ids = self.dispatcher.toolbox.recall(question.strip())
        return web.json_response({"note": note, "ids": ids})

    async def listening(self, request: web.Request) -> web.Response:
        """The clip a satellite plays before it listens again, in conversation mode."""
        return web.Response(body=self.clip, content_type="audio/wav")


async def make_app(args: argparse.Namespace, ha: HAAccess) -> web.Application:
    """The web app, made inside the event loop, so the dispatcher can be too."""
    dispatcher = Dispatcher(args, ha)
    app = web.Application()
    Api(dispatcher).add_routes(app)

    async def start(app: web.Application) -> None:
        await dispatcher.start()

    async def stop(app: web.Application) -> None:
        await dispatcher.stop()
    app.on_startup.append(start)
    app.on_cleanup.append(stop)
    return app