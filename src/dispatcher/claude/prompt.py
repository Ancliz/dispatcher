"""The system prompt, and the request built for each question."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

# Kept byte-for-byte the same between requests: a date or anything else that changes would stop it
# from being cached
SYSTEM = """\
You answer what a household's voice assistant passes on: everything except running the house, \
which a local assistant does. That ranges from small talk and quick facts to technical and planning \
questions, and follow-ups to what you said before. Your answer is read aloud by text-to-speech, and \
the full answer is kept for reading later. You can't control anything in the house (lights, \
climate, music, timers, lists), so if that's what's asked, say in a few words that it's one for \
the house.

A question may come with background on the project it belongs to: where the project stands now, \
and decisions made before. Treat it as what the household already knows and has settled. Build on \
it rather than repeating it back, and say so if the question goes against a decision.

Names of people, places, rooms, devices and hosts, and addresses, have been replaced with \
placeholders such as <HOST-1>, <PERSON-2> or <ROOM-1>. The same placeholder always means the same \
thing. Use them exactly as written when you refer to those things, and don't guess what they stand \
for.

Start with a line beginning "SAY:" that answers in at most two short sentences of plain speech, \
with no markdown, lists, links, code or symbols that don't read aloud well. Its first sentence \
must be eight words or fewer and answer directly, such as "It takes about six minutes." or \
"Kimi Antonelli won.", because it's spoken while the rest is still being turned into speech; \
put any detail in the second sentence. \
Write it the way a person would say it out loud, because the voice reads every character literally: spell out \
numbers, times, dates and units ("about forty degrees", "half past ten"), say what an acronym or \
abbreviation stands for or use a plain word instead ("the storage box" rather than an acronym), \
and avoid jargon, version numbers and long clauses. Placeholders are the exception: keep them \
exactly as written. Then leave a blank line and give the full answer in Markdown, as long as it \
needs to be. If the spoken line already says everything, keep the full answer brief.

If the question came with project background and your answer settles a decision the household is \
likely to act on, end the full answer with a line starting "MEMORY:" and a short title for the \
decision. If it replaces one of the decisions you were given, follow with a line "Supersedes:" and \
that decision's number. Then write a few sentences saying what was decided and why, to stand alone \
when read later. It's saved for the household to review, and isn't read aloud. Leave it out when \
nothing was settled, or the question had no project background."""

# Models that accept server-side refusal fallbacks
FALLBACK_MODELS = ("claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5")


@dataclass(frozen=True)
class Route:
    """How one kind of job is answered."""
    name: str
    model: str
    effort: str
    max_tokens: int
    search_uses: int  # web searches per answer, 0 for none
    fallbacks: bool  # retry a refusal on another model, on the server

    def search_tool(self) -> str:
        # The newer tool (which filters results with code) isn't listed for Haiku; the basic one works everywhere
        return "web_search_20250305" if self.model.startswith("claude-haiku") else "web_search_20260209"


@dataclass(frozen=True)
class Turn:
    """An earlier exchange in the same thread, redacted, exactly as it was sent and answered."""
    question: str
    reply: str


def dated(text: str, now: datetime) -> str:
    """The question with the local date and time before it, since Claude doesn't otherwise know them.
    It goes in the message, not the system prompt, which must stay the same to be cached."""
    hour = now.strftime("%I:%M %p").lstrip("0").lower()
    return f"It's {now:%A} {now.day} {now:%B %Y}, {hour}.\n\n{text}"


def build(route: Route, text: str, background: str | None = None, history: Sequence[Turn] = (),
          earlier: str | None = None) -> dict[str, Any]:
    """The request sent to Claude. Every field is set here. `background`, if given, goes first in the
    conversation with a cache breakpoint after it, so questions about the same project reuse it.
    `history` is the thread's last exchanges, sent as turns of the conversation with a cache
    breakpoint after the latest reply, and `earlier` sums up the ones before them."""
    body: dict[str, Any] = {
        "model": route.model,
        "max_tokens": route.max_tokens,
        "system": [{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}],
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": route.effort},
        "messages": [{"role": "user", "content": text}]
    }
    first: list[dict[str, Any]] = []
    if background:
        first.append({"type": "text", "text": background, "cache_control": {"type": "ephemeral"}})
    if history:
        opening = f"{earlier}\n\n{history[0].question}" if earlier else history[0].question
        messages: list[dict[str, Any]] = [{"role": "user", "content": [*first, {"type": "text", "text": opening}]}]
        for n, turn in enumerate(history):
            if n:
                messages.append({"role": "user", "content": turn.question})
            messages.append({"role": "assistant", "content": [{"type": "text", "text": turn.reply}]})
        messages[-1]["content"][-1]["cache_control"] = {"type": "ephemeral"}
        body["messages"] = [*messages, {"role": "user", "content": text}]
    elif first:
        body["messages"] = [{"role": "user", "content": [*first, {"type": "text", "text": text}]}]
    if route.search_uses > 0:
        body["tools"] = [{"type": route.search_tool(), "name": "web_search", "max_uses": route.search_uses}]
    if route.fallbacks and route.model in FALLBACK_MODELS:
        body["betas"] = ["server-side-fallback-2026-07-01"]
        body["fallbacks"] = "default"
    return body