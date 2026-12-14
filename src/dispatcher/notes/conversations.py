"""The day's conversation logs: each question and its answer, added as it's answered, to
<project>/conversations/YYYY-MM-DD.md for a question in a project, or conversations/YYYY-MM-DD.md for
one in none. Claude's exchanges in the same thread go under one heading, and so do the local language
model's in the same conversation in Home Assistant. read_exchanges() reads them back."""

import logging, os, re
from dataclasses import dataclass
from datetime import date, datetime

from dispatcher.notes import NotesError
from dispatcher.notes.repo import CONVERSATIONS, Notes, title

log = logging.getLogger("dispatcher.notes")

# A conversation's heading in a day's file: its time and what it is, "conversation 31" (Claude's,
# by thread) or LOCAL_HEADING
HEADING = re.compile(r"^## (\d\d:\d\d) · (.+)$", re.MULTILINE)
LOCAL_HEADING = "local conversation"

# Who answered, as the log names them
CLAUDE = "Claude"
LOCAL = "Local model"

# A question, "**You:** …" under its heading or "**You, 09:06:** …" later in the same conversation,
# ending in its anchor, an Obsidian block id such as ^e0906, in logs written since anchors were added
QUESTION = re.compile(r"^\*\*You(?:, (\d\d:\d\d))?:\*\* (.*?)(?: \^([A-Za-z0-9-]+))?$")
ANSWER = re.compile(rf"^\*\*({CLAUDE}|{LOCAL}):\*\* (.*)$")
FILE_DATE = re.compile(r"^(\d{4}-\d\d-\d\d)\.md$")


@dataclass(frozen=True)
class Exchange:
    """One question and its answer, as a day's log has them: redacted. `full` is the folded full
    answer, or "" when the spoken line is all of it. `log` is the day's log, relative to the notes
    repo and without .md, and `anchor` the exchange's block id in it (n3, its place in the log, for
    one written before anchors were added)."""
    when: datetime
    project: str | None
    question: str
    who: str
    said: str
    full: str
    log: str = ""
    anchor: str = ""

    @property
    def id(self) -> str:
        """Where it is, as a link target: homelab/conversations/2026-12-05#e0905."""
        return f"{self.log}#{self.anchor}"


def one_line(text: str) -> str:
    """`text` on one line, for the log's question and spoken line."""
    return " ".join(text.split())


def conversation_log(path: str) -> bool:
    """Whether `path`, relative to the notes repo or not, is a day's conversation log."""
    parts = re.split(r"[/\\]", os.path.normpath(path))
    return len(parts) >= 2 and parts[-2] == CONVERSATIONS


def anchor_for(text: str, when: datetime) -> str:
    """A new exchange's block id: e and its time, with -2, -3... for more in the same minute."""
    base = f"e{when:%H%M}"
    taken = set(re.findall(r" \^([A-Za-z0-9-]+)$", text, re.MULTILINE))
    return next(a for a in (base, *(f"{base}-{n}" for n in range(2, 1000))) if a not in taken)


def add(notes: Notes, when: datetime, project: str | None, heading: str, carries_on: bool, question: str, who: str,
        say: str, answer: str, proposed: str | None = None) -> tuple[str, str | None]:
    """Add an exchange to the day's log, under a new heading unless `carries_on` and the log's last
    heading is `heading`. The question ends in the exchange's anchor (anchor_for()). Returns the log's
    path, relative to the notes repo, and the project it went in. A question whose project has gone
    goes in the log for no project. Raises NotesError."""
    if not notes.exists():
        raise NotesError(f"there's no notes repo at {notes.root}")
    if project is not None and project not in notes.projects():
        project = None
    folder = f"{project}/{CONVERSATIONS}" if project else CONVERSATIONS
    relative = f"{folder}/{when:%Y-%m-%d}.md"
    path = os.path.join(notes.root, *relative.split("/"))
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        name = f"{title(project)} conversations" if project else "Conversations"
        text = f"# {name}, {when:%A} {when.day} {when:%B %Y}"
    except (OSError, UnicodeDecodeError) as err:
        raise NotesError(f"cannot read {relative}: {err}") from None
    headings = HEADING.findall(text)
    parts: list[str] = []
    anchor = anchor_for(text, when)
    if not (carries_on and headings and headings[-1][1] == heading):
        parts.append(f"## {when:%H:%M} · {heading}")
        parts.append(f"**You:** {one_line(question)} ^{anchor}")
    else:
        parts.append(f"**You, {when:%H:%M}:** {one_line(question)} ^{anchor}")
    parts.append(f"**{who}:** {one_line(say)}")
    if answer.strip() and one_line(answer) != one_line(say):
        folded = "\n".join(f"> {line}".rstrip() for line in answer.strip().splitlines())
        parts.append(f"> [!quote]- Full answer\n{folded}")
    if proposed and project:
        parts.append(f"Proposed [decision {proposed[:4]}](../decisions/{proposed}), for review.")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text + "\n\n" + "\n\n".join(parts))
    except OSError as err:
        raise NotesError(f"cannot write {relative}: {err.strerror}") from None
    return relative, project


