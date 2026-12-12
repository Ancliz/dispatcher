"""Context: what a plugin's setup is given, and how it adds job kinds and voice actions. Plugin: what
setup may return, to be started and stopped with the service."""

import argparse, logging
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from typing import Any

from dispatcher.announce.answers import Answers
from dispatcher.announce.speaker import Speaker
from dispatcher.jobs.kinds import Kind
from dispatcher.jobs.store import Jobs
from dispatcher.notes.index import Index
from dispatcher.notes.repo import Notes
from dispatcher.plugins import PluginError
from dispatcher.privacy.gateway import PrivacyGateway
from dispatcher.service.projects import Projects
from dispatcher.voice.commands import Reply

# A voice action: takes the body Home Assistant sent and returns what to say, or what to say and a note
# for the local language model (see voice.commands.Voice)
Action = Callable[[dict[str, Any]], Awaitable[Reply]]


class Plugin:
    """What a plugin's setup returns when it has something to run, such as a server or a timer. Both
    methods do nothing unless overridden. `start` runs once the job workers have started; `stop` runs
    after they've stopped, so no job of the plugin's is still running."""

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass


@dataclass
class Context:
    """What a plugin is given. The parts are the service's own, shared with the core: use them, don't
    replace them.

        args      the service's options
        data      a folder of the plugin's own, data/plugins/<name>, made for it
        log       a logger named dispatcher.plugins.<name>
        jobs      the job store: add jobs, and look them up
        notes     the notes repo, and `index`, its search index
        speaker   says things where you are: `await speaker.speak(message)`
        answers   finished jobs' answers, and following up on one
        projects  which notes project a question goes in, and making projects
        gateway   the redaction gateway, up to date: call it each time. redact(text) replaces every
                  identifier, redact(text, names=False) only secrets and personal details. It raises
                  PrivacyGatewayError
                  when it can't run, and then nothing may be sent out of the house

    Kinds and actions added here join the service only if setup returns without raising."""
    name: str
    args: argparse.Namespace
    data: str
    log: logging.Logger
    jobs: Jobs
    notes: Notes
    index: Index
    speaker: Speaker
    answers: Answers
    projects: Projects
    gateway: Callable[[], PrivacyGateway]
    taken_kinds: Collection[str] = ()
    taken_actions: Collection[str] = ()
    kinds: dict[str, Kind] = field(default_factory=dict[str, Kind])
    actions: dict[str, Action] = field(default_factory=dict[str, Action])

    def add_kind(self, name: str, kind: Kind) -> None:
        """A kind of job, for POST /jobs and `jobs.add`."""
        if name in self.taken_kinds or name in self.kinds:
            raise PluginError(f"there's already a kind of job called {name!r}")
        self.kinds[name] = kind

    def add_action(self, name: str, action: Action) -> None:
        """A voice action, for POST /voice. Home Assistant's side is the plugin's own: sentences, and an
        intent script that calls script.claude_voice with {"action": name, ...}."""
        if name in self.taken_actions or name in self.actions:
            raise PluginError(f"there's already a voice action called {name!r}")
        self.actions[name] = action