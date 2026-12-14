"""Index: the full-text index of every note (see memory.py), in the dispatcher's data folder. It's
built from the notes, which are the truth, and rebuilt whenever any of them changes."""

import logging, os, sqlite3, time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from dispatcher.notes.inference import STOP_WORDS, WORD
from dispatcher.notes.memory import Item, items
from dispatcher.notes.repo import Notes

log = logging.getLogger("dispatcher.notes")

# Part of the signature, so an index built by an older version is rebuilt
SCHEMA_VERSION = "memory-1"

INDEX_SCHEMA = """
CREATE VIRTUAL TABLE memory USING fts5(
    title, body, kind UNINDEXED, id UNINDEXED, project UNINDEXED, at UNINDEXED, status UNINDEXED,
    tokenize = 'unicode61'
);
CREATE TABLE built (signature TEXT NOT NULL)
"""

COLUMNS = "kind, id, project, at, title, body, status"
# A title's words count for this many of the body's
TITLE_WEIGHT = 3.0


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


def item(row: Sequence[str | None]) -> Item:
    kind, id, project, at, title, body, status = row
    return Item(kind or "", id or "", project or None, at or "", title or "", body or "", status or "")


class Index:
    """The index of the notes in `notes`, kept at `path`."""

    def __init__(self, notes: Notes, path: str):
        self.notes = notes
        self.path = path

    def connect(self) -> sqlite3.Connection:
        """The index, rebuilt first if any note changed since it was built. Raises NotesError if a
        decision is malformed; the old index is kept until it's fixed."""
        signature = f"{SCHEMA_VERSION}\n{self.notes.memory_signature()}"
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
        everything = items(self.notes)
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        temp = self.path + ".tmp"
        if os.path.exists(temp):
            os.remove(temp)
        db = sqlite3.connect(temp)
        try:
            db.executescript(INDEX_SCHEMA)
            db.executemany(f"INSERT INTO memory ({COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?)",
                           [(i.kind, i.id, i.project, i.at, i.title, i.body, i.status) for i in everything])
            db.execute("INSERT INTO built (signature) VALUES (?)", [signature])
            db.commit()
        finally:
            db.close()
        os.replace(temp, self.path)
        counts = {kind: sum(1 for i in everything if i.kind == kind) for kind in ("state", "decision", "session", "exchange")}
        accepted = sum(1 for i in everything if i.kind == "decision" and i.status == "accepted")
        seconds = round(time.monotonic() - began, 3)
        # Counts only: titles and bodies never go in the log
        log.info("indexed %d note(s): %d decision(s), %d accepted, %d session(s), %d exchange(s), in %.2f s",
                 len(everything), counts["decision"], accepted, counts["session"], counts["exchange"], seconds,
                 extra={"event": "notes_indexed", "decisions": counts["decision"], "accepted": accepted,
                        "projects": counts["state"], "sessions": counts["session"], "exchanges": counts["exchange"],
                        "seconds": seconds})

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
                "SELECT project, id, title, at, body FROM memory WHERE memory MATCH ? AND kind = 'decision' "
                f"AND project = ? AND status = 'accepted' ORDER BY bm25(memory, {TITLE_WEIGHT}, 1.0) LIMIT ?",
                (query, project, limit)).fetchall()
        finally:
            db.close()
        # A Hit's body is the decision as written, with its heading, as briefs show it
        hits = [Hit(p, f"{id.rsplit('/', 1)[-1]}.md", t, at, f"# {t}\n\n{body}") for p, id, t, at, body in rows]
        log.info("found %d decision(s) in %s", len(hits), project,
                 extra={"event": "notes_searched", "project": project, "hits": len(hits)})
        return hits

    def find(self, text: str = "", project: str | None = None, kinds: Sequence[str] = (), since: date | None = None,
             until: date | None = None, limit: int = 8, superseded: bool = False) -> list[Item]:
        """The notes that best match `text`, best first; or without words, the newest first. Only in
        `project` if given, of `kinds` if given, and dated from `since` to `until`, both included.
        Superseded decisions are left out unless `superseded`. `text` should be redacted, like the
        notes, so placeholders match."""
        where: list[str] = []
        given: list[object] = []
        query = search_query(text)
        if query is not None:
            where.append("memory MATCH ?")
            given.append(query)
        if project is not None:
            where.append("project = ?")
            given.append(project)
        if kinds:
            where.append(f"kind IN ({', '.join('?' for _ in kinds)})")
            given += list(kinds)
        if since is not None:
            where.append("substr(at, 1, 10) >= ?")
            given.append(since.isoformat())
        if until is not None:
            where.append("substr(at, 1, 10) <= ?")
            given.append(until.isoformat())
        if not superseded:
            where.append("NOT (kind = 'decision' AND status = 'superseded')")
        order = f"bm25(memory, {TITLE_WEIGHT}, 1.0)" if query is not None else "at DESC"
        db = self.connect()
        try:
            rows = db.execute(f"SELECT {COLUMNS} FROM memory WHERE {' AND '.join(where) or '1'} ORDER BY {order} LIMIT ?",
                              [*given, limit]).fetchall()
        finally:
            db.close()
        found = [item(row) for row in rows]
        log.info("found %d note(s)", len(found),
                 extra={"event": "memory_searched", "project": project, "hits": len(found), "words": query is not None})
        return found

    def get(self, id: str) -> Item | None:
        """The note with this id, or None."""
        db = self.connect()
        try:
            row = db.execute(f"SELECT {COLUMNS} FROM memory WHERE id = ?", [id]).fetchone()
        finally:
            db.close()
        return item(row) if row else None