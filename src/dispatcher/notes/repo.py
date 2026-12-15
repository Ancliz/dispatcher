"""Notes: the notes repo's projects and what's in them, and what the dispatcher and its plugins write
there besides conversation logs: new projects, decisions proposed by answers, and session notes and
revised states from working sessions."""

import logging, os, re
from datetime import date, datetime

import yaml

from dispatcher.notes import NotesError
from dispatcher.notes.decisions import DECISION_NAME, Decision, link_decisions, parse_decision
from dispatcher.notes.inference import WORD, words

log = logging.getLogger("dispatcher.notes")

PROJECT_NAME = re.compile(r"[a-z0-9]+(?:[-_][a-z0-9]+)*")

# The folder the day's conversations are written to, one file a day: in the project's folder, or at
# the top for questions in no project
CONVERSATIONS = "conversations"
# The folder a project's session notes are written to, one file a session
SESSIONS = "sessions"
SESSION_NAME = re.compile(r"\d{4}-\d\d-\d\d-\d{4}(?:-[a-z0-9-]+)?\.md")
# The file facts are kept in (see facts.py): in the project's folder, or at the top for no project
FACTS = "facts.md"


def project_folder(name: str) -> str | None:
    """The folder for a project called `name`: its words in lower case, joined with "-". None if it
    has no letters or digits."""
    folder = "-".join(re.findall(r"[a-z0-9]+", name.lower()))
    return folder if PROJECT_NAME.fullmatch(folder) else None


def slug(heading: str) -> str:
    """A file name's words from a heading: lower case, joined with "-", at most 60 characters."""
    return "-".join(w for w in (re.sub(r"[^a-z0-9]", "", w.lower()) for w in WORD.findall(heading)) if w)[:60].strip("-")


def title(folder: str) -> str:
    """A project's folder name as a title: home-lab is Home Lab."""
    return " ".join(w.capitalize() for w in folder.split("-"))


