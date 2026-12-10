"""Says answers in the room you're in, and follows Home Assistant to know where that is.

announce.py decides where a message goes; this calls Home Assistant to say it there. It follows
Home Assistant over the websocket for the satellite last spoken to, each satellite's state and the
two dropdowns (where updates go, and the notes project new questions belong to), and speaks finished jobs: a quick voice question's straight after it was
acknowledged, anything else once it's done. Messages are never logged.
"""

import asyncio, json, logging, os, re, time
from datetime import datetime

from aiohttp import web

import announce, homeassistant, jobs, notes, talk

# Spoken when a job fails; the error itself is in the job, for reading
FAILED = "Sorry, I couldn't get an answer to that."

# A satellite in one of these states is busy with a command, so a follow-up waits for it to finish
BUSY = ("listening", "processing", "responding")

# The longest a follow-up waits for the satellite, in seconds, in case its state never comes back
QUIET_WAIT = 15

# The project dropdown's first option, which Home Assistant resets it to: each question's project is
# worked out from what it says. The other fixed option is for questions in no project
AUTOMATIC = "Automatic"
NO_PROJECT = "No project"

# How often the project folders are looked at again, in seconds, so a new one shows in the dropdown
PROJECTS_EVERY = 60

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


def same_name(text):
    """A name with case, spaces, "-" and "_" ignored, so "Home Lab" is "homelab"."""
    return re.sub(r"[\s_-]+", "", text).lower()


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
    def __init__(self, args, projects=lambda: []):
        """`projects` lists the notes projects, for the project dropdown; it may raise NotesError."""
        self.args = args
        self.projects = projects
        self.project_options: list[str] | None = None  # as last set in Home Assistant
        self.lister: asyncio.Task[None] | None = None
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
        self.talk: talk.Talk | None = None  # conversation mode, once Home Assistant is set
        self.local_only = False  # while the local only switch is on, nothing goes to Claude

    def start(self):
        """Load targets.yaml and follow Home Assistant, if HA_URL and HA_TOKEN are set."""
        if not (self.args.ha_url and self.args.ha_token):
            return
        try:
            self.router.load()
        except announce.TargetsError:
            pass  # logged; announcing fails until targets.yaml is fixed, and it's read again then
        self.home = homeassistant.Client(self.args.ha_url, self.args.ha_token)
        if self.args.url and self.args.talk_entity:
            self.talk = talk.Talk(self.home, self.args.talk_entity, self.args.url.rstrip("/") + talk.CLIP_PATH,
                                  self.args.talk_minutes, lambda: self.jobs.recall("last_satellite") if self.jobs else None,
                                  self.satellites.get)
        else:
            log.info("conversation mode is off: set DISPATCH_URL so satellites can reach the dispatcher")
        self.watcher = asyncio.create_task(self.keep_watching(), name="watcher")
        self.lister = asyncio.create_task(self.keep_listing_projects(), name="projects")

    async def stop_watching(self):
        tasks = [t for t in (self.watcher, self.lister) if t]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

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
        failed = None  # the sink that couldn't say it, when this is a fallback
        while True:
            domain, service, data = announce.call(choice.sink, message, self.router.targets.tts, title, chime)
            began = time.monotonic()
            try:
                await self.home.call(domain, service, data)
                break
            except homeassistant.HomeAssistantError as err:
                self.log_unsaid(str(err), choice)
                # A sink the router chose gets one more try elsewhere, so the answer isn't lost; one asked
                # for by name doesn't
                fallback = None
                if sink is None and choice.reason != "fallback":
                    assert self.jobs is not None
                    fallback = self.router.fallback(choice, self.jobs.recall("last_satellite"), datetime.now().time())
                if fallback is None:
                    raise AnnounceError(str(err), status=502) from None
                log.warning("falling back to %s, since %s couldn't say it", fallback.sink.name, choice.sink.name,
                            extra={"event": "announce_fallback", "sink": fallback.sink.name, "failed": choice.sink.name})
                failed, choice = choice.sink.name, fallback
        seconds = round(time.monotonic() - began, 3)
        log.info("announced on %s (%s) in %.1f s", choice.sink.name,
                 f"fell back from {failed}" if failed else choice.reason, seconds,
                 extra={"event": "announced", "sink": choice.sink.name, "sink_kind": choice.sink.kind,
                        "reason": choice.reason, "seconds": seconds, "chars": len(message),
                        **({"fell_back_from": failed} if failed else {})})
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
        an answer doesn't cut off its reply. Returns the seconds waited."""
        assert self.jobs is not None
        satellite = self.jobs.recall("last_satellite")
        loop = asyncio.get_running_loop()
        began = loop.time()
        while self.satellites.get(satellite or "") in BUSY:
            left = began + QUIET_WAIT - loop.time()
            if left <= 0:
                log.warning("%s was still %s after %d s, so the answer goes ahead", satellite,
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
        """Speak a finished job: its SAY: line (or result), or that it failed. Like a follow-up, it waits
        for the satellite last spoken to to finish what it's saying first, so it doesn't cut it off."""
        await self.until_quiet()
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
        """Fill both dropdowns: where updates go, from targets.yaml, and the notes project."""
        try:
            self.router.load()
        except announce.TargetsError:
            pass  # logged by the router
        else:
            await self.fill(self.args.override_entity, self.router.options(), "override", announce.FOLLOW_ME,
                            "updates go to", "override_restored")
        await self.set_project_options()

    async def set_project_options(self):
        """Fill the project dropdown with Automatic, No project and every project in the notes repo."""
        try:
            options = [AUTOMATIC, NO_PROJECT, *self.projects()]
        except notes.NotesError as err:
            log.warning("couldn't list the notes projects: %s", err, extra={"event": "notes_error", "reason": str(err)})
            return
        # Noted even if it fails, so a missing dropdown isn't retried and logged every minute; it's
        # tried again when Home Assistant restarts
        self.project_options = options
        await self.fill(self.args.project_entity, options, "project", AUTOMATIC, "the project is", "project_restored")

    async def fill(self, entity, options, key, first, saying, restored_event):
        """Set an input_select's options, then put back the choice remembered under `key`: Home
        Assistant resets a YAML select to its first option when it restarts. Returns whether it worked."""
        assert self.home is not None and self.jobs is not None
        try:
            # Home Assistant accepts set_options for a select that doesn't exist, and does nothing
            if await self.home.state(entity) is None:
                raise homeassistant.HomeAssistantError(f"{entity} doesn't exist; copy the package to Home Assistant")
            await self.home.call("input_select", "set_options", {"entity_id": entity, "options": options})
            remembered = self.jobs.recall(key)
            if remembered in options and remembered != first and await self.home.state(entity) == first:
                await self.home.call("input_select", "select_option", {"entity_id": entity, "option": remembered})
                log.info("put back %s: %s %s", entity, saying, remembered,
                         extra={"event": restored_event, "option": remembered})
        except homeassistant.HomeAssistantError as err:
            log.warning("couldn't set the options of %s: %s", entity, err,
                        extra={"event": "options_failed", "entity": entity, "reason": str(err)})
            return False
        log.info("set %d option(s) on %s", len(options), entity,
                 extra={"event": "options_set", "entity": entity, "options": len(options)})
        return True

    async def keep_listing_projects(self):
        """Every PROJECTS_EVERY seconds, update the project dropdown if a project was added or removed."""
        while True:
            await asyncio.sleep(PROJECTS_EVERY)
            try:
                options = [AUTOMATIC, NO_PROJECT, *self.projects()]
            except notes.NotesError:
                continue  # logged when the options are next set
            if self.ha_connected and options != self.project_options:
                await self.set_project_options()

    def project_choice(self):
        """What the project dropdown is set to: a project, AUTOMATIC (the default) or NO_PROJECT."""
        assert self.jobs is not None
        return self.jobs.recall("project") or AUTOMATIC

    async def choose_project(self, target):
        """Set the project dropdown from a spoken name, matched loosely: case, spaces, "-", "_", a
        leading "the" and a trailing "project" don't matter. Returns the option chosen. Raises
        AnnounceError if nothing matches (404) or it can't be set."""
        if self.home is None:
            raise AnnounceError("set HA_URL and HA_TOKEN to change the project")
        try:
            projects = self.projects()
        except notes.NotesError as err:
            raise AnnounceError(str(err)) from None
        spoken = re.sub(r"^\s*the\s+", "", target, flags=re.IGNORECASE)
        heard = {same_name(spoken), same_name(re.sub(r"\s+project\s*$", "", spoken, flags=re.IGNORECASE))}
        option = next((o for o in [AUTOMATIC, NO_PROJECT, *projects] if same_name(o) in heard), None)
        if option is None:
            # Whatever was heard, so it isn't logged
            log.info("no project matches the one asked for", extra={"event": "unknown_project"})
            raise AnnounceError("that isn't a project in the notes repo", status=404)
        try:
            await self.home.call("input_select", "select_option", {"entity_id": self.args.project_entity, "option": option})
        except homeassistant.HomeAssistantError as err:
            log.warning("couldn't set the project: %s", err, extra={"event": "project_failed", "reason": str(err)})
            raise AnnounceError(str(err), status=502) from None
        self.changed(self.args.project_entity, option)
        return option

    def converse(self, message, prompt):
        """Have the satellite last spoken to say `message` and listen for the answer, without the wake
        word, once it's finished what it's saying. `prompt` tells the language model what the answer is
        for, if it gets it. Returns False if there's no satellite to do it, so nothing was started."""
        assert self.jobs is not None
        satellite = self.jobs.recall("last_satellite")
        if self.home is None or not self.ha_connected or not satellite:
            return False
        task = asyncio.create_task(self.start_conversation(satellite, message, prompt), name="conversation")
        self.speaking.add(task)
        task.add_done_callback(self.speaking.discard)
        return True

    async def start_conversation(self, satellite, message, prompt):
        assert self.home is not None
        await self.until_quiet()
        try:
            await self.home.call("assist_satellite", "start_conversation", {
                "entity_id": satellite, "start_message": message, "preannounce": False, "extra_system_prompt": prompt})
        except homeassistant.HomeAssistantError as err:
            log.error("couldn't ask on %s: %s", satellite, err,
                      extra={"event": "conversation_failed", "satellite": satellite, "reason": str(err)})
            return
        log.info("asked on %s and listened", satellite, extra={"event": "conversation", "satellite": satellite})

    async def ready(self):
        """Home Assistant is connected and has finished starting."""
        if not self.ha_connected:
            log.info("following Home Assistant", extra={"event": "ha_connected"})
        self.ha_connected = True
        await self.set_options()
        await self.read_local_only()

    async def read_local_only(self):
        """Read the local only switch, which changes are followed from then on. Unreadable, it's left as it was."""
        if not self.args.local_entity or self.home is None:
            return
        try:
            state = await self.home.state(self.args.local_entity)
        except homeassistant.HomeAssistantError as err:
            log.warning("couldn't read %s: %s", self.args.local_entity, err,
                        extra={"event": "local_unknown", "reason": str(err)})
            return
        self.set_local_only(state == "on")

    def set_local_only(self, on):
        if on != self.local_only:
            log.info("local only %s: questions %s", "on" if on else "off",
                     "aren't sent to Claude" if on else "go to Claude again", extra={"event": "local_only", "on": on})
        self.local_only = on

    def heard(self, satellite):
        """A satellite started processing a command, so you're near it."""
        assert self.jobs is not None
        if self.jobs.recall("last_satellite") != satellite:
            log.info("last spoken to %s", satellite, extra={"event": "heard", "satellite": satellite})
        else:
            log.debug("last spoken to %s again", satellite)
        self.jobs.remember("last_satellite", satellite)
        if self.talk:
            self.talk.heard(satellite)

    def changed(self, entity, state):
        """A watched entity changed: the override or the project, set by voice or in Home Assistant,
        conversation mode's or local only's switch, or a satellite."""
        assert self.jobs is not None
        if entity.startswith("assist_satellite."):
            self.satellites[entity] = state
            self.satellite_moved.set()
            if self.talk:
                self.talk.changed(entity, state)
            return
        if self.talk and entity == self.talk.entity:
            self.talk.changed(entity, state)
            return
        if self.args.local_entity and entity == self.args.local_entity:
            self.set_local_only(state == "on")  # unavailable counts as off, so Claude isn't lost with the switch
            return
        if state in ("unknown", "unavailable"):
            return
        if entity == self.args.project_entity:
            if self.jobs.recall("project") != state:
                log.info("new questions now go in %s", state, extra={"event": "project", "option": state})
            self.jobs.remember("project", state)
            return
        if entity != self.args.override_entity:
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
                await self.home.watch(self.ready, self.heard, frozenset([self.args.override_entity, self.args.project_entity,
                                                                          *([self.talk.entity] if self.talk else []),
                                                                          *([self.args.local_entity] if self.args.local_entity else [])]),
                                      self.changed)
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