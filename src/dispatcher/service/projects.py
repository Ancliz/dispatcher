"""Projects: which notes project a new question goes in, and making a project by voice."""

import logging, re
from collections.abc import Callable
from datetime import datetime

from dispatcher.announce import AnnounceError
from dispatcher.house.selects import AUTOMATIC, Selects
from dispatcher.jobs.store import Jobs
from dispatcher.notes import NotesError
from dispatcher.notes.inference import Inference, infer
from dispatcher.notes.repo import Notes, project_folder
from dispatcher.privacy import PrivacyGatewayError
from dispatcher.privacy.gateway import PrivacyGateway

log = logging.getLogger("dispatcher")

# Words that carry on from the last question, so it goes in the same project
CONTINUING = re.compile(r"\b(continue|carry on|keep going|keep working|next step|pick up|where were we|"
                        r"where we left off|resume|follow up|more on)\b", re.IGNORECASE)

# How long a question can carry on in the last one's project, in hours
CONTINUE_HOURS = 6


class Projects:
    """`selects` has the project dropdown; `gateway()` gives the redaction gateway, or raises PrivacyGatewayError."""

    def __init__(self, notes: Notes, selects: Selects, gateway: Callable[[], PrivacyGateway], jobs: Jobs):
        self.notes = notes
        self.selects = selects
        self.gateway = gateway
        self.jobs = jobs

    def project_for(self, text: str) -> Inference:
        """Which project a new question goes in: the one chosen in the dropdown, or with Automatic, the
        one it names or whose notes it shares most with, or the last question's if it carries on from
        it. No project if it's unclear or No project is chosen, and candidates to ask about if it's
        ambiguous. Never raises: a question can always go without a project."""
        choice = self.selects.project_choice()
        try:
            projects = self.notes.projects()
            if choice in projects:
                return Inference(choice, "chosen")
            if choice != AUTOMATIC or not projects:
                return Inference(None, "none chosen")
            # The notes are redacted, so the question is too (a dry run) for placeholders to match
            found = infer(self.gateway().redact(text, save=False).text, projects, self.notes.vocabulary)
            if found.why == "unclear" and CONTINUING.search(text):
                found = self.continued(projects) or found
        except (NotesError, PrivacyGatewayError) as err:
            log.warning("couldn't work out a question's project: %s", err, extra={"event": "notes_error", "reason": str(err)})
            return Inference(None, "unreadable")
        if found.project or found.candidates:
            log.info("the question seems to be about %s (%s)", found.project or " or ".join(found.candidates), found.why,
                     extra={"event": "project_inferred", "project": found.project, "why": found.why,
                            "candidates": len(found.candidates)})
        return found

    def continued(self, projects: list[str]) -> Inference | None:
        """The last question's project, if it had one and was asked within CONTINUE_HOURS."""
        last = self.jobs.latest_in_a_project()
        if last is None or last["project"] not in projects:
            return None
        age = datetime.now().astimezone() - datetime.fromisoformat(last["created"])
        return Inference(last["project"], "continued") if age.total_seconds() < CONTINUE_HOURS * 3600 else None

    async def create(self, name: str) -> tuple[str, str | None]:
        """Make a notes project called `name`, as said, and put new questions in it. Returns
        (outcome, folder): made, exists, named (it has a real name in it, which can't go in the notes),
        unnamed (no letters or digits) or failed, and the project's folder where there is one."""
        try:
            if self.gateway().redact(name, save=False).replaced:
                log.info("not making a project with a real name in it", extra={"event": "project_named"})
                return "named", None
            folder, made = self.notes.create_project(name)
        except PrivacyGatewayError:
            return "failed", None
        except NotesError as err:
            if project_folder(name) is None:
                return "unnamed", None
            log.warning("couldn't make a project: %s", err, extra={"event": "project_failed", "reason": str(err)})
            return "failed", None
        await self.selects.fill_projects()
        try:
            await self.selects.choose_project(folder)
        except AnnounceError as err:
            log.warning("made the project %s but couldn't switch to it: %s", folder, err,
                        extra={"event": "project_not_chosen", "project": folder, "reason": str(err)})
        return ("made" if made else "exists"), folder