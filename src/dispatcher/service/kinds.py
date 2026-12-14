"""The kinds of job that send text out of the house, so they're checked for architecture before they're
queued and again before they run: redact, a test that returns exactly what would be sent, and quick
and think, which ask Claude."""

import argparse, logging
from collections.abc import Callable, Coroutine
from datetime import datetime
from typing import Any

from dispatcher.claude import ClaudeError
from dispatcher.claude.answer import Answer, Memory, split_say
from dispatcher.claude.client import Claude
from dispatcher.claude.prompt import Route, Turn, dated
from dispatcher.jobs import Job, JobError
from dispatcher.jobs.kinds import Kind, Outcome
from dispatcher.jobs.store import Jobs
from dispatcher.notes import NotesError
from dispatcher.notes.brief import Brief, brief
from dispatcher.notes.conversations import write_exchange
from dispatcher.notes.index import RECALLED, Index, recall_cutoff
from dispatcher.notes.links import cite, relate
from dispatcher.notes.repo import Notes
from dispatcher.privacy import PrivacyGatewayError
from dispatcher.privacy.gateway import PrivacyGateway

log = logging.getLogger("dispatcher")

# A follow-up gets this many of its thread's last exchanges in full, and the questions and spoken
# lines of up to SUMMED_TURNS before them
THREAD_TURNS = 2
SUMMED_TURNS = 10


def sending(gateway: Callable[[], PrivacyGateway], run: Callable[[Job], Coroutine[Any, Any, str | Outcome]],
            announce: bool = False) -> Kind:
    """A kind that sends text out of the house. It's held for the architecture terms left after
    redaction, found in a dry run, so nothing is saved. `gateway()` raises PrivacyGatewayError when it can't
    run, which refuses the job."""
    return Kind(run, check=lambda text: gateway().redact(text, save=False).architecture, announce=announce)


def redacting(gateway: Callable[[], PrivacyGateway]) -> Kind:
    """The test 'redact' kind: returns exactly what would be sent, with placeholders saved."""
    async def run(job: Job) -> str:
        return gateway().redact(job["request"]).text
    return sending(gateway, run)


