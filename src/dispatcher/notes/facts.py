"""Facts: things the household asked to be remembered ("remember the shed key is under the pot"), one
dated line each, in <project>/facts.md for a fact in a project, or facts.md at the top for one in none.
Like every note they're redacted, and left uncommitted for review. Each ends in an anchor, an Obsidian
block id, so a link can point at it, and that makes its id: homelab/facts#f202612150905.

    # Facts

    Things the household asked to be remembered, newest last.

    - 2026-12-15 09:05: The shed key is under the pot. ^f202612150905"""

import logging, os, re
from dataclasses import dataclass
from datetime import datetime

from dispatcher.notes import NotesError
from dispatcher.notes.repo import FACTS, Notes, title

log = logging.getLogger("dispatcher.notes")

FACT_LINE = re.compile(r"^- (\d{4}-\d\d-\d\d) (\d\d:\d\d): (.*?) \^(f\d{12}(?:-\d+)?)$")


@dataclass(frozen=True)
class Fact:
    """One fact, redacted. `file` is its facts.md, relative to the repo, without .md."""
    when: datetime
    project: str | None
    text: str
    file: str
    anchor: str

    @property
    def id(self) -> str:
        return f"{self.file}#{self.anchor}"


def facts_file(project: str | None) -> str:
    """The facts file for `project`, relative to the repo."""
    return f"{project}/{FACTS}" if project else FACTS


def parse(text: str, project: str | None, file: str) -> list[Fact]:
    found: list[Fact] = []
    for line in text.splitlines():
        m = FACT_LINE.match(line)
        if m:
            try:
                when = datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}")
            except ValueError:
                continue
            found.append(Fact(when, project, m.group(3), file, m.group(4)))
    return found


def read(notes: Notes, project: str | None) -> list[Fact]:
    """The facts in one facts file, oldest first; none if there's no file. Raises NotesError."""
    relative = facts_file(project)
    try:
        with open(os.path.join(notes.root, *relative.split("/")), encoding="utf-8") as f:
            return parse(f.read(), project, relative.removesuffix(".md"))
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError) as err:
        raise NotesError(f"cannot read {relative}: {err}") from None


def every(notes: Notes) -> list[Fact]:
    """Every fact, in any project or none, oldest first. Raises NotesError."""
    found = read(notes, None)
    for project in notes.projects():
        found += read(notes, project)
    return sorted(found, key=lambda f: f.when)


def write(notes: Notes, when: datetime, project: str | None, text: str) -> Fact:
    """Add a fact, which must be redacted, to its facts file, making the file if there's none. A
    project that's gone means no project. Raises NotesError."""
    text = " ".join(text.split())
    if not text:
        raise NotesError("there's no fact to remember")
    if not notes.exists():
        raise NotesError(f"there's no notes repo at {notes.root}")
    if project is not None and project not in notes.projects():
        project = None
    relative = facts_file(project)
    path = os.path.join(notes.root, *relative.split("/"))
    try:
        with open(path, encoding="utf-8") as f:
            current = f.read()
    except FileNotFoundError:
        name = f"{title(project)} facts" if project else "Facts"
        current = f"# {name}\n\nThings the household asked to be remembered, newest last."
    except (OSError, UnicodeDecodeError) as err:
        raise NotesError(f"cannot read {relative}: {err}") from None
    taken = {m.group(4) for line in current.splitlines() if (m := FACT_LINE.match(line))}
    base = f"f{when:%Y%m%d%H%M}"
    anchor = next(a for a in (base, *(f"{base}-{n}" for n in range(2, 1000))) if a not in taken)
    line = f"- {when:%Y-%m-%d %H:%M}: {text} ^{anchor}"
    # A list's lines go together, so the first fact is after a blank line and the rest straight after
    joined = f"{current.rstrip()}\n{line}" if taken else f"{current.rstrip()}\n\n{line}"
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(joined)
    except OSError as err:
        raise NotesError(f"cannot write {relative}: {err.strerror}") from None
    fact = Fact(when.replace(second=0, microsecond=0), project, text, relative.removesuffix(".md"), anchor)
    log.info("remembered a fact in %s", relative, extra={"event": "fact_remembered", "project": project, "file": relative})
    return fact


def remove(notes: Notes, fact: Fact) -> bool:
    """Take a fact out of its file. Returns False if it isn't there any more. Raises NotesError."""
    relative = f"{fact.file}.md"
    path = os.path.join(notes.root, *relative.split("/"))
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().split("\n")
    except FileNotFoundError:
        return False
    except (OSError, UnicodeDecodeError) as err:
        raise NotesError(f"cannot read {relative}: {err}") from None
    kept = [line for line in lines if not ((m := FACT_LINE.match(line)) and m.group(4) == fact.anchor)]
    if len(kept) == len(lines):
        return False
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(kept))
    except OSError as err:
        raise NotesError(f"cannot write {relative}: {err.strerror}") from None
    log.info("forgot a fact in %s", relative, extra={"event": "fact_forgotten", "project": fact.project, "file": relative})
    return True