"""Setting up a notes repo, and the check its pre-commit hook runs: notes hold only redacted text, so a
real name refuses the commit, and an architecture term is a warning."""

import os, re, stat, subprocess
from collections.abc import Iterable
from dataclasses import dataclass

from dispatcher.notes.conversations import conversation_log
from dispatcher.privacy.gateway import PrivacyGateway

GITIGNORE = """\
# Obsidian's window layout changes on every open; the rest of .obsidian is settings worth keeping
.obsidian/workspace.json
.obsidian/workspace-mobile.json"""

README = """\
# Notes

What Claude should know about each project. Only redacted text goes here: placeholders such as <HOST-1> stand for real names, which never leave the machine. The pre-commit hook refuses a commit that has a real name in it, and warns about architecture terms.

    <project>/state.md                       where the project stands now
    <project>/decisions/NNNN-slug.md         one decision each
    <project>/conversations/YYYY-MM-DD.md    what was asked and answered in the project each day, written by the dispatcher
    <project>/sessions/YYYY-MM-DD-HHMM-slug.md   a working session with Claude Code, summed up when it closed
    conversations/YYYY-MM-DD.md              the same for questions in no project
    sessions/YYYY-MM-DD-HHMM-slug.md         the same for sessions in no project
    <project>/facts.md                       facts the household asked to be remembered, one a line
    facts.md                                 the same for facts in no project

A project is any top-level folder with a state.md or a decisions folder.

A decision starts with YAML frontmatter:

    ---
    project: <project>
    date: 2026-12-04
    status: accepted        # or superseded, or proposed
    superseded_by: 0009-new-way.md   # only when superseded
    ---
    # The decision's title

Only accepted decisions are given to Claude. Superseded ones stay for the record. Proposed ones are written by the dispatcher from Claude's answers, uncommitted: accept one by setting its status to accepted (marking any decision it replaces superseded) and committing it, or delete it. Link with standard Markdown, [like this](0007-foo.md), not [[wikilinks]], so links work everywhere. Open the folder in Obsidian to read and review; edit as plain Markdown. To read a note with the real names put back:

    <dispatcher>/.venv/bin/dispatcher restore <project>/state.md"""

HOOK = """\
#!/bin/sh
# Refuses a commit with real names in it; warns about architecture terms. Written by
# 'dispatcher notes init'. The dispatcher's private term list decides what counts as a name.
exec env PYTHONPATH={src} {python} -m dispatcher notes check --staged"""


@dataclass(frozen=True)
class Finding:
    """What the check found in one file: real names (refused) and architecture terms (a warning)."""
    path: str
    identifiers: dict[str, str]  # the placeholder it would get -> the name, shown only on this machine
    architecture: list[str]


def check(gw: PrivacyGateway, files: Iterable[tuple[str, str]]) -> list[Finding]:
    """Run the gateway over each (path, text) without saving anything: a note must already be
    redacted. The folder and file names are checked too, as words, since they end up in briefs.
    Architecture terms in a conversation log aren't reported: each was approved when it was sent."""
    found: list[Finding] = []
    for path, text in files:
        words = re.sub(r"\.md$|[/\\]", " ", path)
        out = gw.redact(f"{words}\n{text}", save=False)
        architecture = [] if conversation_log(path) else out.architecture
        if out.replaced or architecture:
            found.append(Finding(path, out.replaced, architecture))
    return found


def staged_notes(repo: str) -> list[tuple[str, str]]:
    """The Markdown files staged in `repo`, as (path, staged text)."""
    names = subprocess.run(["git", "-C", repo, "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"],
                           check=True, capture_output=True).stdout.decode().split("\0")
    files: list[tuple[str, str]] = []
    for name in names:
        if name.endswith(".md"):
            blob = subprocess.run(["git", "-C", repo, "show", f":{name}"], check=True, capture_output=True).stdout
            files.append((name, blob.decode("utf-8", errors="replace")))
    return files


def init(root: str, python: str, src: str) -> list[str]:
    """Make `root` a notes repo: git, the folders, a README, a .gitignore and the pre-commit hook, which
    runs the dispatcher package in `src` with `python`. Leaves anything already there
    alone, except the hook, which is rewritten. Commits nothing. Returns what was made."""
    made: list[str] = []
    os.makedirs(root, exist_ok=True)
    if not os.path.isdir(os.path.join(root, ".git")):
        subprocess.run(["git", "init", "-q", root], check=True)
        made.append("a git repo")
    for name, content in [("README.md", README), (".gitignore", GITIGNORE)]:
        path = os.path.join(root, name)
        if not os.path.exists(path):
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            made.append(name)
    hooks = subprocess.run(["git", "-C", root, "rev-parse", "--git-path", "hooks"], check=True,
                           capture_output=True, text=True).stdout.strip()
    hook = os.path.join(hooks if os.path.isabs(hooks) else os.path.join(root, hooks), "pre-commit")
    os.makedirs(os.path.dirname(hook), exist_ok=True)
    with open(hook, "w", encoding="utf-8") as f:
        f.write(HOOK.format(python=python, src=src))
    os.chmod(hook, os.stat(hook).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    made.append("the pre-commit hook")
    return made