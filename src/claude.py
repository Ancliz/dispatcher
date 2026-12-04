"""Sends redacted questions to Claude, and parses the answer into a line to speak and a full answer.

Only text that has been through the gateway may be passed in here. The system prompt is fixed, so it
can be cached; anything that changes between requests goes after it.
"""

import json, logging, os, re, time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import anthropic

log = logging.getLogger("dispatcher.claude")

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

# Server-side tool loops pause after 10 steps; resuming more than this many times means something's wrong
MAX_CONTINUATIONS = 5

# Models that accept server-side refusal fallbacks
FALLBACK_MODELS = ("claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5")


class ClaudeError(Exception):
    """The question couldn't be answered; the message says why, and is safe to show."""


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
class Memory:
    """A decision Claude proposes to remember, from the MEMORY: block at the end of an answer."""
    title: str
    body: str
    supersedes: str | None = None  # the number of the decision it replaces, like 0001


@dataclass(frozen=True)
class Answer:
    say: str  # at most two sentences, for speaking
    text: str  # the full answer, in Markdown, without its MEMORY: block
    usage: dict[str, Any] = field(default_factory=lambda: {})
    memory: Memory | None = None


def dated(text: str, now: datetime) -> str:
    """The question with the local date and time before it, since Claude doesn't otherwise know them.
    It goes in the message, not the system prompt, which must stay the same to be cached."""
    hour = now.strftime("%I:%M %p").lstrip("0").lower()
    return f"It's {now:%A} {now.day} {now:%B %Y}, {hour}.\n\n{text}"


@dataclass(frozen=True)
class Turn:
    """An earlier exchange in the same thread, redacted, exactly as it was sent and answered."""
    question: str
    reply: str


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


SAY_LINE = re.compile(r"^\W*say\W*:\W*", re.IGNORECASE)
SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def plain(text: str) -> str:
    """Markdown stripped enough to be read aloud."""
    text = re.sub(r"```.*?```", " ", text, flags=re.DOTALL)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    # Headings and quotes at the start of a line only, and no underscores: placeholders such as
    # <HOME_LAB-1> must stay whole for restore() to find them
    text = re.sub(r"^\s*[#>]+", "", text, flags=re.MULTILINE)
    text = re.sub(r"[*`|]+", "", text)
    return re.sub(r"\s+", " ", text).strip()


def split_say(text: str) -> tuple[str, str]:
    """The spoken line and the full answer. Without a SAY: line, the first two sentences are spoken."""
    lines = text.strip().splitlines()
    for n, line in enumerate(lines):
        if SAY_LINE.match(line):
            say = plain(SAY_LINE.sub("", line))
            rest = "\n".join(lines[:n] + lines[n + 1:]).strip()
            return say, rest or say
    sentences = SENTENCE_END.split(plain(text))
    return " ".join(sentences[:2]), text.strip()


MEMORY_LINE = re.compile(r"^\W*memory\W*:(.*)$", re.IGNORECASE)
SUPERSEDES_LINE = re.compile(r"^\W*supersedes\W*:.*?(\d{1,4})", re.IGNORECASE)


def split_memory(text: str) -> tuple[str, Memory | None]:
    """The answer without its MEMORY: block, and the block. The block runs from its last MEMORY: line
    to the end; one without a title or a body isn't a memory, and is left in the answer."""
    lines = text.rstrip().splitlines()
    for n in range(len(lines) - 1, -1, -1):
        m = MEMORY_LINE.match(lines[n])
        if not m:
            continue
        # Markdown emphasis around the title goes, but not a placeholder's brackets
        title, rest = m.group(1).strip().strip("*_").strip(), lines[n + 1:]
        supersedes = None
        first = next((i for i, line in enumerate(rest) if line.strip()), None)
        if first is not None and (s := SUPERSEDES_LINE.match(rest[first])):
            supersedes = s.group(1).zfill(4)
            rest = rest[first + 1:]
        body = "\n".join(rest).strip()
        if not title or not body:
            return text, None
        answer = "\n".join(lines[:n]).rstrip()
        # A rule or heading put just before the block belongs to it
        answer = re.sub(r"\n+(?:-{3,}|\*{3,}|#+[^\n]*)\s*$", "", answer).rstrip()
        return answer, Memory(title, body, supersedes)
    return text, None


def finished_say(text: str) -> str | None:
    """The spoken line of an answer still being written, once a line break shows it's complete."""
    for line in text.split("\n")[:-1]:
        if SAY_LINE.match(line):
            return plain(SAY_LINE.sub("", line)) or None
    return None


def joined(blocks: list[Any]) -> tuple[str, int]:
    """The answer's text, and how many web searches it made. Text after a search continues the
    sentence before it, so a space goes between them."""
    parts: list[str] = []
    searches, gap = 0, False
    for block in blocks:
        kind = getattr(block, "type", None)
        if kind == "text":
            piece: str = getattr(block, "text", "")
            if gap and parts and not parts[-1][-1:].isspace() and not piece[:1].isspace():
                parts.append(" ")
            parts.append(piece)
            gap = False
        else:
            gap = True
            if kind == "server_tool_use" and getattr(block, "name", None) == "web_search":
                searches += 1
    return "".join(parts), searches


