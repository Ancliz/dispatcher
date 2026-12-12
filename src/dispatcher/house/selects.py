"""Selects: the two dropdowns (input_selects) in Home Assistant. One says where spoken updates go (the
override; its options come from targets.yaml), the other which notes project new questions go in.
Either can be set by voice or by hand. The choice is remembered and put back, since Home Assistant
resets a YAML select to its first option when it restarts."""

import asyncio, logging, re
from collections.abc import Callable

from dispatcher.announce import AnnounceError
from dispatcher.announce.router import FOLLOW_ME, Router
from dispatcher.announce.targets import TargetsError
from dispatcher.homeassistant import HomeAssistantError
from dispatcher.homeassistant.client import Client
from dispatcher.jobs.store import Jobs
from dispatcher.notes import NotesError
from dispatcher.privacy import same

log = logging.getLogger("dispatcher")

# The project dropdown's first option, which Home Assistant resets it to: each question's project is
# worked out from what it says. The other fixed option is for questions in no project
AUTOMATIC = "Automatic"
NO_PROJECT = "No project"

# How often the project folders are looked at again, in seconds, so a new one shows in the dropdown
PROJECTS_EVERY = 60


class Selects:
    """`projects()` lists the notes projects, and may raise NotesError. The choices are kept in the job
    store's state, as override and project."""

    def __init__(self, home: Client | None, jobs: Jobs, router: Router, projects: Callable[[], list[str]],
                 override_entity: str, project_entity: str):
        self.home = home
        self.jobs = jobs
        self.router = router
        self.projects = projects
        self.override_entity = override_entity
        self.project_entity = project_entity
        self.project_options: list[str] | None = None  # as last set in Home Assistant

    def project_choices(self) -> list[str]:
        """The project dropdown's options: Automatic, No project and every project in the notes repo."""
        return [AUTOMATIC, NO_PROJECT, *self.projects()]

    def project_choice(self) -> str:
        """What the project dropdown is set to: a project, AUTOMATIC (the default) or NO_PROJECT."""
        return self.jobs.recall("project") or AUTOMATIC

    async def fill(self) -> None:
        """Fill both dropdowns: where updates go, from targets.yaml, and the notes project."""
        try:
            self.router.load()
        except TargetsError:
            pass  # logged by the router
        else:
            await self.set_options(self.override_entity, self.router.options(), "override", FOLLOW_ME,
                                   "updates go to", "override_restored")
        await self.fill_projects()

    async def fill_projects(self) -> None:
        try:
            options = self.project_choices()
        except NotesError as err:
            log.warning("couldn't list the notes projects: %s", err, extra={"event": "notes_error", "reason": str(err)})
            return
        # Noted even if it fails, so a missing dropdown isn't retried and logged every minute; it's
        # tried again when Home Assistant restarts
        self.project_options = options
        await self.set_options(self.project_entity, options, "project", AUTOMATIC, "the project is", "project_restored")

    async def set_options(self, entity: str, options: list[str], key: str, first: str, saying: str,
                          restored_event: str) -> None:
        """Set an input_select's options, then put back the choice remembered under `key` if Home
        Assistant has reset it to `first`."""
        assert self.home is not None
        try:
            # Home Assistant accepts set_options for a select that doesn't exist, and does nothing
            if await self.home.state(entity) is None:
                raise HomeAssistantError(f"{entity} doesn't exist; copy the package to Home Assistant")
            await self.home.call("input_select", "set_options", {"entity_id": entity, "options": options})
            remembered = self.jobs.recall(key)
            if remembered in options and remembered != first and await self.home.state(entity) == first:
                await self.home.call("input_select", "select_option", {"entity_id": entity, "option": remembered})
                log.info("put back %s: %s %s", entity, saying, remembered,
                         extra={"event": restored_event, "option": remembered})
        except HomeAssistantError as err:
            log.warning("couldn't set the options of %s: %s", entity, err,
                        extra={"event": "options_failed", "entity": entity, "reason": str(err)})
            return
        log.info("set %d option(s) on %s", len(options), entity,
                 extra={"event": "options_set", "entity": entity, "options": len(options)})

    async def keep_listing_projects(self, connected: Callable[[], bool]) -> None:
        """Every PROJECTS_EVERY seconds, update the project dropdown if a project was added or removed."""
        while True:
            await asyncio.sleep(PROJECTS_EVERY)
            try:
                options = self.project_choices()
            except NotesError:
                continue  # logged when the options are next set
            if connected() and options != self.project_options:
                await self.fill_projects()

    async def choose(self, target: str) -> str:
        """Set where updates go from a spoken target, matched loosely. Returns the option chosen. Raises
        AnnounceError if nothing matches (404) or it can't be set."""
        if self.home is None:
            raise AnnounceError("set HA_URL and HA_TOKEN to change where updates go")
        try:
            self.router.load()
        except TargetsError as err:
            raise AnnounceError(str(err)) from None
        option = self.router.option(target)
        if option is None:
            # The target is whatever was heard, so it isn't logged
            log.info("no sink or area matches the override asked for", extra={"event": "unknown_target"})
            raise AnnounceError("that isn't a sink, alias or area in targets.yaml", status=404)
        await self.select(self.override_entity, option, "override")
        return option

    async def choose_project(self, target: str) -> str:
        """Set the project from a spoken name, matched loosely: case, spaces, "-", "_", a leading "the"
        and a trailing "project" don't matter. Returns the option chosen. Raises AnnounceError if
        nothing matches (404) or it can't be set."""
        if self.home is None:
            raise AnnounceError("set HA_URL and HA_TOKEN to change the project")
        try:
            choices = self.project_choices()
        except NotesError as err:
            raise AnnounceError(str(err)) from None
        spoken = re.sub(r"^\s*the\s+", "", target, flags=re.IGNORECASE)
        heard = {same(spoken), same(re.sub(r"\s+project\s*$", "", spoken, flags=re.IGNORECASE))}
        option = next((o for o in choices if same(o) in heard), None)
        if option is None:
            # Whatever was heard, so it isn't logged
            log.info("no project matches the one asked for", extra={"event": "unknown_project"})
            raise AnnounceError("that isn't a project in the notes repo", status=404)
        await self.select(self.project_entity, option, "project")
        return option

    async def select(self, entity: str, option: str, what: str) -> None:
        """Choose `option` on a dropdown, and remember it. `what` is override or project."""
        assert self.home is not None
        try:
            await self.home.call("input_select", "select_option", {"entity_id": entity, "option": option})
        except HomeAssistantError as err:
            log.warning("couldn't set the %s: %s", what, err, extra={"event": f"{what}_failed", "reason": str(err)})
            raise AnnounceError(str(err), status=502) from None
        self.changed(entity, option)

    def changed(self, entity: str, state: str) -> None:
        """A dropdown was set, by voice or in Home Assistant: remember its choice."""
        if entity == self.project_entity:
            if self.jobs.recall("project") != state:
                log.info("new questions now go in %s", state, extra={"event": "project", "option": state})
            self.jobs.remember("project", state)
        elif entity == self.override_entity:
            if self.jobs.recall("override") != state:
                log.info("updates now go to %s", state, extra={"event": "override", "option": state})
            self.jobs.remember("override", state)