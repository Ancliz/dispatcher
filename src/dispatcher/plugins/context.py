"""Context: what a plugin's setup is given, and how it adds job kinds, voice actions and tools.
Plugin: what
setup may return, to be started and stopped with the service."""

import argparse, logging, re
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
from dispatcher.tools import Tool
from dispatcher.voice.commands import Reply

# What a tool may be called: what Home Assistant scripts and model APIs accept
TOOL_NAME = re.compile(r"[a-zA-Z0-9_-]{1,64}")

# A voice action: takes the body Home Assistant sent and returns what to say, or what to say and a note
# for the local language model (see voice.commands.Voice)
Action = Callable[[dict[str, Any]], Awaitable[Reply]]

# Claims a question on its way to Claude: takes {"request": ..., "think": ...} (with "more": true for "tell
# me more") and returns the reply, having dealt with it, or None to leave it to the core
Claim = Callable[[dict[str, Any]], Awaitable[Reply | None]]


def nothing() -> None:
    pass


async def nothing_async() -> None:
    pass


def no_satellite(question: str, then: Callable[[bool | None], Awaitable[str]]) -> bool:
    return False


async def counts_as_on(entity: str) -> bool:
    return True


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
        local_only  whether the Local only switch is on: while it is, nothing may be sent to Claude
        start_talking   turns conversation mode on, so the satellite keeps listening after each reply
        keep_talking    counts as something said, so conversation mode doesn't turn itself off for
                        quiet while something it's waiting for (a long job, say) is still running
        confirm         has the satellite last spoken to ask a question and listen for yes or no, then
                        say what `then(answer)` returns: True for yes, False for no, None for neither
                        or if it couldn't be asked. Returns False, asking nothing, with no satellite.
                        The language model never hears the question or gives the answer
        switched_on     whether a Home Assistant switch that asks for more care is on: one that can't
                        be read counts as on, and one that doesn't exist as off

    Kinds, actions and tools added here join the service only if setup returns without raising."""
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
    taken_tools: Collection[str] = ()
    local_only: Callable[[], bool] = lambda: False
    start_talking: Callable[[], Awaitable[None]] = nothing_async
    keep_talking: Callable[[], None] = nothing
    confirm: Callable[[str, Callable[[bool | None], Awaitable[str]]], bool] = no_satellite
    switched_on: Callable[[str], Awaitable[bool]] = counts_as_on
    claims: list[Claim] = field(default_factory=list[Claim])
    kinds: dict[str, Kind] = field(default_factory=dict[str, Kind])
    actions: dict[str, Action] = field(default_factory=dict[str, Action])
    tools: dict[str, Tool] = field(default_factory=dict[str, Tool])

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

    def claim_questions(self, claim: Claim) -> None:
        """Be asked first about every question on its way to Claude, by voice or from the local model, and
        take the ones that are yours: `claim` returns the reply, having dealt with the question, or None to
        leave it to the core. One that raises is logged and left out of that question."""
        self.claims.append(claim)

    def add_tool(self, tool: Tool) -> None:
        """A tool for the local language model, which calls it through a Home Assistant script that sends
        {"action": "tool", "tool": tool.name, "input": {...}} to /voice (see tools.toolbox). Nothing it
        takes or returns leaves the house. Raise ToolError with a message for the model when a call
        can't be done. Give anything destructive a `confirm` function, so it waits for a spoken yes."""
        if tool.name in self.taken_tools or tool.name in self.tools:
            raise PluginError(f"there's already a tool called {tool.name!r}")
        if not TOOL_NAME.fullmatch(tool.name):
            raise PluginError(f"{tool.name!r} isn't a tool name: use letters, digits, - and _, up to 64")
        self.tools[tool.name] = tool