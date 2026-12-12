"""Reading an answer: the spoken line (SAY:), the full answer, and the decision it proposes (MEMORY:)."""

import re
from dataclasses import dataclass
from typing import Any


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
    memory: Memory | None = None


SAY_LINE = re.compile(r"^\W*say\W*:\W*", re.IGNORECASE)
SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
MEMORY_LINE = re.compile(r"^\W*memory\W*:(.*)$", re.IGNORECASE)
SUPERSEDES_LINE = re.compile(r"^\W*supersedes\W*:.*?(\d{1,4})", re.IGNORECASE)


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


def finished_say(text: str) -> str | None:
    """The spoken line of an answer still being written, once a line break shows it's complete."""
    for line in text.split("\n")[:-1]:
        if SAY_LINE.match(line):
            return plain(SAY_LINE.sub("", line)) or None
    return None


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