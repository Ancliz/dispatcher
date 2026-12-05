"""The notes repo: what Claude should know about each project, kept as Markdown in git.

    <project>/state.md                   where the project stands now
    <project>/decisions/NNNN-slug.md     one decision each, with YAML frontmatter
    <project>/conversations/YYYY-MM-DD.md    what was asked and answered in the project each day
    conversations/YYYY-MM-DD.md          the same for questions in no project

A project is a top-level folder with a state.md or a decisions folder, so other folders (Obsidian's
attachments, say) are left alone.

Notes hold only redacted text, with placeholders such as <HOST-1>, so they can go to Claude as they
are; the pre-commit hook refuses real names. The Markdown files are the truth. The full-text index
in the dispatcher's data folder is built from them, and rebuilt whenever they change.
"""

import logging, os, re, sqlite3, stat, subprocess, time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import cast

import yaml

import gateway

log = logging.getLogger("dispatcher.notes")

# accepted: briefed to Claude. superseded: kept for the record. proposed: written from an answer and
# waiting for review, so not briefed until it's accepted
STATUSES = ("accepted", "superseded", "proposed")
DECISION_NAME = re.compile(r"(\d{4})-([a-z0-9]+(?:-[a-z0-9]+)*)\.md")
PROJECT_NAME = re.compile(r"[a-z0-9]+(?:[-_][a-z0-9]+)*")
FRONTMATTER = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?(.*)\Z", re.DOTALL)
WORD = re.compile(r"\w+")

# Words too common to say what a question is about; any decision would match them
STOP_WORDS = frozenset("""
a about after all also am an and any are as at be because been before but by can could did do does
for from had has have how i if in into is it its just me my no not of on or our should so than that
the their them then there these they this to up us was we were what when where which who why will
with would you your
""".split())

INDEX_SCHEMA = """
CREATE VIRTUAL TABLE decisions USING fts5(
    title, body, project UNINDEXED, name UNINDEXED, status UNINDEXED, decided UNINDEXED,
    tokenize = 'unicode61'
);
CREATE TABLE built (signature TEXT NOT NULL)
"""

GITIGNORE = """\
# Obsidian's window layout changes on every open; the rest of .obsidian is settings worth keeping
.obsidian/workspace.json
.obsidian/workspace-mobile.json"""

README = """\
# Notes

What Claude should know about each project. Only redacted text goes here: placeholders such as <HOST-1> stand for real names, which never leave the machine. The pre-commit hook refuses a commit that has a real name in it, and warns about architecture terms.

    <project>/state.md                       where the project stands now
    <project>/decisions/NNNN-slug.md         one decision each
    <project>/conversations/YYYY-MM-DD.md    what was asked and answered in the project each day, written by the dispatcher
    conversations/YYYY-MM-DD.md              the same for questions in no project

A project is any top-level folder with a state.md or a decisions folder.

A decision starts with YAML frontmatter:

    ---
    project: <project>
    date: 2026-12-04
    status: accepted        # or superseded, or proposed
    superseded_by: 0009-new-way.md   # only when superseded
    ---
    # The decision's title

Only accepted decisions are given to Claude. Superseded ones stay for the record. Proposed ones are written by the dispatcher from Claude's answers, uncommitted: accept one by setting its status to accepted (marking any decision it replaces superseded) and committing it, or delete it. Link with standard Markdown, [like this](0007-foo.md), not [[wikilinks]], so links work everywhere. Open the folder in Obsidian to read and review; edit as plain Markdown. To read a note with the real names put back:

    <dispatcher>/.venv/bin/python <dispatcher>/src/dispatcher.py restore <project>/state.md"""

HOOK = """\
#!/bin/sh
# Refuses a commit with real names in it; warns about architecture terms. Written by
# 'dispatcher.py notes init'. The dispatcher's private term list decides what counts as a name.
exec {python} {dispatcher} notes check --staged"""


# A runner-up sharing at least this share of the best project's words makes a question ambiguous
CLOSE = 0.6

# The most projects to ask about when a question is ambiguous
MOST_CANDIDATES = 3