class Claude:
    """Sends to the Claude API, or in capture mode saves what would be sent to `captures` instead."""

    def __init__(self, mode: str, captures: str, retries: int = 2):
        self.mode = mode
        self.captures = captures
        self.client: anthropic.AsyncAnthropic | None = None
        if mode == "forward":
            self.client = anthropic.AsyncAnthropic(max_retries=retries)

    async def close(self) -> None:
        if self.client:
            await self.client.close()

    def capture(self, route: Route, body: dict[str, Any]) -> Answer:
        os.makedirs(self.captures, exist_ok=True)
        stamp = datetime.now().astimezone().isoformat(timespec="milliseconds")
        path = os.path.join(self.captures, f"{stamp.replace(':', '').replace('.', '-')}-{route.name}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"time": stamp, "kind": route.name, "request": body}, f, indent=2, ensure_ascii=False)
        log.info("captured a %s request to %s, without sending it", route.name, os.path.basename(path),
                 extra={"event": "captured", "kind": route.name})
        return Answer("Captured; nothing was sent.", f"Captured to {path}; nothing was sent to Claude.")

    async def ask(self, route: Route, text: str, on_say: Callable[[str], object] | None = None,
                  background: str | None = None, history: Sequence[Turn] = (), earlier: str | None = None) -> Answer:
        """Ask Claude. `text` and `background` must already be redacted. Raises ClaudeError if there's no
        usable answer. `on_say`, if given, gets the SAY: line as soon as it's written, while the rest is
        still coming. `background`, `history` and `earlier` go before `text` (see build())."""
        body = build(route, text, background, history, earlier)
        log.info("sending %s", json.dumps(body, ensure_ascii=False), extra={"event": "request", "kind": route.name,
                                                                              "model": route.model})
        if self.mode == "capture":
            return self.capture(route, body)
        if self.client is None:
            raise ClaudeError("there's no Claude client")
        began = time.perf_counter()
        usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0}
        content: list[Any] = []
        messages: list[dict[str, Any]] = list(body["messages"])
        message: Any = None
        written, said = "", on_say is None
        try:
            for _ in range(MAX_CONTINUATIONS + 1):
                request: dict[str, Any] = {**body, "messages": messages}
                async with self.client.beta.messages.stream(**request) as stream:
                    if not said:
                        # Read as it arrives, so the spoken line can go out before the full answer is written
                        async for event in stream:
                            if event.type == "text" and not said:
                                written += event.text
                                say = finished_say(written)
                                if say is not None and on_say is not None:
                                    said = True
                                    on_say(say)
                    message = await stream.get_final_message()
                content += message.content
                tokens = message.usage
                usage["input_tokens"] += tokens.input_tokens or 0
                usage["output_tokens"] += tokens.output_tokens or 0
                usage["cache_read_tokens"] += tokens.cache_read_input_tokens or 0
                usage["cache_write_tokens"] += tokens.cache_creation_input_tokens or 0
                if message.stop_reason != "pause_turn":
                    break
                # A server tool (web search) paused; sending its turn back resumes it
                messages = [*body["messages"], {"role": "assistant", "content": list(content)}]
        except anthropic.AuthenticationError:
            raise ClaudeError("the Claude API refused the key; check ANTHROPIC_API_KEY") from None
        except anthropic.RateLimitError:
            raise ClaudeError("the Claude API is rate limiting; try again shortly") from None
        except anthropic.BadRequestError as err:
            raise ClaudeError(f"the Claude API rejected the request: {err.message}") from None
        except anthropic.APIStatusError as err:
            raise ClaudeError(f"the Claude API failed ({err.status_code}): {err.message}") from None
        except anthropic.APIConnectionError:
            raise ClaudeError("cannot reach the Claude API") from None
        except TypeError as err:
            # The SDK raises this, not an API error, when it finds no credentials at all
            if "authentication" not in str(err):
                raise
            raise ClaudeError("there are no Claude API credentials; set ANTHROPIC_API_KEY") from None

        answer, searches = joined(content)
        stop = message.stop_reason if message is not None else None
        seconds = round(time.perf_counter() - began, 3)
        stats = {"kind": route.name, "model": getattr(message, "model", route.model), "stop_reason": stop,
                 "searches": searches, "seconds": seconds, **usage}
        if stop == "refusal":
            details = getattr(message, "stop_details", None)
            category = getattr(details, "category", None) or "no category given"
            log.warning("Claude declined a %s request (%s)", route.name, category,
                        extra={"event": "refused", "category": category, **stats})
            raise ClaudeError(f"Claude declined to answer ({category})")
        if not answer.strip():
            raise ClaudeError(f"Claude gave no answer (it stopped with {stop})")
        say, full = split_say(answer)
        # An answer cut short may have half a block, so it's left as it is
        full, memory = split_memory(full) if stop != "max_tokens" else (full, None)
        if stop == "max_tokens":
            full += "\n\n*(The answer was cut short.)*"
            log.warning("a %s answer was cut short at %d tokens", route.name, route.max_tokens,
                        extra={"event": "cut_short", **stats})
        tokens_in = usage["input_tokens"] + usage["cache_read_tokens"] + usage["cache_write_tokens"]
        log.info("%s answer from %s in %.1f s: %d tokens in (%d from cache), %d out, %d search(es)", route.name,
                 stats["model"], seconds, tokens_in, usage["cache_read_tokens"], usage["output_tokens"], searches,
                 extra={"event": "reply", **stats})
        return Answer(say, full, stats, memory)