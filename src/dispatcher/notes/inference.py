"""Working out which project a question is about: one it names, or the one whose notes share the most
words with it."""

import re
from collections.abc import Callable
from dataclasses import dataclass, field

WORD = re.compile(r"\w+")

# Words too common to say what a question is about; any decision would match them
STOP_WORDS = frozenset("""
a about after all also am an and any are as at be because been before but by can could did do does
for from had has have how i if in into is it its just me my no not of on or our should so than that
the their them then there these they this to up us was we were what when where which who why will
with would you your
""".split())

# A placeholder such as <HOST-1>: one word when matching a question to a project
PLACEHOLDER_WORD = re.compile(r"<([A-Z][A-Z0-9_]*-\d+)>")

# A runner-up sharing at least this share of the best project's words makes a question ambiguous
CLOSE = 0.6

# The most projects to ask about when a question is ambiguous
MOST_CANDIDATES = 3


@dataclass(frozen=True)
class Inference:
    """What was made of a question: its project, or None, and why. infer() gives named, notes, unclear
    or ambiguous (between `candidates`); the dispatcher adds chosen, none chosen, continued and
    unreadable."""
    project: str | None
    why: str
    candidates: list[str] = field(default_factory=lambda: [])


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


def infer(text: str, projects: list[str], vocabulary: Callable[[], dict[str, set[str]]]) -> Inference:
    """Which of `projects` a question seems to be about. A project named in the question wins.
    Otherwise the project sharing the most words with the question (a placeholder counts twice: it's
    specific), if it shares at least two. When two or more projects are named, or the runner-up shares
    at least CLOSE as much, it's ambiguous: no project, and the candidates to ask about, best first.
    `vocabulary` gives each project's words, and is only read if no project is named. `text` should be
    redacted, like the notes."""
    named_here = [p for p in projects if named(p, text)]
    if len(named_here) == 1:
        return Inference(named_here[0], "named")
    if len(named_here) > 1:
        return Inference(None, "ambiguous", named_here[:MOST_CANDIDATES])
    asked = words(text)
    scores: list[tuple[int, str]] = []
    for project, known in vocabulary().items():
        shared = asked & known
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