# The folder the day's conversations are written to, one file a day: in the project's folder, or at
# the top for questions in no project
CONVERSATIONS = "conversations"
# A conversation's heading in a day's file, which gives its thread
CONVERSATION_HEADING = re.compile(r"^## \d\d:\d\d · conversation (\d+)", re.MULTILINE)


@dataclass(frozen=True)
class Inference:
    """What infer() made of a question: its project, or None and why (unclear, or ambiguous between
    `candidates`)."""
    project: str | None
    why: str  # named, notes, unclear or ambiguous
    candidates: list[str] = field(default_factory=lambda: [])


class NotesError(Exception):
    """A note couldn't be read, or isn't as described in the module docstring. Safe to log: it never
    contains a note's text."""


@dataclass(frozen=True)
class Decision:
    project: str
    name: str  # the file name, e.g. 0007-use-zigbee.md
    title: str
    decided: date
    status: str
    superseded_by: str | None
    body: str

    @property
    def number(self) -> int:
        return int(self.name[:4])


@dataclass(frozen=True)
class Hit:
    """A decision found by search: enough to brief a worker."""
    project: str
    name: str
    title: str
    decided: str
    body: str


def link_decisions(text: str, names: list[str]) -> str:
    """Make each mention of a decision by number, like "decision 0001", a link to its file, unless
    it's already a link."""
    by_number = {n[:4]: n for n in names if DECISION_NAME.fullmatch(n)}

    def link(m: re.Match[str]) -> str:
        name = by_number.get(m.group(2).zfill(4))
        return f"[{m.group(1)} {m.group(2)}]({name})" if name else m.group()
    return re.sub(r"(?<!\[)\b([Dd]ecisions?) (\d{1,4})\b(?!\]|\()", link, text)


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


# A placeholder such as <HOST-1>: one word when matching a question to a project
PLACEHOLDER_WORD = re.compile(r"<([A-Z][A-Z0-9_]*-\d+)>")


def words(text: str) -> set[str]:
    """The words that say what `text` is about: placeholders whole, and other words of four letters
    or more that aren't too common to mean anything, lowercased."""
    found = {m.group(1).lower() for m in PLACEHOLDER_WORD.finditer(text)}
    rest = PLACEHOLDER_WORD.sub(" ", text).lower()
    return found | {w for w in WORD.findall(rest) if len(w) >= 4 and not w.isdigit() and w not in STOP_WORDS}


def named(project: str, text: str) -> bool:
    """Whether `text` names the project: its folder name as one word or split, so homelab, home lab,
    home-lab and home_lab all name "homelab" or "home-lab"."""
    joined = re.sub(r"[-_]", "", project)
    tokens = [w.lower() for w in WORD.findall(text.replace("_", " "))]
    return any("".join(tokens[i:i + n]) == joined for n in (1, 2, 3) for i in range(len(tokens) - n + 1))


def search_query(text: str) -> str | None:
    """An FTS5 query matching any of the words in `text` but the most common, each quoted so nothing in
    it is read as query syntax. None if there are no words left."""
    words = list(dict.fromkeys(w.lower() for w in WORD.findall(text) if w.lower() not in STOP_WORDS))
    return " OR ".join(f'"{w}"' for w in words) if words else None


