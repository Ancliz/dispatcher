"""A stand-in for the embedding model in tests: it means by concepts, so words in the same group mean
the same thing, and it never downloads anything."""

import re

import numpy as np

from dispatcher.notes.embeddings import EmbeddingError


class FakeEmbedder:
    """Means by concepts: words in the same group mean the same thing. Counts what it embeds, and can
    be made to fail."""
    name = "fake-model"
    GROUPS = [{"fish", "aquarium", "tank", "zebrafish"}, {"lamp", "light", "lights"}, {"backups", "backup", "copy", "copies"},
              {"water", "watering", "irrigation", "drip"}]

    def __init__(self):
        self.embedded = 0
        self.broken = False

    def vector(self, text):
        words = set(re.findall(r"[a-z]+", text.lower()))
        v = np.array([len(words & g) for g in self.GROUPS], dtype=np.float32)
        n = np.linalg.norm(v)
        return v / n if n else v

    def documents(self, texts):
        if self.broken:
            raise EmbeddingError("fake-model is broken")
        self.embedded += len(texts)
        return np.stack([self.vector(t) for t in texts])

    def query(self, text):
        if self.broken:
            raise EmbeddingError("fake-model is broken")
        return self.vector(text)