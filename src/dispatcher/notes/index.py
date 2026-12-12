"""Index: the full-text index of decisions, in the dispatcher's data folder. It's built from the notes,
which are the truth, and rebuilt whenever they change."""

import logging, os, sqlite3, time
from dataclasses import dataclass

from dispatcher.notes.inference import STOP_WORDS, WORD
from dispatcher.notes.repo import Notes

log = logging.getLogger("dispatcher.notes")

INDEX_SCHEMA = """
CREATE VIRTUAL TABLE decisions USING fts5(
    title, body, project UNINDEXED, name UNINDEXED, status UNINDEXED, decided UNINDEXED,
    tokenize = 'unicode61'
);
CREATE TABLE built (signature TEXT NOT NULL)
"""


@dataclass(frozen=True)
class Hit:
    """A decision found by search: enough to brief a worker."""
    project: str
    name: str
    title: str
    decided: str
    body: str


def search_query(text: str) -> str | None:
    """An FTS5 query matching any of the words in `text` but the most common, each quoted so nothing in
    it is read as query syntax. None if there are no words left."""
    words = list(dict.fromkeys(w.lower() for w in WORD.findall(text) if w.lower() not in STOP_WORDS))
    return " OR ".join(f'"{w}"' for w in words) if words else None


class Index:
    """The index of the decisions in `notes`, kept at `path`."""

    def __init__(self, notes: Notes, path: str):
        self.notes = notes
        self.path = path

    def connect(self) -> sqlite3.Connection:
        """The index, rebuilt first if any decision changed since it was built. Raises NotesError if a
        decision is malformed; the old index is kept until it's fixed."""
        signature = self.notes.signature()
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        db = sqlite3.connect(self.path)
        try:
            built = db.execute("SELECT signature FROM built").fetchone()
        except sqlite3.Error:
            built = None
        if built is not None and built[0] == signature:
            return db
        db.close()
        self.rebuild(signature)
        return sqlite3.connect(self.path)

    def rebuild(self, signature: str) -> None:
        """Build the index from scratch, in a new file swapped in at the end."""
        began = time.monotonic()
        projects = self.notes.projects()
        everything = [d for project in projects for d in self.notes.decisions(project)]
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        temp = self.path + ".tmp"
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
        os.replace(temp, self.path)
        accepted = sum(1 for d in everything if d.status == "accepted")
        seconds = round(time.monotonic() - began, 3)
        # Counts only: titles and bodies never go in the log
        log.info("indexed %d decision(s) in %d project(s), %d accepted, in %.2f s", len(everything),
                 len(projects), accepted, seconds,
                 extra={"event": "notes_indexed", "decisions": len(everything), "accepted": accepted,
                        "projects": len(projects), "seconds": seconds})

    def search(self, project: str, text: str, limit: int = 5) -> list[Hit]:
        """The project's accepted decisions that best match `text`, best first. Superseded decisions
        are never returned. `text` should be redacted, like the notes, so placeholders match."""
        self.notes.check_project(project)
        query = search_query(text)
        if query is None:
            return []
        db = self.connect()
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