class Notes:
    """The notes repo at `root`, with its index in `index_path`."""

    def __init__(self, root: str, index_path: str):
        self.root = root
        self.index_path = index_path
        self.vocabularies: tuple[str, dict[str, set[str]]] | None = None  # (signature, words by project)

    @property
    def projects_dir(self) -> str:
        """Where the project folders are: the top of the notes repo."""
        return self.root

    def exists(self) -> bool:
        return os.path.isdir(self.projects_dir)

    def projects(self) -> list[str]:
        """The projects, by folder name: the top-level folders with a state.md or a decisions folder.
        Folders that aren't valid project names (hidden ones such as .obsidian) and the conversation
        logs are skipped."""
        try:
            names = os.listdir(self.projects_dir)
        except FileNotFoundError:
            return []
        except OSError as err:
            raise NotesError(f"cannot read {self.projects_dir}: {err.strerror}") from None
        return sorted(n for n in names if PROJECT_NAME.fullmatch(n) and n != CONVERSATIONS
                      and (os.path.isfile(os.path.join(self.projects_dir, n, "state.md"))
                           or os.path.isdir(os.path.join(self.projects_dir, n, "decisions"))))

    def check_project(self, project: str) -> None:
        if project not in self.projects():
            raise NotesError(f"there's no project {project!r} in {self.projects_dir}")

    def state(self, project: str) -> str:
        """The project's state.md, or "" if it has none."""
        self.check_project(project)
        try:
            with open(os.path.join(self.projects_dir, project, "state.md"), encoding="utf-8") as f:
                return f.read()
        except FileNotFoundError:
            return ""
        except (OSError, UnicodeDecodeError) as err:
            raise NotesError(f"cannot read {project}/state.md: {err}") from None

    def decision_files(self, project: str) -> list[str]:
        folder = os.path.join(self.projects_dir, project, "decisions")
        try:
            return sorted(n for n in os.listdir(folder) if n.endswith(".md"))
        except FileNotFoundError:
            return []
        except OSError as err:
            raise NotesError(f"cannot read {project}/decisions: {err.strerror}") from None

    def decisions(self, project: str) -> list[Decision]:
        """Every decision in a project, oldest first. Raises NotesError on the first bad one."""
        self.check_project(project)
        found: list[Decision] = []
        for name in self.decision_files(project):
            try:
                with open(os.path.join(self.projects_dir, project, "decisions", name), encoding="utf-8") as f:
                    text = f.read()
            except (OSError, UnicodeDecodeError) as err:
                raise NotesError(f"cannot read {project}/decisions/{name}: {err}") from None
            found.append(parse_decision(project, name, text))
        return found

    def current_signature(self) -> str:
        """Changes whenever a state.md or decision file is added, removed or edited."""
        parts: list[str] = []
        for project in self.projects():
            paths = [os.path.join(project, "state.md"), *(os.path.join(project, "decisions", n) for n in self.decision_files(project))]
            for path in paths:
                try:
                    st = os.stat(os.path.join(self.projects_dir, path))
                except OSError:
                    continue
                parts.append(f"{path}:{st.st_mtime_ns}:{st.st_size}")
        return "\n".join(parts)

    def vocabulary(self) -> dict[str, set[str]]:
        """Each project's words (see words()), from its state.md and accepted decisions. Read again
        only when a note changes."""
        signature = self.current_signature()
        if self.vocabularies is not None and self.vocabularies[0] == signature:
            return self.vocabularies[1]
        found: dict[str, set[str]] = {}
        for project in self.projects():
            text = [self.state(project), *(d.body for d in self.decisions(project) if d.status == "accepted")]
            found[project] = words("\n".join(text))
        self.vocabularies = (signature, found)
        return found

    def infer(self, text: str) -> Inference:
        """Which project a question seems to be about. A project named in the question wins. Otherwise
        the project sharing the most words with the question (a placeholder counts twice: it's
        specific), if it shares at least two. When two or more projects are named, or the runner-up
        shares at least CLOSE as much, it's ambiguous: no project, and the candidates to ask about,
        best first. `text` should be redacted, like the notes."""
        named_here = [p for p in self.projects() if named(p, text)]
        if len(named_here) == 1:
            return Inference(named_here[0], "named")
        if len(named_here) > 1:
            return Inference(None, "ambiguous", named_here[:MOST_CANDIDATES])
        asked = words(text)
        scores: list[tuple[int, str]] = []
        for project, vocabulary in self.vocabulary().items():
            shared = asked & vocabulary
            score = sum(2 if PLACEHOLDER_WORD.fullmatch(f"<{w.upper()}>") else 1 for w in shared)
            if score >= 2:
                scores.append((score, project))
        scores.sort(key=lambda pair: (-pair[0], pair[1]))
        if not scores:
            return Inference(None, "unclear")
        close = [project for score, project in scores if score >= scores[0][0] * CLOSE]
        if len(close) > 1:
            return Inference(None, "ambiguous", close[:MOST_CANDIDATES])
        return Inference(scores[0][1], "notes")

    def index(self) -> sqlite3.Connection:
        """The index, rebuilt first if any decision changed since it was built. Raises NotesError if a
        decision is malformed; the old index is kept until it's fixed."""
        signature = self.current_signature()
        os.makedirs(os.path.dirname(self.index_path) or ".", exist_ok=True)
        db = sqlite3.connect(self.index_path)
        try:
            built = db.execute("SELECT signature FROM built").fetchone()
        except sqlite3.Error:
            built = None
        if built is not None and built[0] == signature:
            return db
        db.close()
        self.rebuild(signature)
        return sqlite3.connect(self.index_path)

    def rebuild(self, signature: str | None = None) -> int:
        """Build the index from scratch, in a new file swapped in at the end. Returns the number of
        decisions indexed."""
        began = time.monotonic()
        signature = self.current_signature() if signature is None else signature
        everything = [d for project in self.projects() for d in self.decisions(project)]
        os.makedirs(os.path.dirname(self.index_path) or ".", exist_ok=True)
        temp = self.index_path + ".tmp"
        if os.path.exists(temp):
            os.remove(temp)
        db = sqlite3.connect(temp)
        try:
            db.executescript(INDEX_SCHEMA)
            db.executemany("INSERT INTO decisions (title, body, project, name, status, decided) VALUES (?, ?, ?, ?, ?, ?)",
                           [(d.title, d.body, d.project, d.name, d.status, d.decided.isoformat()) for d in everything])
            db.execute("INSERT INTO built (signature) VALUES (?)", [signature])
            db.commit()
        finally:
            db.close()
        os.replace(temp, self.index_path)
        accepted = sum(1 for d in everything if d.status == "accepted")
        seconds = round(time.monotonic() - began, 3)
        # Counts only: titles and bodies never go in the log
        log.info("indexed %d decision(s) in %d project(s), %d accepted, in %.2f s", len(everything),
                 len(self.projects()), accepted, seconds,
                 extra={"event": "notes_indexed", "decisions": len(everything), "accepted": accepted,
                        "projects": len(self.projects()), "seconds": seconds})
        return len(everything)

    def write_decision(self, project: str, title: str, body: str, supersedes: str | None, source: str,
                       today: date) -> str:
        """Write a proposed decision as the project's next file, and return its name. `title` and
        `body` must be redacted. `supersedes` is the number of a decision it would replace, linked but
        left as it is: marking it superseded is part of the review. Raises NotesError."""
        self.check_project(project)
        folder = os.path.join(self.projects_dir, project, "decisions")
        existing = self.decision_files(project)
        replaced = next((n for n in existing if supersedes and n.startswith(f"{supersedes}-")), None)
        slug = "-".join(w for w in (re.sub(r"[^a-z0-9]", "", w.lower()) for w in WORD.findall(title)) if w)[:60].strip("-")
        number = max((int(n[:4]) for n in existing if DECISION_NAME.fullmatch(n)), default=0) + 1
        name = f"{number:04d}-{slug or 'decision'}.md"
        front = {"project": project, "date": today, "status": "proposed", "proposed_by": source}
        if replaced:
            front["supersedes"] = replaced
        body = link_decisions(body.strip(), existing)
        text = f"---\n{yaml.safe_dump(front, sort_keys=False, allow_unicode=True)}---\n# {title.strip()}\n\n{body}"
        if replaced:
            text += f"\n\nThis would replace [decision {replaced[:4]}]({replaced}); if you accept it, mark that one superseded."
        parse_decision(project, name, text)  # never write one that can't be read back
        try:
            os.makedirs(folder, exist_ok=True)
            # "x" so two answers at once can't both take the same number unnoticed
            with open(os.path.join(folder, name), "x", encoding="utf-8") as f:
                f.write(text)
        except OSError as err:
            raise NotesError(f"cannot write {project}/decisions/{name}: {err.strerror}") from None
        log.info("proposed %s/decisions/%s for review", project, name,
                 extra={"event": "memory_proposed", "project": project, "decision": name, "supersedes": replaced})
        return name

    def create_project(self, name: str) -> tuple[str, bool]:
        """Make a project from its name as said, with a state.md to start it off. Returns its folder
        name, and False if it was already there. `name` must be redacted. Raises NotesError if the name
        has no letters or digits, or the folder can't be made."""
        folder = project_folder(name)
        if folder is None:
            raise NotesError("a project name needs letters or digits")
        if not self.exists():
            raise NotesError(f"there's no notes repo at {self.root}")
        if folder in self.projects():
            return folder, False
        title = " ".join(w.capitalize() for w in folder.split("-"))
        try:
            os.makedirs(os.path.join(self.projects_dir, folder), exist_ok=True)
            with open(os.path.join(self.projects_dir, folder, "state.md"), "x", encoding="utf-8") as f:
                f.write(f"# {title}\n\nWhat this project is, and where it stands now.")
        except FileExistsError:
            return folder, False
        except OSError as err:
            raise NotesError(f"cannot make the project {folder}: {err.strerror}") from None
        log.info("made the project %s", folder, extra={"event": "project_made", "project": folder})
        return folder, True

    def write_exchange(self, when: datetime, thread: int, project: str | None, question: str, say: str,
                       answer: str, proposed: str | None = None) -> str:
        """Add a question and its answer to the day's conversation log, and return the log's path,
        relative to the notes repo: <project>/conversations/YYYY-MM-DD.md for a question in a
        project, or conversations/YYYY-MM-DD.md for one without (or whose project has gone).
        Exchanges in the same thread go under one heading, while it's the log's last conversation.
        All the text must be redacted; `say` is the spoken line and `answer` the full answer, which is
        folded away unless it adds to the spoken line. `proposed` is the file name of a decision the
        answer proposed in its project. Raises NotesError."""
        if not self.exists():
            raise NotesError(f"there's no notes repo at {self.root}")
        if project is not None and project not in self.projects():
            project = None
        folder = f"{project}/{CONVERSATIONS}" if project else CONVERSATIONS
        relative = f"{folder}/{when:%Y-%m-%d}.md"
        path = os.path.join(self.root, *relative.split("/"))
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read()
        except FileNotFoundError:
            title = " ".join(w.capitalize() for w in project.split("-")) + " conversations" if project else "Conversations"
            text = f"# {title}, {when:%A} {when.day} {when:%B %Y}"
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

    def proposed(self) -> list[Decision]:
        """Every decision waiting for review, oldest first."""
        return [d for p in self.projects() for d in self.decisions(p) if d.status == "proposed"]

    def search(self, project: str, text: str, limit: int = 5) -> list[Hit]:
        """The project's accepted decisions that best match `text`, best first. Superseded decisions
        are never returned. `text` should be redacted, like the notes, so placeholders match."""
        self.check_project(project)
        query = search_query(text)
        if query is None:
            return []
        db = self.index()
        try:
            rows = db.execute(
                "SELECT project, name, title, decided, body FROM decisions WHERE decisions MATCH ? "
                "AND project = ? AND status = 'accepted' ORDER BY bm25(decisions, 4.0, 1.0) LIMIT ?",
                (query, project, limit)).fetchall()
        finally:
            db.close()
        hits = [Hit(*row) for row in rows]
        log.info("found %d decision(s) in %s", len(hits), project,
                 extra={"event": "notes_searched", "project": project, "hits": len(hits)})
        return hits