class Notes:
    """The notes repo at `root`."""

    def __init__(self, root: str):
        self.root = root
        self.vocabularies: tuple[str, dict[str, set[str]]] | None = None  # (signature, words by project)

    def exists(self) -> bool:
        return os.path.isdir(self.root)

    def projects(self) -> list[str]:
        """The projects, by folder name: the top-level folders with a state.md or a decisions folder.
        Folders that aren't valid project names (hidden ones such as .obsidian) and the conversation
        logs are skipped."""
        try:
            names = os.listdir(self.root)
        except FileNotFoundError:
            return []
        except OSError as err:
            raise NotesError(f"cannot read {self.root}: {err.strerror}") from None
        return sorted(n for n in names if PROJECT_NAME.fullmatch(n) and n not in (CONVERSATIONS, SESSIONS)
                      and (os.path.isfile(os.path.join(self.root, n, "state.md"))
                           or os.path.isdir(os.path.join(self.root, n, "decisions"))))

    def check_project(self, project: str) -> None:
        if project not in self.projects():
            raise NotesError(f"there's no project {project!r} in {self.root}")

    def state(self, project: str) -> str:
        """The project's state.md, or "" if it has none."""
        self.check_project(project)
        try:
            with open(os.path.join(self.root, project, "state.md"), encoding="utf-8") as f:
                return f.read()
        except FileNotFoundError:
            return ""
        except (OSError, UnicodeDecodeError) as err:
            raise NotesError(f"cannot read {project}/state.md: {err}") from None

    def decision_files(self, project: str) -> list[str]:
        folder = os.path.join(self.root, project, "decisions")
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
                with open(os.path.join(self.root, project, "decisions", name), encoding="utf-8") as f:
                    text = f.read()
            except (OSError, UnicodeDecodeError) as err:
                raise NotesError(f"cannot read {project}/decisions/{name}: {err}") from None
            found.append(parse_decision(project, name, text))
        return found

    def proposed(self) -> list[Decision]:
        """Every decision waiting for review, oldest first."""
        return [d for p in self.projects() for d in self.decisions(p) if d.status == "proposed"]

    def signature(self) -> str:
        """Changes whenever a state.md or decision file is added, removed or edited."""
        parts: list[str] = []
        for project in self.projects():
            paths = [os.path.join(project, "state.md"), *(os.path.join(project, "decisions", n) for n in self.decision_files(project))]
            for path in paths:
                try:
                    st = os.stat(os.path.join(self.root, path))
                except OSError:
                    continue
                parts.append(f"{path}:{st.st_mtime_ns}:{st.st_size}")
        return "\n".join(parts)

    def memory_signature(self) -> str:
        """Changes whenever any note is added, removed or edited: signature() and the session notes,
        conversation logs and facts, in the projects and outside them."""
        parts = [self.signature()]
        for where in [*(f"{p}/{FACTS}" for p in self.projects()), FACTS]:
            try:
                st = os.stat(os.path.join(self.root, *where.split("/")))
            except OSError:
                continue
            parts.append(f"{where}:{st.st_mtime_ns}:{st.st_size}")
        for where in [*(f"{p}/{f}" for p in self.projects() for f in (SESSIONS, CONVERSATIONS)), SESSIONS, CONVERSATIONS]:
            folder = os.path.join(self.root, *where.split("/"))
            try:
                names = sorted(os.listdir(folder))
            except OSError:
                continue
            for name in names:
                if not name.endswith(".md"):
                    continue
                try:
                    st = os.stat(os.path.join(folder, name))
                except OSError:
                    continue
                parts.append(f"{where}/{name}:{st.st_mtime_ns}:{st.st_size}")
        return "\n".join(parts)

    def vocabulary(self) -> dict[str, set[str]]:
        """Each project's words (see inference.words()), from its state.md and accepted decisions. Read
        again only when a note changes."""
        signature = self.signature()
        if self.vocabularies is not None and self.vocabularies[0] == signature:
            return self.vocabularies[1]
        found: dict[str, set[str]] = {}
        for project in self.projects():
            text = [self.state(project), *(d.body for d in self.decisions(project) if d.status == "accepted")]
            found[project] = words("\n".join(text))
        self.vocabularies = (signature, found)
        return found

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
        try:
            os.makedirs(os.path.join(self.root, folder), exist_ok=True)
            with open(os.path.join(self.root, folder, "state.md"), "x", encoding="utf-8") as f:
                f.write(f"# {title(folder)}\n\nWhat this project is, and where it stands now.")
        except FileExistsError:
            return folder, False
        except OSError as err:
            raise NotesError(f"cannot make the project {folder}: {err.strerror}") from None
        log.info("made the project %s", folder, extra={"event": "project_made", "project": folder})
        return folder, True

    def write_decision(self, project: str, heading: str, body: str, supersedes: str | None, source: str,
                       today: date) -> str:
        """Write a proposed decision as the project's next file, and return its name. `heading` and
        `body` must be redacted. `supersedes` is the number of a decision it would replace, linked but
        left as it is: marking it superseded is part of the review. Raises NotesError."""
        self.check_project(project)
        folder = os.path.join(self.root, project, "decisions")
        existing = self.decision_files(project)
        replaced = next((n for n in existing if supersedes and n.startswith(f"{supersedes}-")), None)
        number = max((int(n[:4]) for n in existing if DECISION_NAME.fullmatch(n)), default=0) + 1
        name = f"{number:04d}-{slug(heading) or 'decision'}.md"
        front = {"project": project, "date": today, "status": "proposed", "proposed_by": source}
        if replaced:
            front["supersedes"] = replaced
        body = link_decisions(body.strip(), existing)
        text = f"---\n{yaml.safe_dump(front, sort_keys=False, allow_unicode=True)}---\n# {heading.strip()}\n\n{body}"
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

    def write_session(self, project: str | None, when: datetime, heading: str, text: str) -> str:
        """Write a session's note as <project>/sessions/YYYY-MM-DD-HHMM-slug.md, or sessions/... for
        one in no project, and return its file name. `text` is the whole note, and must be redacted.
        Raises NotesError."""
        if project is not None:
            self.check_project(project)
        elif not self.exists():
            raise NotesError(f"there's no notes repo at {self.root}")
        where = f"{project}/{SESSIONS}" if project else SESSIONS
        folder = os.path.join(self.root, *where.split("/"))
        base = f"{when:%Y-%m-%d-%H%M}-{slug(heading) or 'session'}"
        try:
            os.makedirs(folder, exist_ok=True)
            for n in range(1, 100):
                name = f"{base}.md" if n == 1 else f"{base}-{n}.md"
                try:
                    with open(os.path.join(folder, name), "x", encoding="utf-8") as f:
                        f.write(text)
                    break
                except FileExistsError:
                    continue
            else:
                raise NotesError(f"there are too many sessions called {base}")
        except OSError as err:
            raise NotesError(f"cannot write {where}/{base}: {err.strerror}") from None
        log.info("wrote %s/%s", where, name,
                 extra={"event": "session_noted", "project": project, "file": name})
        return name

    def latest_session(self, project: str) -> tuple[str, str] | None:
        """The newest session note's file name and text, or None. Raises NotesError."""
        self.check_project(project)
        folder = os.path.join(self.root, project, SESSIONS)
        try:
            names = sorted(n for n in os.listdir(folder) if SESSION_NAME.fullmatch(n))
        except FileNotFoundError:
            return None
        except OSError as err:
            raise NotesError(f"cannot read {project}/{SESSIONS}: {err.strerror}") from None
        if not names:
            return None
        try:
            with open(os.path.join(folder, names[-1]), encoding="utf-8") as f:
                return names[-1], f.read()
        except (OSError, UnicodeDecodeError) as err:
            raise NotesError(f"cannot read {project}/{SESSIONS}/{names[-1]}: {err}") from None

    def write_state(self, project: str, text: str) -> None:
        """Replace the project's state.md, which must be redacted, for review in git. Raises NotesError."""
        self.check_project(project)
        try:
            with open(os.path.join(self.root, project, "state.md"), "w", encoding="utf-8") as f:
                f.write(text.strip())
        except OSError as err:
            raise NotesError(f"cannot write {project}/state.md: {err.strerror}") from None
        log.info("revised %s/state.md for review", project,
                 extra={"event": "state_revised", "project": project, "chars": len(text.strip())})