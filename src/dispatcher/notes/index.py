"""Index: the index of every note (see memory.py), in the dispatcher's data folder. It's built from the
notes, which are the truth, and rebuilt whenever any of them changes.

A search matches words (SQLite's full-text search, ranked by BM25) and, with an embedder, meaning (see
embeddings.py): the two rankings are merged by reciprocal rank fusion, so a note found both ways comes
first, and one that only means the same thing is still found."""

import logging, os, re, sqlite3, threading, time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import numpy as np

from dispatcher.notes.embeddings import Cache, Embedder, EmbeddingError
from dispatcher.notes.inference import STOP_WORDS, WORD
from dispatcher.notes.memory import KINDS, Item, items
from dispatcher.notes.repo import Notes

log = logging.getLogger("dispatcher.notes")

# Part of the signature, so an index built by an older version is rebuilt
SCHEMA_VERSION = "memory-3"

INDEX_SCHEMA = """
CREATE VIRTUAL TABLE memory USING fts5(
    title, body, kind UNINDEXED, id UNINDEXED, project UNINDEXED, at UNINDEXED, status UNINDEXED,
    tokenize = 'unicode61'
);
CREATE TABLE vectors (id TEXT PRIMARY KEY, vec BLOB NOT NULL);
CREATE TABLE links (source TEXT NOT NULL, target TEXT NOT NULL, PRIMARY KEY (source, target));
CREATE TABLE built (signature TEXT NOT NULL)
"""

COLUMNS = "kind, id, project, at, title, body, status"
# A title's words count for this many of the body's
TITLE_WEIGHT = 3.0
# Each ranking, by words and by meaning, gives this many candidates to merge
CANDIDATES = 50
# Reciprocal rank fusion's constant: a note's score is the sum of 1 / (RRF_K + its rank) in each ranking
RRF_K = 60
# A note found by meaning alone must be at least this similar (cosine). Measured with bge-small-en-v1.5
# on 2026-12-15: paraphrases of a note scored 0.62 to 0.81, small talk 0.48 to 0.56
MEANING_FLOOR = 0.6
# Recall (notes offered unasked, before a question is answered) is stricter. Measured on the real notes
# on 2026-12-15: paraphrases of earlier questions and decisions scored 0.73 to 0.85 against the right
# note; house commands and new questions at most 0.73, and small talk up to 0.90 against logged small
# talk. So a note must be at least this similar...
RECALL_FLOOR = 0.74
# ...and an exchange must have an answer at least this long: logged small talk and one-liners had at
# most 96 characters, real answers at least 182
RECALL_MIN_CHARS = 120
# Exchanges from the last this many minutes aren't recalled: the conversation going on now, which the
# model already has
RECENT_MINUTES = 30
# The most notes recalled for one question
RECALLED = 2


def recall_cutoff(now: datetime | None = None) -> str:
    """The `before` for Index.recall: RECENT_MINUTES ago, in local time like the logs."""
    return ((now or datetime.now()) - timedelta(minutes=RECENT_MINUTES)).isoformat(timespec="minutes")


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


# Kinds recall never offers, and related notes leave out: a commit is found by search and its links,
# and recall was measured without them
NOT_RECALLED = ("commit",)
# A link to a decision by its number alone, such as homelab/decisions/0003, without its file's name
DECISION_NUMBER = re.compile(r".+/decisions/\d{4}")


def resolved(targets: tuple[str, ...], ids: set[str], decisions: dict[str, str]) -> list[str]:
    """The links among `targets` to notes there are: as they're written, or a decision by its number."""
    out: list[str] = []
    for target in targets:
        found = target if target in ids else decisions.get(target) if DECISION_NUMBER.fullmatch(target) else None
        if found is not None and found not in out:
            out.append(found)
    return out


Source = tuple[Callable[[], list[Item]], Callable[[], str]]


def note_text(i: Item) -> str:
    """What's embedded for a note."""
    return f"{i.title}\n\n{i.body}"