# The most of one decision put in a brief, in characters; a long one is cut, with a note saying so
DECISION_CHARS = 2000


@dataclass(frozen=True)
class Brief:
    """What a worker is told about a project: `background` (cached, the same for every question until
    state.md changes) and `text` (the relevant decisions, then the question)."""
    background: str | None
    text: str
    decisions: int


def brief(project: str, state: str, hits: list[Hit], question: str) -> Brief:
    """Put a project's state, its decisions that match the question, and the question together."""
    background = None
    if state.strip():
        background = f"Background on the project {project}, as it stands now:\n\n{state.strip()}"
    parts: list[str] = []
    if hits:
        decisions: list[str] = []
        for hit in hits:
            body = hit.body.strip()
            if len(body) > DECISION_CHARS:
                body = body[:DECISION_CHARS].rstrip() + "\n\n(cut short)"
            decisions.append(f"Decision {hit.name[:4]}, made {hit.decided}:\n\n{body}")
        parts.append(f"Decisions made before in {project} that may bear on this:\n\n" + "\n\n---\n\n".join(decisions))
    if background is None and not parts:
        return Brief(None, question, 0)
    parts.append(f"The question:\n\n{question}")
    return Brief(background, "\n\n===\n\n".join(parts), len(hits))


@dataclass(frozen=True)
class Finding:
    """What the check found in one file: real names (refused) and architecture terms (a warning)."""
    path: str
    identifiers: dict[str, str]  # the placeholder it would get -> the name, shown only on this machine
    architecture: list[str]


