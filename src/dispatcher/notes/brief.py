"""What Claude is told about a question: where its project stands, the decisions that may bear on it,
and earlier notes the question clearly refers to (recalled; see Index.recall)."""

from collections.abc import Sequence
from dataclasses import dataclass

from dispatcher.notes.index import Hit
from dispatcher.notes.memory import Item

# The most of one decision put in a brief, in characters; a long one is cut, with a note saying so
DECISION_CHARS = 2000
# The most of one recalled note
RECALLED_CHARS = 1500

# What each kind of note is called in a brief
KIND_WORDS = {"state": "Where the project stood", "decision": "A decision", "session": "A work session",
              "exchange": "An earlier question and its answer", "commit": "A commit",
              "fact": "A fact the household asked to be remembered"}


@dataclass(frozen=True)
class Brief:
    """What a worker is told about a project: `background` (cached, the same for every question until
    state.md changes) and `text` (the relevant decisions, then the question)."""
    background: str | None
    text: str
    decisions: int
    recalled: int = 0


def recalled_section(notes: Sequence[Item]) -> str:
    """Earlier notes, as a brief gives them: what each is, its id and date, and its text, cut at
    RECALLED_CHARS. "" for none."""
    if not notes:
        return ""
    shown: list[str] = []
    for note in notes:
        body = f"{note.title}\n\n{note.body.strip()}"
        if len(body) > RECALLED_CHARS:
            body = body[:RECALLED_CHARS].rstrip() + "\n\n(cut short)"
        where = f", in {note.project}" if note.project else ""
        shown.append(f"{KIND_WORDS.get(note.kind, note.kind)} ({note.id}, {note.at[:10]}{where}):\n\n{body}")
    return "Earlier notes from the household's memory that this seems to refer to:\n\n" + "\n\n---\n\n".join(shown)


def brief(project: str, state: str, hits: list[Hit], question: str, recalled: Sequence[Item] = ()) -> Brief:
    """Put a project's state, its decisions that match the question, earlier notes it seems to refer to,
    and the question together."""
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
    if recalled:
        parts.append(recalled_section(recalled))
    if background is None and not parts:
        return Brief(None, question, 0)
    parts.append(f"The question:\n\n{question}")
    return Brief(background, "\n\n===\n\n".join(parts), len(hits), len(recalled))