def write_exchange(notes: Notes, when: datetime, thread: int, project: str | None, question: str, say: str,
                   answer: str, proposed: str | None = None) -> str:
    """Add a question and Claude's answer to the day's conversation log, and return the log's path,
    relative to the notes repo. Exchanges in the same thread go under one heading, while it's the log's
    last conversation. All the text must be redacted; `say` is the spoken line and `answer` the full
    answer, which is folded away unless it adds to the spoken line. `proposed` is the file name of a
    decision the answer proposed in its project. Raises NotesError."""
    relative, project = add(notes, when, project, f"conversation {thread}", True, question, CLAUDE, say, answer,
                            proposed)
    log.info("added an exchange to %s", relative,
             extra={"event": "conversation_logged", "file": relative, "conversation": thread, "project": project})
    return relative


def write_local_exchange(notes: Notes, when: datetime, project: str | None, question: str, reply: str,
                         carries_on: bool) -> str:
    """Add a question the local language model answered itself, and its reply, to the day's
    conversation log, and return the log's path. With `carries_on` (a later turn of the same
    conversation in Home Assistant) it goes under the last local conversation's heading, while that's
    the log's last; otherwise under a new one. The text must be redacted. Raises NotesError."""
    relative, project = add(notes, when, project, LOCAL_HEADING, carries_on, question, LOCAL, reply, "")
    log.info("added the local model's exchange to %s", relative,
             extra={"event": "local_conversation_logged", "file": relative, "project": project})
    return relative


def parse(text: str, day: date, project: str | None, log_path: str = "") -> list[Exchange]:
    """The exchanges in one day's log, in the order they were added. `log_path` is the log's, relative
    to the notes repo and without .md."""
    found: list[Exchange] = []
    at = "00:00"
    question: tuple[str, str, str] | None = None  # (time, question, anchor), waiting for its answer
    answer: tuple[str, str, list[str]] | None = None  # (who, said, the full answer's lines)

    def finish() -> None:
        nonlocal question, answer
        if question and answer:
            hour, minute = (int(n) for n in question[0].split(":"))
            found.append(Exchange(datetime(day.year, day.month, day.day, hour, minute), project, question[1],
                                  answer[0], answer[1], "\n".join(answer[2]).strip(), log_path,
                                  question[2] or f"n{len(found) + 1}"))
        question = answer = None

    for line in text.splitlines():
        if heading := HEADING.match(line):
            finish()
            at = heading.group(1)
        elif asked := QUESTION.match(line):
            finish()
            question = (asked.group(1) or at, asked.group(2), asked.group(3) or "")
        elif (said := ANSWER.match(line)) and question and not answer:
            answer = (said.group(1), said.group(2), [])
        elif answer and line.startswith(">") and not line.startswith("> [!quote]"):
            answer[2].append(line[2:] if line.startswith("> ") else line[1:])
    finish()
    return found


def read_exchanges(notes: Notes, since: date) -> list[Exchange]:
    """Every exchange logged on or after `since`, in any project or none, oldest first. A log that
    can't be read is left out and logged. Raises NotesError if the projects can't be listed."""
    folders: list[tuple[str | None, str]] = [(None, CONVERSATIONS)]
    folders += [(p, f"{p}/{CONVERSATIONS}") for p in notes.projects()]
    found: list[Exchange] = []
    for project, folder in folders:
        path = os.path.join(notes.root, *folder.split("/"))
        try:
            names = os.listdir(path)
        except FileNotFoundError:
            continue
        except OSError as err:
            log.warning("cannot read %s: %s", folder, err.strerror, extra={"event": "notes_error", "reason": str(err)})
            continue
        for name in names:
            dated = FILE_DATE.match(name)
            if not dated:
                continue
            try:
                day = date.fromisoformat(dated.group(1))
            except ValueError:
                continue
            if day < since:
                continue
            try:
                with open(os.path.join(path, name), encoding="utf-8") as f:
                    found += parse(f.read(), day, project, f"{folder}/{name.removesuffix('.md')}")
            except (OSError, UnicodeDecodeError) as err:
                log.warning("cannot read %s/%s: %s", folder, name, err, extra={"event": "notes_error", "reason": str(err)})
    return sorted(found, key=lambda e: e.when)