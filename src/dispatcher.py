"""Hands heavy questions from the house assistant to Claude, and brings the answers back to the room you're in.

The local assistant stays quick and private; this service takes the slow work off its hands. Each job
is queued, stripped of anything that identifies the home, sent to a worker, and announced when done.
"""

import argparse, asyncio, json, logging, os, sys, time
from datetime import datetime

from aiohttp import web

import announce, claude, gateway, ha, jobs, logsetup

VERSION = "0.0.8"

# Spoken when a job fails; the error itself is in the job, for reading
FAILED = "Sorry, I couldn't get an answer to that."

# Longer than any SAY: line; a cap so a long result (from echo, say) isn't read out for minutes
LONGEST = 1000

log = logging.getLogger("dispatcher")


def reject(reason, status=400):
    """Refuse a job. The reason is logged, but never the request text, which isn't redacted yet."""
    log.info("rejected a job: %s", reason, extra={"event": "rejected", "reason": reason})
    return web.json_response({"error": reason}, status=status)


async def json_body(request):
    """The request's JSON object, or None if it isn't one."""
    try:
        body = json.loads(await request.read())
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def spoken_list(items):
    """"a", "a and b", "a, b and c"."""
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


class AnnounceError(Exception):
    """Nothing was said. `status` is the HTTP status that fits."""
    def __init__(self, reason: str, status: int = 503):
        super().__init__(reason)
        self.status = status


