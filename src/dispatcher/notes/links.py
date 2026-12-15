"""Links between notes, as the dispatcher and models write them. Everything is written redacted, as all
notes are, and left uncommitted for review.

Only notes that are files of their own are written to: decisions, session notes and states. An exchange
is a part of a day's log, which is only ever added to, so it's linked to but never from; read_memory
shows what links to it (Index.links). Links go in the note's related block (memory.RELATED_START), made
at the end of the note if it has none, except where a decision came from, which is a line of its own:

    Proposed in [the conversation](../conversations/2026-12-05.md#^e0905).

A note's related block is written once, when the note is (relate()), and links are added to it after
(link()), never rewritten: notes found by meaning change as the notes do, so read_memory works them out
when it's asked instead (Index.related)."""

import logging, os, posixpath, re

from dispatcher.notes import NotesError
from dispatcher.notes.decisions import parse_decision
from dispatcher.notes.index import Index
from dispatcher.notes.memory import RELATED_END, RELATED_START, Item
from dispatcher.notes.repo import Notes

log = logging.getLogger("dispatcher.notes")

# The kinds of note that are files of their own, which links can be written into
WRITABLE = ("decision", "session", "state")
# How each kind is named in a link's line
KIND_WORDS = {"state": "where the project stands", "decision": "decision", "session": "work session",
              "exchange": "conversation", "commit": "commit", "fact": "fact"}
# Related notes written into a new note
RELATED_SHOWN = 3


def note_file(id: str) -> str:
    """The file of the note `id`, relative to the repo: the id with .md, and for an exchange, the day's
    log."""
    return f"{id.partition('#')[0]}.md"


def href(source: str, target: str) -> str:
    """The link from the note `source` to the note `target`, both ids: a path relative to the source's
    folder, and an exchange's block anchor."""
    path = posixpath.relpath(note_file(target), posixpath.dirname(note_file(source)))
    _, _, anchor = target.partition("#")
    return f"{path}#^{anchor}" if anchor else path


def line(source: str, target: Item, why: str | None = None) -> str:
    """A related block's line for a link to `target`: its title, what it is and when, and why, if said."""
    text = re.sub(r"[\[\]]", "", " ".join(target.title.split()))[:120] or target.id
    when = target.at[:10]
    reason = f": {' '.join(why.split())}" if why and why.strip() else ""
    return f"- [{text}]({href(source, target.id)}) ({KIND_WORDS.get(target.kind, target.kind)}, {when}){reason}"


def write_links(notes: Notes, id: str, lines: list[str]) -> int:
    """Add `lines` to the note's related block, making the block if there's none, leaving out any
    whose link is there already. Returns how many were added. A decision must still read as one after.
    Raises NotesError."""
    relative = note_file(id)
    path = os.path.join(notes.root, *relative.split("/"))
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError) as err:
        raise NotesError(f"cannot read {relative}: {err}") from None
    have = set(re.findall(r"\]\(([^)\s]+)\)", text))
    new = [l for l in lines if (m := re.search(r"\]\(([^)\s]+)\)", l)) and m.group(1) not in have]
    new = list(dict.fromkeys(new))
    if not new:
        return 0
    if RELATED_START in text and RELATED_END in text:
        end = text.index(RELATED_END, text.index(RELATED_START))
        text = text[:end].rstrip("\n") + "\n" + "\n".join(new) + "\n" + text[end:]
    else:
        text = f"{text.rstrip()}\n\n{RELATED_START}\n## Related\n\n" + "\n".join(new) + f"\n{RELATED_END}"
    check(id, text)
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    except OSError as err:
        raise NotesError(f"cannot write {relative}: {err.strerror}") from None
    return len(new)


def check(id: str, text: str) -> None:
    """Never write a decision that can't be read back. Raises NotesError."""
    parts = id.split("/")
    if len(parts) == 3 and parts[1] == "decisions":
        parse_decision(parts[0], f"{parts[2]}.md", text)


def writable(index: Index, id: str) -> Item:
    """The note `id`, if links can be written into it. Raises NotesError."""
    note = index.get(id)
    if note is None:
        raise NotesError(f"there's no note {id}")
    if note.kind not in WRITABLE:
        raise NotesError(f"{id} is part of a day's conversation log, which isn't written to; link to it from a "
                         "decision, session note or state instead")
    return note


def link(notes: Notes, index: Index, source: str, target: str, why: str | None = None) -> bool:
    """Link the note `source` to the note `target`, with why, in the source's related block. Returns
    False if the link was there already. `why` must be redacted. Raises NotesError if either note
    isn't there, or the source can't be written to."""
    writable(index, source)
    to = index.get(target)
    if to is None:
        raise NotesError(f"there's no note {target}")
    if source == target:
        raise NotesError("a note can't link to itself")
    added = write_links(notes, source, [line(source, to, why)])
    log.info("linked %s to %s", source, target,
             extra={"event": "note_linked", "source": source, "target": target, "added": bool(added)})
    return bool(added)


def relate(notes: Notes, index: Index, id: str) -> int:
    """Give a note just written its related block: the notes most like it in meaning (Index.related),
    once. Returns how many were linked. Raises NotesError."""
    writable(index, id)
    found = index.related(id, RELATED_SHOWN)
    added = write_links(notes, id, [line(id, note) for note, _ in found]) if found else 0
    log.info("related %s to %d note(s)", id, added, extra={"event": "notes_related", "note": id, "related": added})
    return added


def cite(notes: Notes, decision: str, source: str, words: str = "the conversation") -> None:
    """Say in a decision where it came from, the note `source` (an exchange or session), as a line of
    its own before its related block. Raises NotesError."""
    relative = note_file(decision)
    path = os.path.join(notes.root, *relative.split("/"))
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError) as err:
        raise NotesError(f"cannot read {relative}: {err}") from None
    said = f"Proposed in [{words}]({href(decision, source)})."
    if said in text:
        return
    if RELATED_START in text:
        start = text.index(RELATED_START)
        text = f"{text[:start].rstrip()}\n\n{said}\n\n{text[start:]}"
    else:
        text = f"{text.rstrip()}\n\n{said}"
    check(decision, text)
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    except OSError as err:
        raise NotesError(f"cannot write {relative}: {err.strerror}") from None
    log.info("cited %s in %s", source, decision, extra={"event": "decision_cited", "note": decision, "source": source})