class Asker:
    """The quick and think kinds. Each question goes to Claude redacted, with its project's notes and its
    thread so far, and the answer comes back with the real names put back. `follow_up(job_id, say)`
    passes on the spoken line as soon as it's written."""

    def __init__(self, args: argparse.Namespace, gateway: Callable[[], PrivacyGateway], claude: Claude, jobs: Jobs,
                 notes: Notes, index: Index, follow_up: Callable[[int, str], object]):
        self.args = args
        self.gateway = gateway
        self.claude = claude
        self.jobs = jobs
        self.notes = notes
        self.index = index
        self.follow_up = follow_up

    def kind(self, route: Route) -> Kind:
        async def run(job: Job) -> Outcome:
            return await self.ask(route, job)
        return sending(self.gateway, run, announce=True)

    async def ask(self, route: Route, job: Job) -> Outcome:
        """Redact the job's request, send it, and restore the answer."""
        job_id = job["id"]
        try:
            gw = self.gateway()
            # Saves any new placeholders first, so the answer can be restored
            out = gw.redact(job["request"])
            given = self.brief_for(job, out.text, gw)
            history, earlier = self.thread(job_id)
            answer = await self.claude.ask(route, dated(given.text, datetime.now()), background=given.background,
                                           history=history, earlier=earlier,
                                           on_say=lambda say: self.follow_up(job_id, gw.restore(say)))
        except (PrivacyGatewayError, ClaudeError) as err:
            raise JobError(str(err)) from None
        full = gw.restore(answer.text)
        proposed = self.remember(job, answer.memory, gw) if answer.memory else None
        if proposed:
            full += f"\n\n*(Proposed as decision {proposed}, for review.)*"
        exchange = self.log_exchange(job, out.text, answer, proposed, gw) if self.args.conversations else None
        if proposed:
            self.link_decision(job, proposed, exchange)
        # Kept redacted, so a follow-up sends exactly these again
        reply = f"SAY: {answer.say}\n\n{answer.text}"
        return Outcome(full, gw.restore(answer.say), sent=out.text, reply=reply)

    def brief_for(self, job: Job, question: str, gw: PrivacyGateway) -> Brief:
        """The job's question with its project's background, if it has a project. `question` is already
        redacted. The notes should be too, but they're redacted again: an edit that hasn't been
        committed hasn't been through the hook. Architecture terms in them don't hold the job, since
        you wrote them. A problem with the notes is logged, and the question goes without them."""
        job_id, project = job["id"], job["project"]
        state, hits = "", []
        try:
            if project:
                state = self.notes.state(project)
                hits = self.index.search(project, question)
            known = {f"{project}/state"} | {f"{h.project}/decisions/{h.name.removesuffix('.md')}" for h in hits}
            recalled = [note for note, _ in self.index.recall(question, before=recall_cutoff(), limit=RECALLED + len(known))
                        if note.id not in known][:RECALLED]
        except NotesError as err:
            log.warning("job %d goes without its notes: %s", job_id, err,
                        extra={"event": "notes_error", "job": job_id, "reason": str(err)})
            return brief("", "", [], question)
        if project:
            budget = self.args.state_budget
            if len(state) > budget:
                log.warning("%s/state.md is %d characters, over its budget of %d; trim it, since it goes with "
                            "every question in the project", project, len(state), budget,
                            extra={"event": "state_over_budget", "project": project, "chars": len(state), "budget": budget})
        elif not recalled:
            return brief("", "", [], question)
        given = brief(project or "", state, hits, question, recalled)
        (background, text), out = gw.redact_parts(given.background or "", given.text)
        if out.replaced:
            # The question was redacted already, so anything replaced now came from the notes
            log.warning("%s's notes had %d real name(s) in them, replaced before sending; run 'notes check'",
                        project or "the", len(out.replaced), extra={"event": "notes_unredacted", "project": project,
                                                                    "count": len(out.replaced)})
        log.info("briefed job %d from %s: %d characters of state, %d decision(s), %d recalled note(s)", job_id,
                 project or "no project", len(state), given.decisions, given.recalled,
                 extra={"event": "briefed", "job": job_id, "project": project, "state_chars": len(state),
                        "decisions": given.decisions, "recalled": given.recalled})
        return Brief(background or None, text, given.decisions, given.recalled)

    def thread(self, job_id: int) -> tuple[list[Turn], str | None]:
        """The job's thread so far, for a follow-up: the last THREAD_TURNS exchanges in full, as Claude
        saw them, and a summary of the ones before, from their questions and spoken lines. Both are
        redacted, as they were stored."""
        before = self.jobs.earlier(job_id)
        if not before:
            return [], None
        recent, older = before[-THREAD_TURNS:], before[:-THREAD_TURNS][-SUMMED_TURNS:]
        history = [Turn(job["sent"], job["reply"]) for job in recent]
        earlier = None
        if older:
            lines = [f"- Asked: {job['sent']}\n  Answered: {split_say(job['reply'])[0]}" for job in older]
            earlier = "Earlier in this conversation, in short:\n\n" + "\n".join(lines)
        log.info("job %d follows up %d earlier question(s), %d in full", job_id, len(recent) + len(older), len(recent),
                 extra={"event": "threaded", "job": job_id, "turns": len(recent), "summed": len(older)})
        return history, earlier

    def remember(self, job: Job, memory: Memory, gw: PrivacyGateway) -> str | None:
        """Write the decision Claude proposed to its question's project, for review. Returns where it
        went, as project/file, or None. It's written as Claude wrote it, with placeholders, since notes
        hold only redacted text; it's redacted once more in case a name slipped in. A problem is logged,
        and the answer still stands."""
        job_id, project = job["id"], job["project"]
        if not project:
            log.info("job %d proposed a decision but has no project, so it wasn't kept", job_id,
                     extra={"event": "memory_dropped", "job": job_id})
            return None
        try:
            (heading, body), _ = gw.redact_parts(memory.title, memory.body)
            name = self.notes.write_decision(project, heading, body, memory.supersedes, f"job {job_id}",
                                             datetime.now().date())
        except (NotesError, PrivacyGatewayError) as err:
            log.warning("couldn't keep job %d's proposed decision: %s", job_id, err,
                        extra={"event": "memory_failed", "job": job_id, "reason": str(err)})
            return None
        return f"{project}/{name}"

    def log_exchange(self, job: Job, question: str, answer: Answer, proposed: str | None, gw: PrivacyGateway) -> str | None:
        """Add the question and Claude's answer to the day's conversation log in the notes repo, and
        return the exchange's id. Both are already redacted; they're redacted once more in case a name
        slipped in. A problem is logged, and the answer still stands."""
        try:
            (question, say, text), _ = gw.redact_parts(question, answer.say, answer.text)
            return write_exchange(self.notes, datetime.now(), job["thread"], job["project"], question, say, text,
                                  proposed.split("/", 1)[1] if proposed else None)
        except (NotesError, PrivacyGatewayError) as err:
            log.warning("couldn't log job %d's exchange: %s", job["id"], err,
                        extra={"event": "conversation_log_failed", "job": job["id"], "reason": str(err)})
            return None

    def link_decision(self, job: Job, proposed: str, exchange: str | None) -> None:
        """Link a decision Claude just proposed (project/file) to the exchange it came from, which links
        back to it, and to the notes most like it. A problem is logged, and the answer still stands."""
        decision = proposed.removesuffix(".md").replace("/", "/decisions/", 1)
        try:
            if exchange is not None:
                cite(self.notes, decision, exchange)
            relate(self.notes, self.index, decision)
        except NotesError as err:
            log.warning("couldn't link job %d's proposed decision: %s", job["id"], err,
                        extra={"event": "links_failed", "job": job["id"], "reason": str(err)})