class Dispatcher:
    def __init__(self, args):
        self.args = args
        self.started = jobs.now_iso()
        self.jobs: jobs.Jobs | None = None
        self.gateway: gateway.Gateway | None = None
        self.gateway_error: str | None = None
        self.learner: asyncio.Task[None] | None = None
        self.claude: claude.Claude | None = None
        self.last_learned: float | None = None  # Unix time of the last successful learn, for metrics
        self.router = announce.Router(os.path.join(args.data, "targets.yaml"))
        self.home: ha.Client | None = None
        self.watcher: asyncio.Task[None] | None = None
        self.ha_connected = False
        self.speaking: set[asyncio.Task[None]] = set()

    def ready_gateway(self):
        """The gateway with its term list up to date. Raises GatewayError when it can't run, so nothing
        may be sent. A change between working and not is logged once, not on every call."""
        try:
            if self.gateway is None:
                self.gateway = gateway.Gateway(os.path.join(self.args.data, "private"))
            self.gateway.load()
        except gateway.GatewayError as err:
            if str(err) != self.gateway_error:
                log.error("the redaction gateway can't run, so nothing can be sent to Claude: %s", err,
                          extra={"event": "gateway_error", "reason": str(err)})
            self.gateway_error = str(err)
            raise
        if self.gateway_error is not None:
            log.info("the redaction gateway works again", extra={"event": "gateway_ok"})
            self.gateway_error = None
        return self.gateway

    def holds(self, text):
        """What a job sending this text should be held for: the architecture terms left after
        redaction. A dry run, so nothing is saved. Raises GatewayError when the gateway can't run."""
        return self.ready_gateway().redact(text, save=False).architecture

    def sending(self, run, announce=False):
        """A kind that sends text out of the house, so it's checked for architecture first."""
        return jobs.Kind(run, check=self.holds, announce=announce)

    async def redacted(self, text):
        """The test 'redact' kind: returns exactly what would be sent, with placeholders saved."""
        return self.ready_gateway().redact(text).text

    def asking(self, route):
        """A kind that asks Claude: redacts the request, sends it, and restores the answer."""
        async def run(text):
            try:
                gw = self.ready_gateway()
                # Saves any new placeholders first, so the answer can be restored
                out = gw.redact(text)
                assert self.claude is not None
                answer = await self.claude.ask(route, out.text)
            except (gateway.GatewayError, claude.ClaudeError) as err:
                raise jobs.JobError(str(err)) from None
            return jobs.Outcome(gw.restore(answer.text), gw.restore(answer.say))
        return self.sending(run, announce=True)

    async def learn(self):
        """Read the home's names from Home Assistant and add them to learned.json."""
        path = os.path.join(self.args.data, "private", "learned.json")
        found = ha.names(await ha.fetch(self.args.ha_url, self.args.ha_token))
        try:
            old = gateway.read_learned(path)
        except gateway.GatewayError as err:
            log.warning("starting learned.json afresh: %s", err, extra={"event": "learn_reset"})
            old = {}
        added, missing = ha.changes(old, found)
        names = ha.union(old, found)
        if added or not os.path.exists(path):
            ha.save_learned(path, names)
        self.last_learned = time.time()
        counts = {kind: len(values) for kind, values in names.items()}
        # Counts only: the names themselves never go in the log
        log.info("learned %d name(s) from Home Assistant, %d new; %d no longer there but kept",
                 sum(counts.values()), added, missing,
                 extra={"event": "learned", "names": sum(counts.values()), "new": added, "missing": missing,
                        "types": counts})

    async def keep_learning(self):
        """Learn on start and every DISPATCH_LEARN_HOURS. After a failure, try again in 5 minutes."""
        while True:
            try:
                await self.learn()
                delay = self.args.learn_hours * 3600
            except ha.HomeAssistantError as err:
                log.warning("cannot learn names from Home Assistant: %s", err, extra={"event": "learn_failed", "reason": str(err)})
                delay = min(300, self.args.learn_hours * 3600)
            except OSError as err:
                log.error("cannot save learned names: %s", err, extra={"event": "learn_failed", "reason": str(err)})
                delay = min(300, self.args.learn_hours * 3600)
            await asyncio.sleep(delay)

    async def speak(self, message, sink=None, title="Claude"):
        """Say `message` where the router chooses, or on `sink` (a sink, alias or area) if given.
        Returns the Choice. Raises AnnounceError if nothing was said. The message is never logged."""
        if self.home is None:
            raise AnnounceError("set HA_URL and HA_TOKEN to announce anything")
        try:
            if self.router.load() and self.ha_connected:
                await self.set_options()
        except announce.TargetsError as err:
            raise AnnounceError(str(err)) from None
        if sink is not None:
            found = self.router.find(sink)
            if found is None:
                raise AnnounceError(f"{sink!r} isn't a sink, alias or area in targets.yaml", status=404)
            choice = announce.Choice(found, "asked")
        else:
            assert self.jobs is not None
            try:
                override = await self.home.state(self.args.override_entity)
            except ha.HomeAssistantError as err:
                self.log_unsaid(str(err))
                raise AnnounceError(str(err), status=502) from None
            choice = self.router.resolve(override, self.jobs.recall("last_satellite"), datetime.now().time())
        domain, service, data = announce.call(choice.sink, message, self.router.targets.tts, title)
        began = time.monotonic()
        try:
            await self.home.call(domain, service, data)
        except ha.HomeAssistantError as err:
            self.log_unsaid(str(err), choice)
            raise AnnounceError(str(err), status=502) from None
        seconds = round(time.monotonic() - began, 3)
        log.info("announced on %s (%s) in %.1f s", choice.sink.name, choice.reason, seconds,
                 extra={"event": "announced", "sink": choice.sink.name, "sink_kind": choice.sink.kind,
                        "reason": choice.reason, "seconds": seconds, "chars": len(message)})
        return choice

    def log_unsaid(self, reason, choice=None):
        where = f" on {choice.sink.name}" if choice else ""
        log.error("couldn't announce%s: %s", where, reason,
                  extra={"event": "announce_failed", "reason": reason, **({"sink": choice.sink.name} if choice else {})})

    async def announce_job(self, job):
        """Speak a finished job: its SAY: line (or result), or that it failed."""
        if job["status"] == "done":
            message = (job["say"] or job["result"] or "").strip()[:LONGEST] or "Done."
        else:
            message = FAILED
        try:
            choice = await self.speak(message)
        except AnnounceError as err:
            if self.home is None or err.status == 503:
                # Logged once by the router, or announcing isn't set up; not an error for every job
                log.debug("job %d wasn't announced: %s", job["id"], err)
            return
        assert self.jobs is not None
        self.jobs.announced(job["id"], choice.sink.name)

    def finished(self, job):
        """Called by the job store as each announced kind of job ends done or failed."""
        task = asyncio.create_task(self.announce_job(job), name=f"announce-{job['id']}")
        self.speaking.add(task)
        task.add_done_callback(self.speaking.discard)

    async def set_options(self):
        """Fill the override's input_select with Follow me and every sink and area, so voice targets
        always match targets.yaml."""
        assert self.home is not None
        try:
            self.router.load()
        except announce.TargetsError:
            return  # logged by the router
        options = self.router.options()
        entity = self.args.override_entity
        try:
            await self.home.call("input_select", "set_options", {"entity_id": entity, "options": options})
            # Home Assistant resets the select to Follow me when it restarts, so put back the last choice
            assert self.jobs is not None
            remembered = self.jobs.recall("override")
            if remembered in options and remembered != announce.FOLLOW_ME and await self.home.state(entity) == announce.FOLLOW_ME:
                await self.home.call("input_select", "select_option", {"entity_id": entity, "option": remembered})
                log.info("put back the override: updates go to %s", remembered,
                         extra={"event": "override_restored", "option": remembered})
        except ha.HomeAssistantError as err:
            log.warning("couldn't set the options of %s: %s", entity, err,
                        extra={"event": "options_failed", "reason": str(err)})
            return
        log.info("set %d option(s) on %s", len(options), entity, extra={"event": "options_set", "options": len(options)})

    async def ready(self):
        """Home Assistant is connected and has finished starting."""
        if not self.ha_connected:
            log.info("following Home Assistant", extra={"event": "ha_connected"})
        self.ha_connected = True
        await self.set_options()

    def heard(self, satellite):
        """A satellite started processing a command, so you're near it."""
        assert self.jobs is not None
        if self.jobs.recall("last_satellite") != satellite:
            log.info("last spoken to %s", satellite, extra={"event": "heard", "satellite": satellite})
        else:
            log.debug("last spoken to %s again", satellite)
        self.jobs.remember("last_satellite", satellite)

    def changed(self, entity, state):
        """A watched entity changed: the override, set by voice or in Home Assistant."""
        assert self.jobs is not None
        if entity != self.args.override_entity or state in ("unknown", "unavailable"):
            return
        if self.jobs.recall("override") != state:
            log.info("updates now go to %s", state, extra={"event": "override", "option": state})
        self.jobs.remember("override", state)

    async def choose(self, target):
        """Set the override from a spoken target, matched loosely. Returns the option chosen. Raises
        AnnounceError if nothing matches (404) or it can't be set."""
        if self.home is None:
            raise AnnounceError("set HA_URL and HA_TOKEN to change where updates go")
        try:
            self.router.load()
        except announce.TargetsError as err:
            raise AnnounceError(str(err)) from None
        option = self.router.option(target)
        if option is None:
            # The target is whatever was heard, so it isn't logged
            log.info("no sink or area matches the override asked for", extra={"event": "unknown_target"})
            raise AnnounceError("that isn't a sink, alias or area in targets.yaml", status=404)
        try:
            await self.home.call("input_select", "select_option", {"entity_id": self.args.override_entity, "option": option})
        except ha.HomeAssistantError as err:
            log.warning("couldn't set the override: %s", err, extra={"event": "override_failed", "reason": str(err)})
            raise AnnounceError(str(err), status=502) from None
        self.changed(self.args.override_entity, option)
        return option

    async def override(self, request):
        """Send updates to one place, or back to wherever you are: {"target": "the lounge"} or
        {"target": "Follow me"}. The answer says which option was chosen."""
        body = await json_body(request)
        target = body.get("target") if body else None
        if not isinstance(target, str) or not target.strip():
            return web.json_response({"error": "'target' must be a non-empty string"}, status=400)
        try:
            option = await self.choose(target.strip())
        except AnnounceError as err:
            return web.json_response({"error": str(err)}, status=err.status)
        return web.json_response({"option": option, "follow": option == announce.FOLLOW_ME})

    async def voice(self, request):
        """What Home Assistant's voice commands call. Always answers 200 with {"speech": ...}, the
        sentence to say, because Home Assistant's rest_command can't read the body of an error.
        {"action": "ask", "request": ..., "think": false}, "latest", "approve", "cancel",
        {"action": "updates", "target": ...} and "follow"."""
        body = await json_body(request)
        action = body.get("action") if body else None
        handlers = {"ask": self.voice_ask, "latest": self.voice_latest, "approve": self.voice_approve,
                    "cancel": self.voice_cancel, "updates": self.voice_updates, "follow": self.voice_follow}
        if action not in handlers:
            return web.json_response({"error": f"'action' must be one of {', '.join(handlers)}"}, status=400)
        assert body is not None
        return web.json_response({"speech": await handlers[action](body)})

    async def voice_ask(self, body):
        text, think = body.get("request"), body.get("think") is True
        if not isinstance(text, str) or not text.strip():
            return "I didn't catch the question."
        assert self.jobs is not None
        try:
            _, held = self.jobs.add("think" if think else "quick", text.strip())
        except gateway.GatewayError:
            return "I can't ask Claude right now: the privacy check isn't working, so nothing was sent."
        except ValueError:
            return "Sorry, I couldn't queue that for Claude."
        if held:
            return (f"That mentions {spoken_list(held)}, so I've held it. "
                    "Say send it anyway to send it, or cancel that.")
        return ("Okay, Claude will think it over" if think else "Okay, I've asked Claude") + ". I'll tell you when it answers."

    async def voice_latest(self, body):
        assert self.jobs is not None
        done = self.jobs.latest("done")
        newest = self.jobs.latest()
        before = ""
        if newest and (done is None or newest["id"] > done["id"]):
            before = {"held": "Your last question is waiting for you to say send it anyway. ",
                      "queued": "Claude hasn't started on your last question yet. ",
                      "running": "Claude is still working on your last question. ",
                      "failed": "Claude couldn't answer your last question. "}.get(newest["status"], "")
        if done is None:
            return before + ("" if before else "Claude hasn't answered anything yet.")
        answer = (done["say"] or done["result"] or "").strip()[:LONGEST]
        return before + ("Before that, Claude said: " if before else "") + answer

    async def voice_approve(self, body):
        assert self.jobs is not None
        try:
            self.jobs.approve(self.target_latest("held"))
        except (jobs.NotFound, jobs.Conflict):
            return "There's nothing waiting to be sent."
        return "Okay, I've sent it to Claude."

    async def voice_cancel(self, body):
        assert self.jobs is not None
        try:
            await self.jobs.cancel(self.target_latest("queued", "held", "running"))
        except (jobs.NotFound, jobs.Conflict):
            return "There's nothing for Claude to cancel."
        return "Okay, I've cancelled it."

    async def voice_updates(self, body):
        target = body.get("target")
        if not isinstance(target, str) or not target.strip():
            return "Where should Claude's updates go?"
        try:
            option = await self.choose(target.strip())
        except AnnounceError as err:
            if err.status == 404:
                return f"I don't know a speaker or room called {target.strip()}."
            return "Sorry, I couldn't change where Claude's updates go."
        if option == announce.FOLLOW_ME:
            return "Okay, Claude's updates will follow you."
        return f"Okay, Claude's updates will go to {option}."

    async def voice_follow(self, body):
        return await self.voice_updates({"target": announce.FOLLOW_ME})

    def target_latest(self, *statuses):
        """The id of the newest job with one of `statuses`. Raises jobs.NotFound if there's none."""
        assert self.jobs is not None
        job = self.jobs.latest(*statuses)
        if job is None:
            raise jobs.NotFound("no such job")
        return job["id"]

    async def keep_watching(self):
        """Follow Home Assistant for as long as the service runs. Reconnects after 5 s, backing off to a
        minute while it keeps failing. A problem is logged when it changes, not on every retry."""
        assert self.home is not None
        delay, last = 5, None
        while True:
            began = time.monotonic()
            reason = "the connection ended"
            try:
                await self.home.watch(self.ready, self.heard, frozenset([self.args.override_entity]), self.changed)
            except ha.HomeAssistantError as err:
                reason = str(err)
            was = self.ha_connected
            self.ha_connected = False
            if time.monotonic() - began > 60:
                delay = 5  # it was up a while, so this is a new problem
            if was or reason != last:
                log.warning("not following Home Assistant: %s; retrying", reason,
                            extra={"event": "ha_lost", "reason": reason})
            last = reason
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)

    async def announce_request(self, request):
        """Say something wherever you are, or on a named sink. For automations as well as the dispatcher."""
        try:
            body = json.loads(await request.read())
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return web.json_response({"error": "the request body must be a JSON object"}, status=400)
        message, sink, title = body.get("message"), body.get("sink"), body.get("title", "Claude")
        if not isinstance(message, str) or not message.strip():
            return web.json_response({"error": "'message' must be a non-empty string"}, status=400)
        if sink is not None and (not isinstance(sink, str) or not sink.strip()):
            return web.json_response({"error": "'sink' must be a non-empty string"}, status=400)
        if not isinstance(title, str):
            return web.json_response({"error": "'title' must be a string"}, status=400)
        try:
            choice = await self.speak(message.strip(), sink, title)
        except AnnounceError as err:
            return web.json_response({"error": str(err)}, status=err.status)
        return web.json_response({"sink": choice.sink.name, "reason": choice.reason})

    async def health(self, request):
        return web.json_response({"status": "ok", "version": VERSION, "started": self.started})

    async def metrics(self, request):
        """The queue's current state for Prometheus. What happened over time (jobs done, failed, how
        long they took) is in the logs, for Loki."""
        assert self.jobs is not None
        counts, oldest = self.jobs.snapshot()
        try:
            terms = self.ready_gateway().terms
            ready = 1
        except gateway.GatewayError:
            terms, ready = None, 0
        lines = [
            "# HELP dispatcher_info The running version.",
            "# TYPE dispatcher_info gauge",
            f'dispatcher_info{{version="{VERSION}"}} 1',
            "# HELP dispatcher_workers Jobs that can run at once (DISPATCH_CONCURRENCY).",
            "# TYPE dispatcher_workers gauge",
            f"dispatcher_workers {self.args.concurrency}",
            "# HELP dispatcher_jobs Jobs in the database, by status.",
            "# TYPE dispatcher_jobs gauge",
            *(f'dispatcher_jobs{{status="{s}"}} {n}' for s, n in counts.items()),
            "# HELP dispatcher_oldest_job_seconds How long the oldest queued job has waited, the oldest held job has waited for approval, and the oldest running job has run.",
            "# TYPE dispatcher_oldest_job_seconds gauge",
            *(f'dispatcher_oldest_job_seconds{{status="{s}"}} {age:.3f}' for s, age in oldest.items()),
            "# HELP dispatcher_gateway_ready 1 if the redaction gateway can run; at 0 nothing can be sent to Claude.",
            "# TYPE dispatcher_gateway_ready gauge",
            f"dispatcher_gateway_ready {ready}"
        ]
        if terms is not None:
            lines += [
                "# HELP dispatcher_terms Entries in the term list, by section; 'learned' counts identifiers from Home Assistant.",
                "# TYPE dispatcher_terms gauge",
                f'dispatcher_terms{{section="identifiers"}} {sum(len(names) for names in terms.identifiers.values())}',
                f'dispatcher_terms{{section="architecture"}} {len(terms.architecture)}',
                f'dispatcher_terms{{section="ignore"}} {len(terms.ignore)}',
                f'dispatcher_terms{{section="learned"}} {terms.learned}'
            ]
        ready = int(self.args.mode == "forward" and bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")))
        lines += [
            "# HELP dispatcher_claude_ready 1 if quick and think jobs can reach Claude: forward mode with a key. 0 in capture mode or without one.",
            "# TYPE dispatcher_claude_ready gauge",
            f"dispatcher_claude_ready {ready}"
        ]
        try:
            self.router.load()
            targets = 1
        except announce.TargetsError:
            targets = 0
        lines += [
            "# HELP dispatcher_ha_connected 1 while following Home Assistant over the websocket, which tracks the satellite last spoken to. 0 if disconnected or HA_URL and HA_TOKEN aren't set.",
            "# TYPE dispatcher_ha_connected gauge",
            f"dispatcher_ha_connected {int(self.ha_connected)}",
            "# HELP dispatcher_targets_ready 1 if targets.yaml can be read, so answers can be announced.",
            "# TYPE dispatcher_targets_ready gauge",
            f"dispatcher_targets_ready {targets}"
        ]
        if self.last_learned is not None:
            lines += [
                "# HELP dispatcher_learned_timestamp_seconds When names were last learned from Home Assistant (Unix time).",
                "# TYPE dispatcher_learned_timestamp_seconds gauge",
                f"dispatcher_learned_timestamp_seconds {self.last_learned:.0f}"
            ]
        return web.Response(text="\n".join(lines) + "\n", content_type="text/plain", charset="utf-8")

    async def add_job(self, request):
        """Queue a job and answer at once with its id; the result is fetched later."""
        try:
            body = json.loads(await request.read())
        except ValueError:
            return reject("the request body isn't JSON")
        if not isinstance(body, dict):
            return reject("the request body must be a JSON object")
        kind, text, thread = body.get("kind"), body.get("request"), body.get("thread")
        if not isinstance(kind, str) or not isinstance(text, str) or not text.strip():
            return reject("'kind' and 'request' must be non-empty strings")
        if thread is not None and (not isinstance(thread, int) or isinstance(thread, bool)):
            return reject("'thread' must be a job id")
        assert self.jobs is not None
        try:
            job_id, held = self.jobs.add(kind, text, thread)
        except ValueError as err:
            return reject(str(err))
        except gateway.GatewayError:
            return reject("the redaction gateway can't run, so nothing was queued; see the log", status=503)
        body = {"id": job_id, "status": "held" if held else "queued"}
        if held:
            body["held_for"] = held
        return web.json_response(body, status=202, headers={"Location": f"/jobs/{job_id}"})

    def target(self, request, *statuses):
        """The job a URL names: its id, or 'latest' for the newest with one of `statuses`."""
        assert self.jobs is not None
        name = request.match_info["id"]
        if name != "latest":
            return int(name)
        job = self.jobs.latest(*statuses)
        if job is None:
            raise jobs.NotFound(f"there's no {' or '.join(statuses)} job")
        return job["id"]

    async def approve_job(self, request):
        """Send one held job anyway. 'latest' approves the newest held job ("send it anyway")."""
        assert self.jobs is not None
        try:
            return web.json_response(self.jobs.approve(self.target(request, "held")))
        except jobs.NotFound as err:
            return web.json_response({"error": str(err)}, status=404)
        except jobs.Conflict as err:
            return web.json_response({"error": str(err)}, status=409)

    async def cancel_job(self, request):
        """Cancel one job. 'latest' cancels the newest job that hasn't finished ("cancel that")."""
        assert self.jobs is not None
        try:
            return web.json_response(await self.jobs.cancel(self.target(request, "queued", "held", "running")))
        except jobs.NotFound as err:
            return web.json_response({"error": str(err)}, status=404)
        except jobs.Conflict as err:
            return web.json_response({"error": str(err)}, status=409)

    async def get_job(self, request):
        assert self.jobs is not None
        job = self.jobs.get(int(request.match_info["id"]))
        if job is None:
            return web.json_response({"error": "no such job"}, status=404)
        return web.json_response(job)

    async def latest_job(self, request):
        """The newest job, or with ?status=done the newest finished one ("what did claude say")."""
        status = request.query.get("status")
        if status is not None and status not in jobs.STATUSES:
            return web.json_response({"error": f"status must be one of {', '.join(jobs.STATUSES)}"}, status=400)
        assert self.jobs is not None
        job = self.jobs.latest(*([status] if status else []))
        if job is None:
            return web.json_response({"error": "no jobs yet"}, status=404)
        return web.json_response(job)

    async def start(self, app):
        os.makedirs(self.args.data, exist_ok=True)
        log.info("data in %s", self.args.data)
        try:
            self.ready_gateway()
        except gateway.GatewayError:
            pass  # logged; the service still runs, and workers that send will refuse to
        args = self.args
        self.claude = claude.Claude(args.mode, os.path.join(args.data, "captures"))
        routes = [claude.Route("quick", args.quick_model, args.quick_effort, 16000, args.search_uses, False),
                  claude.Route("think", args.think_model, args.think_effort, 64000, args.search_uses, args.fallbacks)]
        if args.mode == "capture":
            log.warning("capture mode: Claude requests are saved to data/captures, not sent")
        elif not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
            log.warning("ANTHROPIC_API_KEY isn't set, so quick and think jobs will fail")
        for route in routes:
            log.info("%s: %s at %s effort, %s", route.name, route.model, route.effort,
                     f"up to {route.search_uses} web search(es)" if route.search_uses > 0 else "no web search")
        kinds = {"echo": jobs.echo(args.echo_seconds), "redact": self.sending(self.redacted),
                 **{route.name: self.asking(route) for route in routes}}
        self.jobs = jobs.Jobs(os.path.join(self.args.data, "jobs.db"), kinds, self.args.concurrency, self.finished)
        self.jobs.start()
        if not (self.args.ha_url and self.args.ha_token):
            log.info("not learning names from Home Assistant or announcing: HA_URL and HA_TOKEN aren't both set")
            return
        if self.args.learn_hours <= 0:
            log.info("not learning names from Home Assistant: DISPATCH_LEARN_HOURS is 0")
        else:
            self.learner = asyncio.create_task(self.keep_learning(), name="learner")
        try:
            self.router.load()
        except announce.TargetsError:
            pass  # logged; announcing fails until targets.yaml is fixed, and it's read again then
        self.home = ha.Client(self.args.ha_url, self.args.ha_token)
        self.watcher = asyncio.create_task(self.keep_watching(), name="watcher")

    async def stop(self, app):
        tasks = [t for t in (self.learner, self.watcher) if t]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.jobs:
            await self.jobs.stop()
        # After the workers, so no new announcement starts; one cut short isn't said again
        for task in list(self.speaking):
            task.cancel()
        await asyncio.gather(*self.speaking, return_exceptions=True)
        if self.home:
            await self.home.close()
        if self.claude:
            await self.claude.close()


def redact(args):
    """Show exactly what would be sent to Claude for some text, without sending or saving anything."""
    text = " ".join(args.text) if args.text else sys.stdin.read()
    try:
        out = gateway.Gateway(os.path.join(args.data, "private")).redact(text, save=False)
    except gateway.GatewayError as err:
        sys.exit(f"nothing would be sent: {err}")
    print("Would send:\n")
    print(out.text.rstrip("\n"))
    if out.replaced:
        print("\nReplaced:")
        width = max(map(len, out.replaced))
        for placeholder, original in out.replaced.items():
            print(f"  {placeholder.ljust(width)}  {original}")
    if out.architecture:
        print(f"\nHeld until approved, for mentioning: {', '.join(out.architecture)}")


def learn(args):
    """Read the home's names from Home Assistant now, and show what was found."""
    if not (args.ha_url and args.ha_token):
        sys.exit("set HA_URL and HA_TOKEN (in .env) to learn from Home Assistant")
    path = os.path.join(args.data, "private", "learned.json")
    try:
        found = ha.names(asyncio.run(ha.fetch(args.ha_url, args.ha_token)))
        old = {} if args.forget else gateway.read_learned(path)
    except (ha.HomeAssistantError, gateway.GatewayError) as err:
        sys.exit(str(err))
    added, missing = ha.changes(old, found)
    names = ha.union(old, found)
    for kind, values in names.items():
        print(f"{kind}: {len(values)}")
    print(f"\n{added} new, {missing} no longer in Home Assistant{'' if args.forget else ' (kept)'}")
    words = ha.single_words(names)
    if words:
        print(f"\nOne-word names, which may be too generic. Add any that are to 'ignore' in terms.yaml:\n")
        print("  " + ", ".join(words))
    if args.dry_run:
        print("\nDry run: nothing saved.")
    else:
        ha.save_learned(path, names)
        print(f"\nSaved to {path}.")


def main():
    env = os.environ.get
    # The project folder, above src/: data/ and a local logging.json live there
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    data = env("DISPATCH_DATA", os.path.join(root, "data"))

    ha_url, ha_token = env("HA_URL", ""), env("HA_TOKEN", "")

    if sys.argv[1:2] == ["learn"]:
        p = argparse.ArgumentParser(prog="dispatcher.py learn", description=learn.__doc__)
        p.add_argument("--data", default=data, help="where jobs and private files live")
        p.add_argument("--dry-run", action="store_true", help="show what would be learned without saving it")
        p.add_argument("--forget", action="store_true", help="drop names learned before that Home Assistant no longer has")
        args = p.parse_args(sys.argv[2:])
        args.ha_url, args.ha_token = ha_url, ha_token
        return learn(args)

    if sys.argv[1:2] == ["redact"]:
        p = argparse.ArgumentParser(prog="dispatcher.py redact", description=redact.__doc__)
        p.add_argument("text", nargs="*", help="the text to check (default: read from stdin)")
        p.add_argument("--data", default=data, help="where jobs and private files live")
        return redact(p.parse_args(sys.argv[2:]))

    p = argparse.ArgumentParser(description=(__doc__ or '').splitlines()[0],
                                epilog="'dispatcher.py redact TEXT' shows what would be sent; 'dispatcher.py learn' reads names from Home Assistant now")
    p.add_argument("--data", default=data, help="where jobs and private files live")
    p.add_argument("--host", default=env("DISPATCH_HOST", "0.0.0.0"))
    p.add_argument("--port", type=int, default=int(env("DISPATCH_PORT", "11437")))
    p.add_argument("--concurrency", type=int, default=int(env("DISPATCH_CONCURRENCY", "2")), help="jobs run at once")
    p.add_argument("--echo-seconds", type=float, default=float(env("DISPATCH_ECHO_SECONDS", "5")),
                   help="how long the test 'echo' kind waits")
    p.add_argument("--learn-hours", type=float, default=float(env("DISPATCH_LEARN_HOURS", "6")),
                   help="hours between reading names from Home Assistant, 0 for never")
    p.add_argument("--mode", choices=("forward", "capture"), default=env("DISPATCH_MODE", "forward"),
                   help="capture saves what would be sent to Claude, without sending it")
    efforts = ("low", "medium", "high", "xhigh", "max")
    p.add_argument("--quick-model", default=env("DISPATCH_QUICK_MODEL", "claude-haiku-5-5"))
    p.add_argument("--quick-effort", choices=efforts, default=env("DISPATCH_QUICK_EFFORT", "low"))
    p.add_argument("--think-model", default=env("DISPATCH_THINK_MODEL", "claude-opus-5-5"))
    p.add_argument("--think-effort", choices=efforts, default=env("DISPATCH_THINK_EFFORT", "high"))
    p.add_argument("--search-uses", type=int, default=int(env("DISPATCH_SEARCH_USES", "3")),
                   help="web searches per answer, 0 for none")
    p.add_argument("--override-entity", default=env("DISPATCH_OVERRIDE_ENTITY", "input_select.claude_updates_to"),
                   help="the input_select that sends spoken answers to one place; its options are filled from targets.yaml")
    p.add_argument("--no-fallbacks", dest="fallbacks", action="store_false",
                   default=env("DISPATCH_THINK_FALLBACKS", "on") not in ("", "0", "false", "no", "off"),
                   help="don't let a declined 'think' request be answered by another model")
    args = p.parse_args()
    args.ha_url, args.ha_token = ha_url, ha_token

    logsetup.setup("dispatcher", root)
    if args.concurrency < 1:
        sys.exit("DISPATCH_CONCURRENCY must be at least 1")

    dispatcher = Dispatcher(args)
    app = web.Application()
    app.router.add_get("/health", dispatcher.health)
    app.router.add_get("/metrics", dispatcher.metrics)
    app.router.add_post("/jobs", dispatcher.add_job)
    app.router.add_get("/jobs/latest", dispatcher.latest_job)
    app.router.add_get(r"/jobs/{id:\d+}", dispatcher.get_job)
    app.router.add_post(r"/jobs/{id:\d+|latest}/approve", dispatcher.approve_job)
    app.router.add_post(r"/jobs/{id:\d+|latest}/cancel", dispatcher.cancel_job)
    app.router.add_post("/announce", dispatcher.announce_request)
    app.router.add_post("/override", dispatcher.override)
    app.router.add_post("/voice", dispatcher.voice)
    app.on_startup.append(dispatcher.start)
    app.on_cleanup.append(dispatcher.stop)
    log.info("dispatcher %s listening on %s:%d", VERSION, args.host, args.port)
    web.run_app(app, host=args.host, port=args.port, print=None)


if __name__ == "__main__":
    main()