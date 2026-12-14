"""Embeddings: each note as a vector of what it means, so a search finds "the fish tank light" in a note
about the aquarium lamp. A small model (bge-small-en-v1.5, 65 MB) runs on this machine's CPU, through
fastembed: a few milliseconds a question. Only redacted text is embedded, and nothing leaves the house.

Vectors are kept in a cache by model and text, so a note is embedded again only when it changes."""

import hashlib, logging, os, sqlite3, threading, time
from collections.abc import Sequence
from typing import Any, Protocol

import numpy as np
from numpy.typing import NDArray

log = logging.getLogger("dispatcher.notes")

MODEL = "BAAI/bge-small-en-v1.5"
# The model reads about 512 tokens; this is more than that, so nothing it could read is cut
TEXT_CHARS = 3000
# Threads the model uses, so a burst of embedding doesn't take the whole CPU
THREADS = 2

Vectors = NDArray[np.float32]


class EmbeddingError(Exception):
    """The model can't be loaded or run."""


class Embedder(Protocol):
    """Turns texts into unit vectors. `name` says which model, for the cache."""
    name: str

    def documents(self, texts: Sequence[str]) -> Vectors: ...

    def query(self, text: str) -> Vectors: ...


def unit(vectors: Vectors) -> Vectors:
    """Each row scaled to length 1, so a dot product is the cosine."""
    norms = np.linalg.norm(vectors, axis=-1, keepdims=True)
    return (vectors / np.where(norms == 0, 1, norms)).astype(np.float32)


class FastEmbedder:
    """fastembed's model, loaded on first use or by load(). With `offline`, the model must already be
    in `cache_dir` (as the image has it); otherwise it's downloaded there once."""

    def __init__(self, cache_dir: str, model: str = MODEL, offline: bool = False):
        self.name = model
        self.cache_dir = cache_dir
        self.offline = offline
        self.model: Any = None
        self.lock = threading.Lock()

    def load(self) -> None:
        """Load the model, if it isn't yet. Raises EmbeddingError."""
        with self.lock:
            if self.model is not None:
                return
            began = time.monotonic()
            try:
                from fastembed import TextEmbedding
                os.makedirs(self.cache_dir, exist_ok=True)
                self.model = TextEmbedding(self.name, cache_dir=self.cache_dir, threads=THREADS,
                                           local_files_only=self.offline)
            except Exception as err:
                raise EmbeddingError(f"cannot load {self.name}: {str(err) or type(err).__name__}") from None
            seconds = round(time.monotonic() - began, 2)
            log.info("loaded the embedding model %s in %.2f s", self.name, seconds,
                     extra={"event": "embeddings_loaded", "model": self.name, "seconds": seconds})

    def run(self, texts: Sequence[str], query: bool) -> Vectors:
        self.load()
        try:
            clipped = [t[:TEXT_CHARS] for t in texts]
            made = self.model.query_embed(clipped) if query else self.model.embed(clipped)
            return unit(np.array(list(made), dtype=np.float32).reshape(len(texts), -1))
        except Exception as err:
            raise EmbeddingError(f"{self.name} failed: {str(err) or type(err).__name__}") from None

    def documents(self, texts: Sequence[str]) -> Vectors:
        return self.run(texts, False) if texts else np.zeros((0, 0), dtype=np.float32)

    def query(self, text: str) -> Vectors:
        return self.run([text], True)[0]


class Cache:
    """Vectors already made, by model and text, in a SQLite file of their own: the index is rebuilt
    from scratch, and this keeps it from embedding every note again each time."""

    def __init__(self, path: str):
        self.path = path

    @staticmethod
    def key(model: str, text: str) -> str:
        return hashlib.sha256(f"{model}\n{text[:TEXT_CHARS]}".encode()).hexdigest()

    def vectors(self, embedder: Embedder, texts: Sequence[str]) -> list[Vectors]:
        """A vector for each text, made only for those not in the cache. Raises EmbeddingError, also if
        the cache can't be used."""
        try:
            return self.cached(embedder, texts)
        except (sqlite3.Error, OSError) as err:
            raise EmbeddingError(f"cannot use the vector cache {self.path}: {err}") from None

    def cached(self, embedder: Embedder, texts: Sequence[str]) -> list[Vectors]:
        keys = [self.key(embedder.name, t) for t in texts]
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        db = sqlite3.connect(self.path)
        try:
            db.execute("CREATE TABLE IF NOT EXISTS vectors (key TEXT PRIMARY KEY, vec BLOB NOT NULL)")
            found: dict[str, Vectors] = {}
            for start in range(0, len(keys), 500):
                part = keys[start:start + 500]
                rows = db.execute(f"SELECT key, vec FROM vectors WHERE key IN ({', '.join('?' for _ in part)})",
                                  part).fetchall()
                found.update((k, np.frombuffer(v, dtype=np.float32)) for k, v in rows)
            missing = list(dict.fromkeys(k for k in keys if k not in found))
            if missing:
                text_of = dict(zip(keys, texts))
                made = embedder.documents([text_of[k] for k in missing])
                db.executemany("INSERT OR REPLACE INTO vectors (key, vec) VALUES (?, ?)",
                               [(k, made[i].astype(np.float32).tobytes()) for i, k in enumerate(missing)])
                db.commit()
                found.update((k, made[i]) for i, k in enumerate(missing))
            # Vectors no note has any more are left: the cache is small, and an edit undone finds its own
            log.info("embedded %d note(s), %d from the cache", len(missing), len(keys) - len(missing),
                     extra={"event": "notes_embedded", "made": len(missing), "cached": len(keys) - len(missing)})
            return [found[k] for k in keys]
        finally:
            db.close()