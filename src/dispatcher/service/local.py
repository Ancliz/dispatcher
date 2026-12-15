"""LocalLog: the local language model's own answers, added to the day's conversation logs beside
Claude's, so the notes hold what was said whichever model said it.

Home Assistant doesn't pass the local model's turns on, so ollama-primer, which every turn goes
through, posts each finished one to /conversations/local: the question, the reply, the tools called on
the way, and which turn of Home Assistant's conversation it was. Only answers are kept: a turn that
used one of Home Assistant's own tools (a light, a timer, the house's state) is a house command, and
one that handed the question to Claude is logged when Claude answers. While the Local only switch is
on, handing to Claude only tells the model to answer itself, so that answer is kept."""

import logging, time
from collections.abc import Callable, Iterable
from datetime import datetime

from dispatcher.notes import NotesError
from dispatcher.notes.conversations import write_local_exchange
from dispatcher.notes.inference import Inference
from dispatcher.notes.repo import Notes
from dispatcher.privacy import PrivacyGatewayError
from dispatcher.privacy.gateway import PrivacyGateway

log = logging.getLogger("dispatcher.notes")

# Home Assistant names the model's tools for scripts and intent scripts with these prefixes
PREFIXES = ("script__", "intent_script__")
# What hands a question to Claude: the script and the "ask Claude" intents. While Local only is on,
# they tell the model to answer itself. Any other tool with Claude in its name is Claude's
ASK_CLAUDE = frozenset(["ask_claude", "ClaudeAsk", "ClaudeThink"])

# A turn this long after the last is in a new conversation, whatever its number: Home Assistant ends one
# after five minutes, and the model can take a minute or two to answer. The number alone can't say, since
# turns Home Assistant answers with a sentence of its own count but don't come here
CONVERSATION_SECONDS = 420


class LocalLog:
    """`tools()` gives the names of the dispatcher's own tools, which reading or answering may use;
    `project_for` works out a question's project without asking, and `project_choice()` is what the project
    dropdown is set to; `local_only()` says whether the Local only switch is on; `enabled` is whether
    conversation logs are kept at all."""

    def __init__(self, notes: Notes, gateway: Callable[[], PrivacyGateway], project_for: Callable[[str], Inference],
                 project_choice: Callable[[], str], tools: Callable[[], Iterable[str]], local_only: Callable[[], bool],
                 enabled: bool):
        self.notes = notes
        self.gateway = gateway
        self.project_for = project_for
        self.project_choice = project_choice
        self.tools = tools
        self.local_only = local_only
        self.enabled = enabled
        self.project: str | None = None  # the project the latest conversation is in
        self.choice: str | None = None  # what the dropdown was set to when that was worked out
        self.fresh = True  # whether it has nothing logged in that project yet, so it needs a heading
        self.last = time.monotonic()  # when the latest turn came, logged or not

    def kept(self, called: list[str]) -> str | None:
        """Why a turn that called `called` isn't the model's own answer, or None if it is: "claude" if
        it went to Claude, or "house" if it used one of Home Assistant's own tools."""
        own = set(self.tools())
        for name in called:
            for prefix in PREFIXES:
                name = name.removeprefix(prefix)
            if name in own or (name in ASK_CLAUDE and self.local_only()):
                continue
            return "claude" if "claude" in name.casefold() else "house"
        return None

    def add(self, question: str, reply: str, called: list[str], turn: int) -> str:
        """Log one finished turn if it's an answer. Returns what was done: logged, or skipped because
        conversation logs are off, it was a house command or went to Claude, or it failed (logged).
        A conversation's project is worked out from its first question that's logged, and again if the
        project dropdown is changed; its other turns keep it."""
        now = time.monotonic()
        if turn == 1 or now - self.last > CONVERSATION_SECONDS:
            self.fresh = True
        self.last = now
        why = "off" if not self.enabled else self.kept(called)
        if why is not None:
            log.info("didn't log the local model's turn: %s", why,
                     extra={"event": "local_turn_skipped", "reason": why, "tools": len(called)})
            return why
        choice = self.project_choice()
        if self.fresh or choice != self.choice:
            project = self.project_for(question).project
            self.fresh = self.fresh or project != self.project
            self.project, self.choice = project, choice
        try:
            (question, reply), _ = self.gateway().redact_parts(question, reply)
            write_local_exchange(self.notes, datetime.now(), self.project, question, reply, not self.fresh)
        except (NotesError, PrivacyGatewayError) as err:
            log.warning("couldn't log the local model's turn: %s", err,
                        extra={"event": "local_turn_failed", "reason": str(err)})
            return "failed"
        self.fresh = False
        return "logged"