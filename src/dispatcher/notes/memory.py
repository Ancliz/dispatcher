"""Memory: every note as one kind of item to search and read, whatever wrote it. That's each project's
state.md, its decisions, the Claude Code session notes and every exchange in the conversation logs.

An item's id is where it is in the notes repo, without .md, so it's also a link target:

    homelab/state                                  a project's state.md
    homelab/decisions/0003-move-backups            a decision
    homelab/sessions/2026-12-14-1030-slow-backups  a session note (sessions/... in no project)
    homelab/conversations/2026-12-05#e0905         one exchange in a day's log (conversations/... in none)"""

import logging, os, re
from dataclasses import dataclass
from datetime import date, datetime

import yaml

from dispatcher.notes import NotesError
from dispatcher.notes.conversations import read_exchanges
from dispatcher.notes.decisions import FRONTMATTER
from dispatcher.notes.repo import SESSION_NAME, SESSIONS, Notes, title

log = logging.getLogger("dispatcher.notes")

KINDS = ("state", "decision", "session", "exchange")


@dataclass(frozen=True)
class Item:
    """One note, redacted as the notes are. `at` is its date, or date and time, in ISO form, for
    sorting and filtering by date. `status` is a decision's (accepted, proposed or superseded), or who
    answered an exchange (Claude or Local model); "" otherwise."""
    kind: str
    id: str
    project: str | None
    at: str
    title: str
    body: str
    status: str = ""


def heading(text: str) -> str:
    """A note's first "# " heading, or ""."""
    m = re.search(r"^# (.+)$", text, re.MULTILINE)
    return m.group(1).strip() if m else ""


def without_heading(text: str) -> str:
    """`text` without its first "# " heading, which is the item's title."""
    return re.sub(r"^# .+$\n?", "", text.strip(), count=1, flags=re.MULTILINE).strip()


def session(where: str, name: str, text: str, project: str | None) -> Item:
    """A session note's item. Its date is its file name's; a note that isn't as the claude_code
    plugin writes it is still an item, with what can be read of it."""
    body = text
    m = FRONTMATTER.match(text)
    if m:
        try:
            yaml.safe_load(m.group(1))
            body = m.group(2)
        except yaml.YAMLError:
            pass
    stamp = datetime.strptime(name[:15], "%Y-%m-%d-%H%M")
    return Item("session", f"{where}/{name.removesuffix('.md')}", project, stamp.isoformat(timespec="minutes"),
                heading(body) or name.removesuffix(".md"), without_heading(body))


def sessions(notes: Notes, project: str | None) -> list[Item]:
    where = f"{project}/{SESSIONS}" if project else SESSIONS
    folder = os.path.join(notes.root, *where.split("/"))
    try:
        names = sorted(n for n in os.listdir(folder) if SESSION_NAME.fullmatch(n))
    except FileNotFoundError:
        return []
    except OSError as err:
        raise NotesError(f"cannot read {where}: {err.strerror}") from None
    found: list[Item] = []
    for name in names:
        try:
            with open(os.path.join(folder, name), encoding="utf-8") as f:
                found.append(session(where, name, f.read(), project))
        except (OSError, UnicodeDecodeError, ValueError) as err:
            log.warning("cannot read %s/%s: %s", where, name, err, extra={"event": "notes_error", "reason": str(err)})
    return found


def items(notes: Notes) -> list[Item]:
    """Every item in the notes. Raises NotesError if a decision is malformed, as Notes.decisions does."""
    found: list[Item] = []
    for project in notes.projects():
        state = notes.state(project).strip()
        if state:
            changed = date.fromtimestamp(os.stat(os.path.join(notes.root, project, "state.md")).st_mtime)
            found.append(Item("state", f"{project}/state", project, changed.isoformat(),
                              heading(state) or f"{title(project)}: where it stands", without_heading(state)))
        found += [Item("decision", f"{project}/decisions/{d.name.removesuffix('.md')}", project, d.decided.isoformat(),
                       d.title, without_heading(d.body), d.status) for d in notes.decisions(project)]
        found += sessions(notes, project)
    found += sessions(notes, None)
    for e in read_exchanges(notes, date.min):
        body = e.said if not e.full else f"{e.said}\n\n{e.full}"
        found.append(Item("exchange", e.id, e.project, e.when.isoformat(timespec="minutes"), e.question, body, e.who))
    return found