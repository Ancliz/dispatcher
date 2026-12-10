"""Hands heavy questions from the house assistant to Claude, and brings the answers back to the room you're in.

The local assistant stays quick and private; this service takes the slow work off its hands. Each job
is queued, stripped of anything that identifies the home, sent to a worker, and announced when done.
This file has the HTTP API, the job kinds, learning names and the command line; announcer.py says the
answers, voice.py has the voice commands and notes.py reads the notes repo.
"""

import argparse, asyncio, json, logging, os, re, subprocess, sys, time
from datetime import datetime

from aiohttp import web

import announce, announcer, claude, gateway, homeassistant, jobs, logsetup, notes, talk, voice

VERSION = "0.1.3"

log = logging.getLogger("dispatcher")

# A follow-up gets this many of its thread's last exchanges in full, and the questions and spoken
# lines of up to SUMMED_TURNS before them
THREAD_TURNS = 2
SUMMED_TURNS = 10

# Words that carry on from the last question, so it goes in the same project
CONTINUING = re.compile(r"\b(continue|carry on|keep going|keep working|next step|pick up|where were we|"
                        r"where we left off|resume|follow up|more on)\b", re.IGNORECASE)

# How long a question can carry on in the last one's project, in hours
CONTINUE_HOURS = 6

# Joins a brief's two parts for one redaction pass. NULs are taken out of the parts first, so it can
# only be the separator, and no gateway pattern matches it
BRIEF_SEPARATOR = "\n\x00\n"


