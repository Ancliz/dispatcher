"""The day's conversation logs: each question and its answer, added as it's answered, to
<project>/conversations/YYYY-MM-DD.md for a question in a project, or conversations/YYYY-MM-DD.md for
one in none. Exchanges in the same thread go under one heading."""

import logging, os, re
from datetime import datetime

from dispatcher.notes import NotesError
from dispatcher.notes.repo import CONVERSATIONS, Notes, title

log = logging.getLogger("dispatcher.notes")

# A conversation's heading in a day's file, which gives its thread
CONVERSATION_HEADING = re.compile(r"^## \d\d:\d\d · conversation (\d+)", re.MULTILINE)


def one_line(text: str) -> str:
    """`text` on one line, for the log's question and spoken line."""
    return " ".join(text.split())


def conversation_log(path: str) -> bool:
    """Whether `path`, relative to the notes repo or not, is a day's conversation log."""
    parts = re.split(r"[/\\]", os.path.normpath(path))
    return len(parts) >= 2 and parts[-2] == CONVERSATIONS


def write_exchange(notes: Notes, when: datetime, thread: int, project: str | None, question: str, say: str,
                   answer: str, proposed: str | None = None) -> str:
    """Add a question and its answer to the day's conversation log, and return the log's path,
    relative to the notes repo. A question whose project has gone goes in the log for no project.
    Exchanges in the same thread go under one heading, while it's the log's last conversation. All
    the text must be redacted; `say` is the spoken line and `answer` the full answer, which is folded
    away unless it adds to the spoken line. `proposed` is the file name of a decision the answer
    proposed in its project. Raises NotesError."""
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
        heading = f"{title(project)} conversations" if project else "Conversations"
        text = f"# {heading}, {when:%A} {when.day} {when:%B %Y}"
    except (OSError, UnicodeDecodeError) as err:
        raise NotesError(f"cannot read {relative}: {err}") from None
    headings = CONVERSATION_HEADING.findall(text)
    parts: list[str] = []
    if not headings or int(headings[-1]) != thread:
        parts.append(f"## {when:%H:%M} · conversation {thread}")
        parts.append(f"**You:** {one_line(question)}")
    else:
        parts.append(f"**You, {when:%H:%M}:** {one_line(question)}")
    parts.append(f"**Claude:** {one_line(say)}")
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
    log.info("added an exchange to %s", relative,
             extra={"event": "conversation_logged", "file": relative, "conversation": thread, "project": project})
    return relative