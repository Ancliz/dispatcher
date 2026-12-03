"""Says answers in the room you're in, and follows Home Assistant to know where that is.

announce.py decides where a message goes; this calls Home Assistant to say it there. It follows
Home Assistant over the websocket for the satellite last spoken to, each satellite's state and the
override dropdown, and speaks finished jobs: a quick voice question's straight after it was
acknowledged, anything else once it's done. Messages are never logged.
"""

import asyncio, json, logging, os, time
from datetime import datetime

from aiohttp import web

import announce, homeassistant, jobs

# Spoken when a job fails; the error itself is in the job, for reading
FAILED = "Sorry, I couldn't get an answer to that."

# A satellite in one of these states is busy with a command, so a follow-up waits for it to finish
BUSY = ("listening", "processing", "responding")

# The longest a follow-up waits for the satellite, in seconds, in case its state never comes back
QUIET_WAIT = 15

# Longer than any SAY: line; a cap so a long result (from echo, say) isn't read out for minutes
LONGEST = 1000

log = logging.getLogger("dispatcher")


async def json_body(request):
    """The request's JSON object, or None if it isn't one."""
    try:
        body = json.loads(await request.read())
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def spoken(job):
    """What to say for a finished job: its SAY: line (or result), or that it failed."""
    if job["status"] == "done":
        return (job["say"] or job["result"] or "").strip()[:LONGEST] or "Done."
    return FAILED


class AnnounceError(Exception):
    """Nothing was said. `status` is the HTTP status that fits."""
    def __init__(self, reason: str, status: int = 503):
        super().__init__(reason)
        self.status = status