def reject(reason, status=400):
    """Refuse a job. The reason is logged, but never the request text, which isn't redacted yet."""
    log.info("rejected a job: %s", reason, extra={"event": "rejected", "reason": reason})
    return web.json_response({"error": reason}, status=status)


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
        self.notes = notes.Notes(args.notes, os.path.join(args.data, "notes.db"))
        self.announcer = announcer.Announcer(args, self.notes.projects)
        self.voice = voice.Voice(self.announcer, self.project_for, self.create_project)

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
                job_id = jobs.current_job.get()
                given = self.brief(job_id, out.text, gw)
                history, earlier = self.thread(job_id)
                answer = await self.claude.ask(route, claude.dated(given.text, datetime.now()), background=given.background,
                                               history=history, earlier=earlier,
                                               on_say=lambda say: self.announcer.follow_up(job_id, gw.restore(say)))
            except (gateway.GatewayError, claude.ClaudeError) as err:
                raise jobs.JobError(str(err)) from None
            full = gw.restore(answer.text)
            proposed = self.remember(job_id, answer.memory, gw) if answer.memory else None
            if proposed:
                full += f"\n\n*(Proposed as decision {proposed}, for review.)*"
            if self.args.conversations:
                self.log_exchange(job_id, out.text, answer, proposed, gw)
            # Kept redacted, so a follow-up sends exactly these again
            reply = f"SAY: {answer.say}\n\n{answer.text}"
            return jobs.Outcome(full, gw.restore(answer.say), sent=out.text, reply=reply)
        return self.sending(run, announce=True)

    def log_exchange(self, job_id, question, answer, proposed, gw):
        """Add the question and Claude's answer to the day's conversation log in the notes repo. Both
        are already redacted; they're redacted once more in case a name slipped in. A problem is
        logged, and the answer still stands."""
        assert self.jobs is not None
        job = self.jobs.get(job_id)
        if job is None:
            return
        try:
            out = gw.redact(BRIEF_SEPARATOR.join(part.replace("\x00", "") for part in (question, answer.say, answer.text)))
            question, say, text = out.text.split(BRIEF_SEPARATOR)
            self.notes.write_exchange(datetime.now(), job["thread"], job["project"], question, say, text,
                                     proposed.split("/", 1)[1] if proposed else None)
        except (notes.NotesError, gateway.GatewayError) as err:
            log.warning("couldn't log job %d's exchange: %s", job_id, err,
                        extra={"event": "conversation_log_failed", "job": job_id, "reason": str(err)})

    def thread(self, job_id):
        """The job's thread so far, for a follow-up: the last THREAD_TURNS exchanges in full, as Claude
        saw them, and a summary of the ones before, from their questions and spoken lines. Both are
        redacted, as they were stored."""
        assert self.jobs is not None
        before = self.jobs.earlier(job_id)
        if not before:
            return [], None
        recent, older = before[-THREAD_TURNS:], before[:-THREAD_TURNS][-SUMMED_TURNS:]
        history = [claude.Turn(job["sent"], job["reply"]) for job in recent]
        earlier = None
        if older:
            lines = [f"- Asked: {job['sent']}\n  Answered: {claude.split_say(job['reply'])[0]}" for job in older]
            earlier = "Earlier in this conversation, in short:\n\n" + "\n".join(lines)
        log.info("job %d follows up %d earlier question(s), %d in full", job_id, len(recent) + len(older), len(recent),
                 extra={"event": "threaded", "job": job_id, "turns": len(recent), "summed": len(older)})
        return history, earlier

    def remember(self, job_id, memory, gw):
        """Write the decision Claude proposed to its question's project, for review. Returns where it
        went, as project/file, or None. It's written as Claude wrote it, with placeholders, since notes
        hold only redacted text; it's redacted once more in case a name slipped in. A problem is logged,
        and the answer still stands."""
        assert self.jobs is not None
        job = self.jobs.get(job_id)
        project = job["project"] if job else None
        if not project:
            log.info("job %d proposed a decision but has no project, so it wasn't kept", job_id,
                     extra={"event": "memory_dropped", "job": job_id})
            return None
        try:
            out = gw.redact(BRIEF_SEPARATOR.join(part.replace("\x00", "") for part in (memory.title, memory.body)))
            title, body = out.text.split(BRIEF_SEPARATOR)
            name = self.notes.write_decision(project, title, body, memory.supersedes, f"job {job_id}",
                                             datetime.now().date())
        except (notes.NotesError, gateway.GatewayError) as err:
            log.warning("couldn't keep job %d's proposed decision: %s", job_id, err,
                        extra={"event": "memory_failed", "job": job_id, "reason": str(err)})
            return None
        return f"{project}/{name}"

    async def create_project(self, name):
        """Make a notes project called `name`, as said, and put new questions in it. Returns
        (outcome, folder): made, exists, named (it has a real name in it, which can't go in the notes),
        unnamed (no letters or digits) or failed, and the project's folder where there is one."""
        try:
            if self.ready_gateway().redact(name, save=False).replaced:
                log.info("not making a project with a real name in it", extra={"event": "project_named"})
                return "named", None
            folder, made = self.notes.create_project(name)
        except gateway.GatewayError:
            return "failed", None
        except notes.NotesError as err:
            if notes.project_folder(name) is None:
                return "unnamed", None
            log.warning("couldn't make a project: %s", err, extra={"event": "project_failed", "reason": str(err)})
            return "failed", None
        await self.announcer.set_project_options()
        try:
            await self.announcer.choose_project(folder)
        except announcer.AnnounceError as err:
            log.warning("made the project %s but couldn't switch to it: %s", folder, err,
                        extra={"event": "project_not_chosen", "project": folder, "reason": str(err)})
        return ("made" if made else "exists"), folder

    def project_for(self, text):
        """Which project a new question goes in, as a notes.Inference: the one chosen in the dropdown,
        or with Automatic, the one it names or whose notes it shares most with, or the last question's
        if it carries on from it. No project if it's unclear or No project is chosen, and candidates to
        ask about if it's ambiguous. Never raises: a question can always go without a project."""
        choice = self.announcer.project_choice()
        try:
            projects = self.notes.projects()
            if choice in projects:
                return notes.Inference(choice, "chosen")
            if choice != announcer.AUTOMATIC or not projects:
                return notes.Inference(None, "none chosen")
            # The notes are redacted, so the question is too (a dry run) for placeholders to match
            found = self.notes.infer(self.ready_gateway().redact(text, save=False).text)
            if found.why == "unclear" and CONTINUING.search(text):
                found = self.continued(projects) or found
        except (notes.NotesError, gateway.GatewayError) as err:
            log.warning("couldn't work out a question's project: %s", err, extra={"event": "notes_error", "reason": str(err)})
            return notes.Inference(None, "unreadable")
        if found.project or found.candidates:
            log.info("the question seems to be about %s (%s)", found.project or " or ".join(found.candidates), found.why,
                     extra={"event": "project_inferred", "project": found.project, "why": found.why,
                            "candidates": len(found.candidates)})
        return found

    def continued(self, projects):
        """The last question's project, if it had one and was asked within CONTINUE_HOURS."""
        assert self.jobs is not None
        row = self.jobs.db.execute("SELECT project, created FROM jobs WHERE project IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
        if row is None or row["project"] not in projects:
            return None
        age = datetime.now().astimezone() - datetime.fromisoformat(row["created"])
        return notes.Inference(row["project"], "continued") if age.total_seconds() < CONTINUE_HOURS * 3600 else None

    def brief(self, job_id, question, gw):
        """The job's question with its project's background, if it has a project. `question` is already
        redacted. The notes should be too, but they're redacted again: an edit that hasn't been
        committed hasn't been through the hook. Architecture terms in them don't hold the job, since
        you wrote them. A problem with the notes is logged, and the question goes without them."""
        assert self.jobs is not None
        job = self.jobs.get(job_id)
        project = job["project"] if job else None
        if not project:
            return notes.brief("", "", [], question)
        try:
            state = self.notes.state(project)
            hits = self.notes.search(project, question)
        except notes.NotesError as err:
            log.warning("job %d goes without its notes: %s", job_id, err,
                        extra={"event": "notes_error", "job": job_id, "reason": str(err)})
            return notes.brief("", "", [], question)
        if len(state) > self.args.state_budget:
            log.warning("%s/state.md is %d characters, over its budget of %d; trim it, since it goes with "
                        "every question in the project", project, len(state), self.args.state_budget,
                        extra={"event": "state_over_budget", "project": project, "chars": len(state),
                               "budget": self.args.state_budget})
        given = notes.brief(project, state, hits, question)
        # One pass over both parts, so it's one redaction in the log; the separator can't be in a note
        parts = [(part or "").replace("\x00", "") for part in (given.background, given.text)]
        out = gw.redact(BRIEF_SEPARATOR.join(parts))
        background, text = out.text.split(BRIEF_SEPARATOR)
        if out.replaced:
            # The question was redacted already, so anything replaced now came from the notes
            log.warning("%s's notes had %d real name(s) in them, replaced before sending; run 'notes check'",
                        project, len(out.replaced), extra={"event": "notes_unredacted", "project": project,
                                                           "count": len(out.replaced)})
        log.info("briefed job %d from %s: %d characters of state, %d decision(s)", job_id, project, len(state),
                 given.decisions, extra={"event": "briefed", "job": job_id, "project": project,
                                         "state_chars": len(state), "decisions": given.decisions})
        return notes.Brief(background or None, text, given.decisions)

    async def learn(self):
        """Read the home's names from Home Assistant and add them to learned.json."""
        path = os.path.join(self.args.data, "private", "learned.json")
        found = homeassistant.names(await homeassistant.fetch(self.args.ha_url, self.args.ha_token))
        try:
            old = gateway.read_learned(path)
        except gateway.GatewayError as err:
            log.warning("starting learned.json afresh: %s", err, extra={"event": "learn_reset"})
            old = {}
        added, missing = homeassistant.changes(old, found)
        names = homeassistant.union(old, found)
        if added or not os.path.exists(path):
            homeassistant.save_learned(path, names)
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
            except homeassistant.HomeAssistantError as err:
                log.warning("cannot learn names from Home Assistant: %s", err, extra={"event": "learn_failed", "reason": str(err)})
                delay = min(300, self.args.learn_hours * 3600)
            except OSError as err:
                log.error("cannot save learned names: %s", err, extra={"event": "learn_failed", "reason": str(err)})
                delay = min(300, self.args.learn_hours * 3600)
            await asyncio.sleep(delay)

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
            self.announcer.router.load()
            targets = 1
        except announce.TargetsError:
            targets = 0
        lines += [
            "# HELP dispatcher_ha_connected 1 while following Home Assistant over the websocket, which tracks the satellite last spoken to. 0 if disconnected or HA_URL and HA_TOKEN aren't set.",
            "# TYPE dispatcher_ha_connected gauge",
            f"dispatcher_ha_connected {int(self.announcer.ha_connected)}",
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
        kind, text, thread, project = body.get("kind"), body.get("request"), body.get("thread"), body.get("project")
        if not isinstance(kind, str) or not isinstance(text, str) or not text.strip():
            return reject("'kind' and 'request' must be non-empty strings")
        if thread is not None and (not isinstance(thread, int) or isinstance(thread, bool)):
            return reject("'thread' must be a job id")
        if project is not None:
            try:
                if not isinstance(project, str):
                    raise notes.NotesError("'project' must be a string")
                self.notes.check_project(project)
            except notes.NotesError as err:
                return reject(str(err))
        assert self.jobs is not None
        try:
            job_id, held = self.jobs.add(kind, text, thread, project)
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
        self.jobs = jobs.Jobs(os.path.join(self.args.data, "jobs.db"), kinds, self.args.concurrency,
                              self.announcer.finished)
        self.announcer.jobs = self.voice.jobs = self.jobs
        self.jobs.start()
        if not (self.args.ha_url and self.args.ha_token):
            log.info("not learning names from Home Assistant or announcing: HA_URL and HA_TOKEN aren't both set")
            return
        if self.args.learn_hours <= 0:
            log.info("not learning names from Home Assistant: DISPATCH_LEARN_HOURS is 0")
        else:
            self.learner = asyncio.create_task(self.keep_learning(), name="learner")
        self.announcer.start()

    async def stop(self, app):
        if self.learner:
            self.learner.cancel()
            await asyncio.gather(self.learner, return_exceptions=True)
        await self.announcer.stop_watching()
        if self.jobs:
            await self.jobs.stop()
        await self.announcer.stop()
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
        found = homeassistant.names(asyncio.run(homeassistant.fetch(args.ha_url, args.ha_token)))
        old = {} if args.forget else gateway.read_learned(path)
    except (homeassistant.HomeAssistantError, gateway.GatewayError) as err:
        sys.exit(str(err))
    added, missing = homeassistant.changes(old, found)
    names = homeassistant.union(old, found)
    for kind, values in names.items():
        print(f"{kind}: {len(values)}")
    print(f"\n{added} new, {missing} no longer in Home Assistant{'' if args.forget else ' (kept)'}")
    words = homeassistant.single_words(names)
    if words:
        print(f"\nOne-word names, which may be too generic. Add any that are to 'ignore' in terms.yaml:\n")
        print("  " + ", ".join(words))
    if args.dry_run:
        print("\nDry run: nothing saved.")
    else:
        homeassistant.save_learned(path, names)
        print(f"\nSaved to {path}.")


def notes_init(args):
    """Make a notes repo: git, the folders, a README, a .gitignore and the pre-commit hook. Commits nothing."""
    dispatcher = os.path.abspath(__file__)
    try:
        made = notes.init(args.notes, sys.executable, dispatcher)
    except (OSError, subprocess.CalledProcessError) as err:
        sys.exit(f"couldn't set up {args.notes}: {err}")
    print(f"{args.notes}: made {', '.join(made)}.")


def notes_check(args):
    """Refuse notes with real names in them, and warn about architecture terms. The pre-commit hook runs
    this with --staged. Exits 1 if any file has a real name."""
    try:
        files = notes.staged_notes(os.getcwd()) if args.staged else [(path, open(path, encoding="utf-8").read()) for path in args.files]
        findings = notes.check(gateway.Gateway(os.path.join(args.data, "private")), files)
    except (OSError, UnicodeDecodeError, subprocess.CalledProcessError) as err:
        sys.exit(f"couldn't check the notes: {err}")
    except gateway.GatewayError as err:
        sys.exit(f"the privacy check can't run, so nothing is allowed: {err}")
    refused = False
    for found in findings:
        for placeholder, name in found.identifiers.items():
            print(f"{found.path}: real name {name!r}; write {placeholder} instead", file=sys.stderr)
            refused = True
        if found.architecture:
            print(f"{found.path}: mentions {', '.join(found.architecture)} (allowed, but it's architecture)", file=sys.stderr)
    if refused:
        sys.exit("Notes hold only redacted text, so nothing was committed. 'dispatcher.py notes redact FILE' "
                 "puts the placeholders in for you.")


def notes_redact(args):
    """Replace the real names in notes with placeholders, in place, saving the placeholders so
    'restore' can put the names back. Architecture terms are left, and listed."""
    gw = gateway.Gateway(os.path.join(args.data, "private"))
    for path in args.files:
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read()
            out = gw.redact(text)
            if out.replaced:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(out.text)
        except (OSError, UnicodeDecodeError) as err:
            sys.exit(f"couldn't redact {path}: {err}")
        except gateway.GatewayError as err:
            sys.exit(f"the privacy check can't run, so {path} is unchanged: {err}")
        print(f"{path}: replaced {len(out.replaced)} name(s)"
              + (f"; mentions {', '.join(out.architecture)}" if out.architecture else ""))


def notes_search(args):
    """Show the accepted decisions in a project that best match some text, as a worker would get them."""
    store = notes.Notes(args.notes, os.path.join(args.data, "notes.db"))
    try:
        hits = store.search(args.project, " ".join(args.text), args.limit)
    except notes.NotesError as err:
        sys.exit(str(err))
    if not hits:
        print("Nothing matches.")
    for hit in hits:
        print(f"{hit.name}  {hit.title}  ({hit.decided})")


def notes_proposed(args):
    """List the decisions written from Claude's answers that are waiting for review."""
    store = notes.Notes(args.notes, os.path.join(args.data, "notes.db"))
    try:
        waiting = store.proposed()
    except notes.NotesError as err:
        sys.exit(str(err))
    if not waiting:
        print("Nothing is waiting for review.")
    for d in waiting:
        print(f"{d.project}/decisions/{d.name}  {d.title}  ({d.decided})")
    if waiting:
        print("\nTo accept one, set its status to accepted and commit it; to reject one, delete it.")


def restore(args):
    """Print a note with the real names put back for its placeholders. Only on this machine."""
    try:
        with open(args.file, encoding="utf-8") as f:
            text = f.read()
        print(gateway.Gateway(os.path.join(args.data, "private")).restore(text), end="")
    except (OSError, UnicodeDecodeError) as err:
        sys.exit(f"couldn't read {args.file}: {err}")
    except gateway.GatewayError as err:
        sys.exit(str(err))


def main():
    env = os.environ.get
    # The project folder, above src/: data/ and a local logging.json live there
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    data = env("DISPATCH_DATA", os.path.join(root, "data"))

    ha_url, ha_token = env("HA_URL", ""), env("HA_TOKEN", "")
    # The notes repo, "memory", lives beside this project by default
    notes_dir = env("DISPATCH_NOTES", os.path.join(os.path.dirname(root), "memory"))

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

    if sys.argv[1:2] == ["restore"]:
        p = argparse.ArgumentParser(prog="dispatcher.py restore", description=restore.__doc__)
        p.add_argument("file", help="the note to read")
        p.add_argument("--data", default=data, help="where jobs and private files live")
        return restore(p.parse_args(sys.argv[2:]))

    if sys.argv[1:2] == ["notes"]:
        p = argparse.ArgumentParser(prog="dispatcher.py notes", description="The notes repo.")
        p.add_argument("--data", default=data, help="where jobs and private files live")
        p.add_argument("--notes", default=notes_dir, help="the notes repo")
        sub = p.add_subparsers(dest="command", required=True)
        sub.add_parser("init", help=notes_init.__doc__).set_defaults(run=notes_init)
        c = sub.add_parser("check", help=notes_check.__doc__)
        c.add_argument("files", nargs="*", help="the notes to check")
        c.add_argument("--staged", action="store_true", help="check what's staged in the git repo here")
        c.set_defaults(run=notes_check)
        r = sub.add_parser("redact", help=notes_redact.__doc__)
        r.add_argument("files", nargs="+", help="the notes to redact in place")
        r.set_defaults(run=notes_redact)
        sub.add_parser("proposed", help=notes_proposed.__doc__).set_defaults(run=notes_proposed)
        s = sub.add_parser("search", help=notes_search.__doc__)
        s.add_argument("project")
        s.add_argument("text", nargs="+")
        s.add_argument("--limit", type=int, default=5)
        s.set_defaults(run=notes_search)
        args = p.parse_args(sys.argv[2:])
        return args.run(args)

    p = argparse.ArgumentParser(description=(__doc__ or '').splitlines()[0],
                                epilog="Also: 'dispatcher.py redact TEXT' shows what would be sent; 'dispatcher.py learn' reads names "
                                       "from Home Assistant now; 'dispatcher.py notes init|check|redact|proposed|search' works on the notes repo; "
                                       "'dispatcher.py restore FILE' shows a note with the real names")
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
    p.add_argument("--project-entity", default=env("DISPATCH_PROJECT_ENTITY", "input_select.claude_project"),
                   help="the input_select that sets the notes project new questions belong to; its options are the notes projects")
    p.add_argument("--notes", default=notes_dir, help="the notes repo")
    p.add_argument("--url", default=env("DISPATCH_URL", ""),
                   help="where satellites reach the dispatcher, e.g. http://192.168.1.20:11437; conversation mode needs it")
    p.add_argument("--talk-entity", default=env("DISPATCH_TALK_ENTITY", "input_boolean.claude_conversation"),
                   help="the input_boolean that turns conversation mode on and off")
    p.add_argument("--local-entity", default=env("DISPATCH_LOCAL_ENTITY", "input_boolean.claude_local_only"),
                   help="the input_boolean that, while on, stops questions going to Claude so the local model answers them; empty for none")
    p.add_argument("--talk-minutes", type=float, default=float(env("DISPATCH_TALK_MINUTES", "3")),
                   help="minutes without anything said before conversation mode turns itself off")
    p.add_argument("--no-conversations", dest="conversations", action="store_false",
                   default=env("DISPATCH_CONVERSATIONS", "1").lower() not in ("0", "false", "no", "off"),
                   help="don't keep a daily log of what was asked and answered in the notes repo")
    p.add_argument("--state-budget", type=int, default=int(env("DISPATCH_STATE_BUDGET", "8000")),
                   help="characters of a project's state.md before a warning to trim it")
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
    app.router.add_post("/announce", dispatcher.announcer.announce_request)
    app.router.add_post("/override", dispatcher.announcer.override)
    app.router.add_post("/voice", dispatcher.voice.handle)
    listening = talk.clip()

    async def clip(request):
        return web.Response(body=listening, content_type="audio/wav")
    app.router.add_get(talk.CLIP_PATH, clip)
    app.on_startup.append(dispatcher.start)
    app.on_cleanup.append(dispatcher.stop)
    log.info("dispatcher %s listening on %s:%d", VERSION, args.host, args.port)
    web.run_app(app, host=args.host, port=args.port, print=None)


if __name__ == "__main__":
    main()