def fused(*rankings: list[str]) -> list[str]:
    """Reciprocal rank fusion: the ids in any ranking, best first by the sum of 1 / (RRF_K + rank) over
    the rankings. Ties keep the order they were first seen in, the first ranking first."""
    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, id in enumerate(ranking, 1):
            scores[id] = scores.get(id, 0.0) + 1 / (RRF_K + rank)
    return sorted(scores, key=lambda id: -scores[id])


class Index:
    """The index of the notes in `notes`, kept at `path`. With `embedder`, notes are found by meaning
    as well as words; its vectors are cached in embeddings.db beside the index. If it fails, the index
    works by words alone until the service restarts, and says so once."""

    def __init__(self, notes: Notes, path: str, embedder: Embedder | None = None):
        self.notes = notes
        self.path = path
        self.embedder = embedder
        self.cache = Cache(os.path.join(os.path.dirname(path) or ".", "embeddings.db"))
        self.embedding_failed = False
        # The index is built in a thread at times (at start, after commits come in) while a search may
        # come in; the search then uses the index as it was, rather than waiting
        self.building = threading.Lock()
        self.sources: dict[str, Source] = {}

    def add_source(self, name: str, notes: Callable[[], list[Item]], signature: Callable[[], str]) -> None:
        """Index more notes than the repo's, such as a plugin's commits: `notes()` gives them, already
        redacted, and `signature()` changes whenever they do. A source that fails is left out, and
        logged."""
        self.sources[name] = (notes, signature)

    def meaning_model(self) -> str:
        """The model whose vectors the index should have, or "none"."""
        return self.embedder.name if self.embedder is not None and not self.embedding_failed else "none"

    def embedding_broke(self, err: EmbeddingError) -> None:
        if not self.embedding_failed:
            log.warning("searching the notes by words only: %s", err, extra={"event": "embeddings_failed", "reason": str(err)})
        self.embedding_failed = True

    def signature(self) -> str:
        parts = [SCHEMA_VERSION, self.meaning_model(), self.notes.memory_signature()]
        for name, (_, signature) in sorted(self.sources.items()):
            try:
                parts.append(f"{name}:{signature()}")
            except Exception as err:
                parts.append(f"{name}:failed")
                log.warning("the %s notes can't be read: %s", name, err, extra={"event": "notes_source_failed", "source": name})
        return "\n".join(parts)

    def connect(self) -> sqlite3.Connection:
        """The index, rebuilt first if any note changed since it was built; while another thread is
        rebuilding it, the index as it was. Raises NotesError if a decision is malformed; the old index
        is kept until it's fixed."""
        if not self.building.acquire(blocking=False):
            if os.path.exists(self.path):
                return sqlite3.connect(self.path)
            self.building.acquire()
        try:
            signature = self.signature()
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
        finally:
            self.building.release()

    def rebuild(self, signature: str) -> None:
        """Build the index from scratch, in a new file swapped in at the end."""
        began = time.monotonic()
        everything = items(self.notes)
        for name, (notes, _) in sorted(self.sources.items()):
            try:
                everything += notes()
            except Exception as err:
                log.warning("the %s notes can't be read: %s", name, err, extra={"event": "notes_source_failed", "source": name})
        vectors: list[bytes] = []
        if self.embedder is not None and not self.embedding_failed:
            try:
                vectors = [v.astype(np.float32).tobytes() for v in self.cache.vectors(self.embedder, [note_text(i) for i in everything])]
            except EmbeddingError as err:
                self.embedding_broke(err)
                signature = signature.replace(f"\n{self.embedder.name}\n", "\nnone\n", 1)
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        temp = self.path + ".tmp"
        if os.path.exists(temp):
            os.remove(temp)
        db = sqlite3.connect(temp)
        try:
            db.executescript(INDEX_SCHEMA)
            db.executemany(f"INSERT INTO memory ({COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?)",
                           [(i.kind, i.id, i.project, i.at, i.title, i.body, i.status) for i in everything])
            if vectors:
                db.executemany("INSERT OR REPLACE INTO vectors (id, vec) VALUES (?, ?)",
                               [(i.id, v) for i, v in zip(everything, vectors)])
            # Only links to notes there are: a link to a deleted note, or to a day's log as a whole, isn't one
            ids = {i.id for i in everything}
            decisions = {i.id[:i.id.rindex("/") + 5]: i.id for i in everything if i.kind == "decision"}
            db.executemany("INSERT OR IGNORE INTO links (source, target) VALUES (?, ?)",
                           [(i.id, target) for i in everything for target in resolved(i.links, ids, decisions)])
            db.execute("INSERT INTO built (signature) VALUES (?)", [signature])
            db.commit()
        finally:
            db.close()
        os.replace(temp, self.path)
        counts = {kind: sum(1 for i in everything if i.kind == kind) for kind in KINDS}
        accepted = sum(1 for i in everything if i.kind == "decision" and i.status == "accepted")
        seconds = round(time.monotonic() - began, 3)
        # Counts only: titles and bodies never go in the log
        log.info("indexed %d note(s): %d decision(s), %d accepted, %d session(s), %d exchange(s), %d commit(s), in %.2f s",
                 len(everything), counts["decision"], accepted, counts["session"], counts["exchange"], counts["commit"],
                 seconds, extra={"event": "notes_indexed", "decisions": counts["decision"], "accepted": accepted,
                                 "projects": counts["state"], "sessions": counts["session"], "exchanges": counts["exchange"],
                                 "commits": counts["commit"], "seconds": seconds})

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
        """The notes that best match `text`, by words and meaning, best first; or without words, the
        newest first. Only in `project` if given, of `kinds` if given, and dated from `since` to
        `until`, both included. Superseded decisions are left out unless `superseded`. `text` should be
        redacted, like the notes, so placeholders match."""
        where: list[str] = []
        given: list[object] = []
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
        query = search_query(text)
        meant: list[str] = []
        db = self.connect()
        try:
            if query is None:
                rows = db.execute(f"SELECT {COLUMNS} FROM memory WHERE {' AND '.join(where) or '1'} ORDER BY at DESC LIMIT ?",
                                  [*given, limit]).fetchall()
                found = [item(row) for row in rows]
            else:
                worded = [r[0] for r in db.execute(
                    f"SELECT id FROM memory WHERE {' AND '.join(['memory MATCH ?', *where])} "
                    f"ORDER BY bm25(memory, {TITLE_WEIGHT}, 1.0) LIMIT ?", [query, *given, CANDIDATES]).fetchall()]
                meant = self.by_meaning(db, text, where, given)
                found = self.fetch(db, fused(worded, meant)[:limit])
        finally:
            db.close()
        log.info("found %d note(s)", len(found),
                 extra={"event": "memory_searched", "project": project, "hits": len(found), "words": query is not None,
                        "by_meaning": len(meant)})
        return found

    def by_meaning(self, db: sqlite3.Connection, text: str, where: list[str], given: list[object]) -> list[str]:
        """The ids of the notes most like `text` in meaning, at least MEANING_FLOOR, best first; none
        without an embedder."""
        if self.embedder is None or self.embedding_failed:
            return []
        # Only id is in both tables, and no filter uses it, so the filters need no table names
        rows = db.execute(f"SELECT m.id, v.vec FROM memory m JOIN vectors v ON v.id = m.id WHERE {' AND '.join(where) or '1'}",
                          given).fetchall()
        if not rows:
            return []
        try:
            wanted = self.embedder.query(text)
        except EmbeddingError as err:
            self.embedding_broke(err)
            return []
        ids = [r[0] for r in rows]
        matrix = np.stack([np.frombuffer(r[1], dtype=np.float32) for r in rows])
        if matrix.shape[1] != wanted.shape[0]:
            return []  # vectors from another model; the next rebuild replaces them
        scores = matrix @ wanted
        ranked = sorted((i for i in range(len(ids)) if scores[i] >= MEANING_FLOOR), key=lambda i: -float(scores[i]))
        return [ids[i] for i in ranked[:CANDIDATES]]

    def recall(self, text: str, project: str | None = None, before: str | None = None, limit: int = 2,
               exclude: Sequence[str] = (), event: str = "memory_recalled") -> list[tuple[Item, float]]:
        """The notes `text` most clearly refers to, by meaning, with how similar each is, best first: at
        least RECALL_FLOOR, never a superseded decision or an exchange with a short answer, and only
        exchanges logged before `before` (an ISO time, so the conversation going on now, which the
        model already has, is left out). Only in `project` if given, and never the notes in `exclude`.
        None without an embedding model: words alone are too loose to offer a note unasked. `text`
        should be redacted. Logged as `event`."""
        if self.embedder is None or not text.strip():
            return []
        where = ["NOT (m.kind = 'decision' AND m.status = 'superseded')",
                 f"m.kind NOT IN ({', '.join(repr(k) for k in NOT_RECALLED)})",
                 f"NOT (m.kind = 'exchange' AND length(m.body) < {RECALL_MIN_CHARS})"]
        given: list[object] = []
        if before is not None:
            where.append("NOT (m.kind = 'exchange' AND m.at >= ?)")
            given.append(before)
        if project is not None:
            where.append("m.project = ?")
            given.append(project)
        if exclude:
            where.append(f"m.id NOT IN ({', '.join('?' for _ in exclude)})")
            given += list(exclude)
        db = self.connect()
        try:
            if self.embedding_failed:
                return []
            rows = db.execute(f"SELECT m.id, v.vec FROM memory m JOIN vectors v ON v.id = m.id WHERE {' AND '.join(where)}",
                              given).fetchall()
            if not rows:
                return []
            try:
                wanted = self.embedder.query(text)
            except EmbeddingError as err:
                self.embedding_broke(err)
                return []
            matrix = np.stack([np.frombuffer(r[1], dtype=np.float32) for r in rows])
            if matrix.shape[1] != wanted.shape[0]:
                return []
            scores = matrix @ wanted
            ranked = sorted((i for i in range(len(rows)) if scores[i] >= RECALL_FLOOR), key=lambda i: -float(scores[i]))[:limit]
            found = self.fetch(db, [rows[i][0] for i in ranked])
        finally:
            db.close()
        by_id = {rows[i][0]: float(scores[i]) for i in ranked}
        # The best score, offered or not, for tuning RECALL_FLOOR from the logs
        log.info("recalled %d note(s)", len(found), extra={"event": event, "project": project, "hits": len(found),
                                                          "best": round(float(scores.max()), 3)})
        return [(i, by_id[i.id]) for i in found]

    def related(self, id: str, limit: int = 3) -> list[tuple[Item, float]]:
        """The notes most like the note `id` in meaning, by recall's rules, apart from itself and those
        it links to or that link to it; none if there's no such note."""
        note = self.get(id)
        if note is None:
            return []
        out, back = self.links(id)
        return self.recall(note_text(note), exclude=[id, *(i.id for i in out), *(i.id for i in back)], limit=limit,
                           event="memory_related")

    def links(self, id: str) -> tuple[list[Item], list[Item]]:
        """The notes the note `id` links to, and those that link to it, each in id order."""
        db = self.connect()
        try:
            out = self.fetch(db, [r[0] for r in db.execute("SELECT target FROM links WHERE source = ? ORDER BY target", [id])])
            back = self.fetch(db, [r[0] for r in db.execute("SELECT source FROM links WHERE target = ? ORDER BY source", [id])])
        finally:
            db.close()
        return out, back

    def fetch(self, db: sqlite3.Connection, ids: list[str]) -> list[Item]:
        """The notes with these ids, in this order."""
        if not ids:
            return []
        rows = db.execute(f"SELECT {COLUMNS} FROM memory WHERE id IN ({', '.join('?' for _ in ids)})", ids).fetchall()
        by_id = {row[1]: item(row) for row in rows}
        return [by_id[i] for i in ids if i in by_id]

    def get(self, id: str) -> Item | None:
        """The note with this id, or None."""
        db = self.connect()
        try:
            row = db.execute(f"SELECT {COLUMNS} FROM memory WHERE id = ?", [id]).fetchone()
        finally:
            db.close()
        return item(row) if row else None