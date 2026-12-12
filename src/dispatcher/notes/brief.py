"""What Claude is told about a question's project: where the project stands, and the decisions that
may bear on the question."""

from dataclasses import dataclass

from dispatcher.notes.index import Hit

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