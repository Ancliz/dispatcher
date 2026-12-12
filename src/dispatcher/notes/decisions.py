"""A decision file, <project>/decisions/NNNN-slug.md: one decision, with YAML frontmatter saying its
project, date and status."""

import re
from dataclasses import dataclass
from datetime import date
from typing import cast

import yaml

from dispatcher.notes import NotesError

# accepted: briefed to Claude. superseded: kept for the record. proposed: written from an answer and
# waiting for review, so not briefed until it's accepted
STATUSES = ("accepted", "superseded", "proposed")
DECISION_NAME = re.compile(r"(\d{4})-([a-z0-9]+(?:-[a-z0-9]+)*)\.md")
FRONTMATTER = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?(.*)\Z", re.DOTALL)


@dataclass(frozen=True)
class Decision:
    project: str
    name: str  # the file name, e.g. 0007-use-zigbee.md
    title: str
    decided: date
    status: str
    superseded_by: str | None
    body: str


def parse_decision(project: str, name: str, text: str) -> Decision:
    """A decision from its file. Raises NotesError if the name or frontmatter is wrong."""
    named = DECISION_NAME.fullmatch(name)
    if not named:
        raise NotesError(f"{project}/decisions/{name}: decision files are named like 0007-short-slug.md")
    m = FRONTMATTER.match(text)
    if not m:
        raise NotesError(f"{project}/decisions/{name}: it must start with YAML frontmatter between --- lines")
    try:
        loaded: object = yaml.safe_load(m.group(1))
    except yaml.YAMLError as err:
        raise NotesError(f"{project}/decisions/{name}: the frontmatter isn't valid YAML: {err}") from None
    if not isinstance(loaded, dict):
        raise NotesError(f"{project}/decisions/{name}: the frontmatter must be a mapping")
    front = cast(dict[object, object], loaded)
    where = f"{project}/decisions/{name}"
    if front.get("project") != project:
        raise NotesError(f"{where}: 'project' must be {project!r}, the folder it's in")
    decided = front.get("date")
    if not isinstance(decided, date):
        raise NotesError(f"{where}: 'date' must be a date like 2026-12-04")
    status = front.get("status")
    if status not in STATUSES:
        raise NotesError(f"{where}: 'status' must be {' or '.join(STATUSES)}")
    superseded_by = front.get("superseded_by")
    if superseded_by is not None and (not isinstance(superseded_by, str) or not DECISION_NAME.fullmatch(superseded_by)):
        raise NotesError(f"{where}: 'superseded_by' must be a decision's file name, like 0009-new-way.md")
    if status == "superseded" and superseded_by is None:
        raise NotesError(f"{where}: a superseded decision needs 'superseded_by'")
    body = m.group(2).strip()
    heading = re.match(r"#\s+(.+)", body)
    title = heading.group(1).strip() if heading else named.group(2).replace("-", " ")
    return Decision(project, name, title, decided, str(status), superseded_by, body)


def link_decisions(text: str, names: list[str]) -> str:
    """Make each mention of a decision by number, like "decision 0001", a link to its file, unless
    it's already a link."""
    by_number = {n[:4]: n for n in names if DECISION_NAME.fullmatch(n)}

    def link(m: re.Match[str]) -> str:
        name = by_number.get(m.group(2).zfill(4))
        return f"[{m.group(1)} {m.group(2)}]({name})" if name else m.group()
    return re.sub(r"(?<!\[)\b([Dd]ecisions?) (\d{1,4})\b(?!\]|\()", link, text)