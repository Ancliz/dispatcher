"""Memory: every note as one kind of item to search and read, whatever wrote it. That's each project's
state.md, its decisions, the Claude Code session notes and every exchange in the conversation logs.

An item's id is where it is in the notes repo, without .md, so it's also a link target:

    homelab/state                                  a project's state.md
    homelab/decisions/0003-move-backups            a decision
    homelab/sessions/2026-12-14-1030-slow-backups  a session note (sessions/... in no project)
    homelab/conversations/2026-12-05#e0905         one exchange in a day's log (conversations/... in none)
    commits/render-box/3f2a9c1b7d4e                a commit, from claude-runner (not a file in the repo)
    homelab/facts#f202612150905                    a fact the household asked to be remembered (facts#... in none)

Notes link to each other with standard Markdown links, relative to their file, and to one exchange
with its Obsidian block anchor: [the answer](../conversations/2026-12-05.md#^e0905). A decision or
session note may end in a related block, between RELATED_START and RELATED_END, of links the dispatcher
or a model added; it's kept out of the note's text, so other notes' titles don't change what it's
found by, but its links count."""

import logging, os, posixpath, re
from dataclasses import dataclass
from datetime import date, datetime
from typing import cast

import yaml

from dispatcher.notes import NotesError
from dispatcher.notes.conversations import LINK, read_exchanges
from dispatcher.notes import facts
from dispatcher.notes.decisions import FRONTMATTER
from dispatcher.notes.repo import SESSION_NAME, SESSIONS, Notes, title

log = logging.getLogger("dispatcher.notes")

KINDS = ("state", "decision", "session", "exchange", "commit", "fact")

RELATED_START = "<!-- related: links added by the dispatcher; edit outside these lines -->"
RELATED_END = "<!-- /related -->"
RELATED_BLOCK = re.compile(rf"\n*{re.escape(RELATED_START)}.*?{re.escape(RELATED_END)}\n*", re.DOTALL)


@dataclass(frozen=True)
class Item:
    """One note, redacted as the notes are. `at` is its date, or date and time, in ISO form, for
    sorting and filtering by date. `status` is a decision's (accepted, proposed or superseded), or who
    answered an exchange (Claude or Local model); "" otherwise."""
    kind: str
    id: str
    project: str | None
    at: str
    title: str
    body: str
    status: str = ""
    links: tuple[str, ...] = ()  # the ids of the notes it links to, as written; some may not exist


def commit_id(repo: str, hash: str) -> str:
    """A commit's id: commits/<repo>/<its hash's first 12 characters>."""
    return f"commits/{repo}/{hash[:12]}"


def without_related(text: str) -> str:
    """`text` without its related block."""
    return RELATED_BLOCK.sub("\n\n", text).strip()


def link_ids(file: str, targets: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    """The note ids that links in the note at `file` (relative to the repo) point at: other notes in
    the repo, by path, without .md, and an exchange by its block anchor (#^e0905 becomes #e0905). Links
    out of the repo, to the web or to anything but a note are left out."""
    found: list[str] = []
    folder = posixpath.dirname(file)
    for target in targets:
        if re.match(r"[a-z][a-z0-9+.-]*:", target, re.IGNORECASE) or target.startswith("/"):
            continue  # http:, mailto:, obsidian: and absolute paths
        path, _, anchor = target.partition("#")
        if not path.endswith(".md"):
            continue
        resolved = posixpath.normpath(posixpath.join(folder, path)).removesuffix(".md")
        if resolved.startswith(".."):
            continue
        id = f"{resolved}#{anchor[1:]}" if anchor.startswith("^") else resolved
        if id not in found and id != file.removesuffix(".md"):
            found.append(id)
    return tuple(found)


def links_in(file: str, text: str) -> tuple[str, ...]:
    return link_ids(file, LINK.findall(text))


def heading(text: str) -> str:
    """A note's first "# " heading, or ""."""
    m = re.search(r"^# (.+)$", text, re.MULTILINE)
    return m.group(1).strip() if m else ""


def without_heading(text: str) -> str:
    """`text` without its first "# " heading, which is the item's title."""
    return re.sub(r"^# .+$\n?", "", text.strip(), count=1, flags=re.MULTILINE).strip()


def session(where: str, name: str, text: str, project: str | None) -> Item:
    """A session note's item. Its date is its file name's; a note that isn't as the claude_code
    plugin writes it is still an item, with what can be read of it. The commits in its frontmatter
    (`commits: [render-box@3f2a9c1b7d4e]`) are links to them."""
    body = text
    commits: list[str] = []
    m = FRONTMATTER.match(text)
    if m:
        try:
            front: object = yaml.safe_load(m.group(1))
            body = m.group(2)
            listed: object = cast(dict[str, object], front).get("commits") if isinstance(front, dict) else None
            if isinstance(listed, list):
                commits = [commit_id(*str(c).split("@", 1)) for c in cast(list[object], listed) if "@" in str(c)]
        except yaml.YAMLError:
            pass
    stamp = datetime.strptime(name[:15], "%Y-%m-%d-%H%M")
    return Item("session", f"{where}/{name.removesuffix('.md')}", project, stamp.isoformat(timespec="minutes"),
                heading(body) or name.removesuffix(".md"), without_heading(without_related(body)),
                links=(*links_in(f"{where}/{name}", body), *commits))


def sessions(notes: Notes, project: str | None) -> list[Item]:
    where = f"{project}/{SESSIONS}" if project else SESSIONS
    folder = os.path.join(notes.root, *where.split("/"))
    try:
        names = sorted(n for n in os.listdir(folder) if SESSION_NAME.fullmatch(n))
    except FileNotFoundError:
        return []
    except OSError as err:
        raise NotesError(f"cannot read {where}: {err.strerror}") from None
    found: list[Item] = []
    for name in names:
        try:
            with open(os.path.join(folder, name), encoding="utf-8") as f:
                found.append(session(where, name, f.read(), project))
        except (OSError, UnicodeDecodeError, ValueError) as err:
            log.warning("cannot read %s/%s: %s", where, name, err, extra={"event": "notes_error", "reason": str(err)})
    return found


def items(notes: Notes) -> list[Item]:
    """Every item in the notes. Raises NotesError if a decision is malformed, as Notes.decisions does."""
    found: list[Item] = []
    for project in notes.projects():
        state = notes.state(project).strip()
        if state:
            changed = date.fromtimestamp(os.stat(os.path.join(notes.root, project, "state.md")).st_mtime)
            found.append(Item("state", f"{project}/state", project, changed.isoformat(),
                              heading(state) or f"{title(project)}: where it stands", without_heading(without_related(state)),
                              links=links_in(f"{project}/state.md", state)))
        found += [Item("decision", f"{project}/decisions/{d.name.removesuffix('.md')}", project, d.decided.isoformat(),
                       d.title, without_heading(without_related(d.body)), d.status,
                       links_in(f"{project}/decisions/{d.name}", d.body)) for d in notes.decisions(project)]
        found += sessions(notes, project)
    found += sessions(notes, None)
    found += [Item("fact", f.id, f.project, f.when.isoformat(timespec="minutes"), f.text, "") for f in facts.every(notes)]
    for e in read_exchanges(notes, date.min):
        body = e.said if not e.full else f"{e.said}\n\n{e.full}"
        found.append(Item("exchange", e.id, e.project, e.when.isoformat(timespec="minutes"), e.question, body, e.who,
                          link_ids(f"{e.log}.md", e.links)))
    return found