def check(gw: gateway.Gateway, files: Iterable[tuple[str, str]]) -> list[Finding]:
    """Run the gateway over each (path, text) without saving anything: a note must already be
    redacted. The folder and file names are checked too, as words, since they end up in briefs.
    Architecture terms in a conversation log aren't reported: each was approved when it was sent."""
    found: list[Finding] = []
    for path, text in files:
        words = re.sub(r"\.md$|[/\\]", " ", path)
        out = gw.redact(f"{words}\n{text}", save=False)
        architecture = [] if conversation_log(path) else out.architecture
        if out.replaced or architecture:
            found.append(Finding(path, out.replaced, architecture))
    return found


def conversation_log(path: str) -> bool:
    """Whether `path`, relative to the notes repo or not, is a day's conversation log."""
    parts = re.split(r"[/\\]", os.path.normpath(path))
    return len(parts) >= 2 and parts[-2] == CONVERSATIONS


def project_folder(name: str) -> str | None:
    """The folder for a project called `name`: its words in lower case, joined with "-". None if it
    has no letters or digits."""
    folder = "-".join(re.findall(r"[a-z0-9]+", name.lower()))
    return folder if PROJECT_NAME.fullmatch(folder) else None


def one_line(text: str) -> str:
    """`text` on one line, for the log's question and spoken line."""
    return " ".join(text.split())