class Announcer:
    def __init__(self, args):
        self.args = args
        self.jobs: jobs.Jobs | None = None  # set once the job store exists
        self.router = announce.Router(os.path.join(args.data, "targets.yaml"))
        self.home: homeassistant.Client | None = None
        self.watcher: asyncio.Task[None] | None = None
        self.ha_connected = False
        self.speaking: set[asyncio.Task[None]] = set()
        self.asked_by_voice: dict[int, float] = {}  # quick job id -> when it was acknowledged (monotonic)
        self.followed: set[int] = set()  # jobs whose spoken line followed the acknowledgement, so not announced again
        self.satellites: dict[str, str] = {}  # assist satellite -> its state
        self.satellite_moved = asyncio.Event()

    def start(self):
        """Load targets.yaml and follow Home Assistant, if HA_URL and HA_TOKEN are set."""
        if not (self.args.ha_url and self.args.ha_token):
            return
        try:
            self.router.load()
        except announce.TargetsError:
            pass  # logged; announcing fails until targets.yaml is fixed, and it's read again then
        self.home = homeassistant.Client(self.args.ha_url, self.args.ha_token)
        self.watcher = asyncio.create_task(self.keep_watching(), name="watcher")

    async def stop_watching(self):
        if self.watcher:
            self.watcher.cancel()
            await asyncio.gather(self.watcher, return_exceptions=True)

    async def stop(self):
        """Cut short anything still being said, and close the connection. Called after the workers
        have stopped, so no new announcement starts; one cut short isn't said again."""
        for task in list(self.speaking):
            task.cancel()
        await asyncio.gather(*self.speaking, return_exceptions=True)
        if self.home:
            await self.home.close()

    def expect(self, job_id):
        """A quick question was just acknowledged by voice, so its answer follows straight away."""
        self.asked_by_voice[job_id] = time.monotonic()

    async def speak(self, message, sink=None, title="Claude", chime=True):
        """Say `message` where the router chooses, or on `sink` (a sink, alias or area) if given; on a
        satellite, after its chime unless `chime` is false. Returns the Choice. Raises AnnounceError if
        nothing was said. The message is never logged."""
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
            except homeassistant.HomeAssistantError as err:
                self.log_unsaid(str(err))
                raise AnnounceError(str(err), status=502) from None
            choice = self.router.resolve(override, self.jobs.recall("last_satellite"), datetime.now().time())
        domain, service, data = announce.call(choice.sink, message, self.router.targets.tts, title, chime)
        began = time.monotonic()
        try:
            await self.home.call(domain, service, data)
        except homeassistant.HomeAssistantError as err:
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

    def follow_up(self, job_id, message):
        """Say a quick voice question's answer straight after the acknowledgement, without the chime.
        Returns whether the job was asked by voice, so this is its announcement."""
        asked = self.asked_by_voice.pop(job_id, None)
        if asked is None:
            return False
        self.followed.add(job_id)
        task = asyncio.create_task(self.announce_follow_up(job_id, message, asked), name=f"follow-up-{job_id}")
        self.speaking.add(task)
        task.add_done_callback(self.speaking.discard)
        return True

    async def until_quiet(self):
        """Wait, up to QUIET_WAIT seconds, for the satellite last spoken to to finish what it's doing, so
        a follow-up doesn't cut off its reply. Returns the seconds waited."""
        assert self.jobs is not None
        satellite = self.jobs.recall("last_satellite")
        loop = asyncio.get_running_loop()
        began = loop.time()
        while self.satellites.get(satellite or "") in BUSY:
            left = began + QUIET_WAIT - loop.time()
            if left <= 0:
                log.warning("%s was still %s after %d s, so the follow-up goes ahead", satellite,
                            self.satellites.get(satellite or ""), QUIET_WAIT,
                            extra={"event": "satellite_busy", "satellite": satellite})
                break
            self.satellite_moved.clear()
            try:
                await asyncio.wait_for(self.satellite_moved.wait(), left)
            except TimeoutError:
                pass
        return round(loop.time() - began, 3)

    async def announce_follow_up(self, job_id, message, asked):
        waited = await self.until_quiet()
        # Until it was asked for; speak() returns once a satellite has finished saying it
        seconds = round(time.monotonic() - asked, 3)
        try:
            choice = await self.speak(message, chime=False)
        except AnnounceError as err:
            if self.home is None or err.status == 503:
                log.debug("job %d wasn't followed up: %s", job_id, err)
            return
        log.info("followed up job %d %.1f s after saying it's on it", job_id, seconds,
                 extra={"event": "followed_up", "job": job_id, "seconds": seconds, "waited": waited,
                        "sink": choice.sink.name})
        assert self.jobs is not None
        self.jobs.announced(job_id, choice.sink.name)

    async def announce_job(self, job):
        """Speak a finished job: its SAY: line (or result), or that it failed."""
        try:
            choice = await self.speak(spoken(job))
        except AnnounceError as err:
            if self.home is None or err.status == 503:
                # Logged once by the router, or announcing isn't set up; not an error for every job
                log.debug("job %d wasn't announced: %s", job["id"], err)
            return
        assert self.jobs is not None
        self.jobs.announced(job["id"], choice.sink.name)

    def finished(self, job):
        """Called by the job store as each announced kind of job ends done or failed. A quick voice
        question whose spoken line has already followed the acknowledgement isn't announced again; one
        that never had a spoken line (it failed, say) follows up now."""
        if job["id"] in self.followed:
            self.followed.discard(job["id"])
            return
        if self.follow_up(job["id"], spoken(job)):
            return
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
        except homeassistant.HomeAssistantError as err:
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
        """A watched entity changed: the override, set by voice or in Home Assistant, or a satellite."""
        assert self.jobs is not None
        if entity.startswith("assist_satellite."):
            self.satellites[entity] = state
            self.satellite_moved.set()
            return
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
        except homeassistant.HomeAssistantError as err:
            log.warning("couldn't set the override: %s", err, extra={"event": "override_failed", "reason": str(err)})
            raise AnnounceError(str(err), status=502) from None
        self.changed(self.args.override_entity, option)
        return option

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
            except homeassistant.HomeAssistantError as err:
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

    async def override(self, request):
        """POST /override: send updates to one place, or back to wherever you are: {"target": "the
        lounge"} or {"target": "Follow me"}. The answer says which option was chosen."""
        body = await json_body(request)
        target = body.get("target") if body else None
        if not isinstance(target, str) or not target.strip():
            return web.json_response({"error": "'target' must be a non-empty string"}, status=400)
        try:
            option = await self.choose(target.strip())
        except AnnounceError as err:
            return web.json_response({"error": str(err)}, status=err.status)
        return web.json_response({"option": option, "follow": option == announce.FOLLOW_ME})

    async def announce_request(self, request):
        """POST /announce: say something wherever you are, or on a named sink. For automations as well
        as the dispatcher."""
        body = await json_body(request)
        if body is None:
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