def staged_notes(repo: str) -> list[tuple[str, str]]:
    """The Markdown files staged in `repo`, as (path, staged text)."""
    names = subprocess.run(["git", "-C", repo, "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"],
                           check=True, capture_output=True).stdout.decode().split("\0")
    files: list[tuple[str, str]] = []
    for name in names:
        if name.endswith(".md"):
            blob = subprocess.run(["git", "-C", repo, "show", f":{name}"], check=True, capture_output=True).stdout
            files.append((name, blob.decode("utf-8", errors="replace")))
    return files


def init(root: str, python: str, dispatcher: str) -> list[str]:
    """Make `root` a notes repo: git, the folders, a README, a .gitignore and the pre-commit hook.
    Leaves anything already there alone, except the hook, which is rewritten. Commits nothing.
    Returns what was made."""
    made: list[str] = []
    os.makedirs(root, exist_ok=True)
    if not os.path.isdir(os.path.join(root, ".git")):
        subprocess.run(["git", "init", "-q", root], check=True)
        made.append("a git repo")
    for name, content in [("README.md", README), (".gitignore", GITIGNORE)]:
        path = os.path.join(root, name)
        if not os.path.exists(path):
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            made.append(name)
    hooks = subprocess.run(["git", "-C", root, "rev-parse", "--git-path", "hooks"], check=True,
                           capture_output=True, text=True).stdout.strip()
    hook = os.path.join(hooks if os.path.isabs(hooks) else os.path.join(root, hooks), "pre-commit")
    os.makedirs(os.path.dirname(hook), exist_ok=True)
    with open(hook, "w", encoding="utf-8") as f:
        f.write(HOOK.format(python=python, dispatcher=dispatcher))
    os.chmod(hook, os.stat(hook).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    made.append("the pre-commit hook")
    return made