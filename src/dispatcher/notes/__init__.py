"""The notes repo: what Claude should know about each project, kept as Markdown in git.

    <project>/state.md                       where the project stands now
    <project>/decisions/NNNN-slug.md         one decision each, with YAML frontmatter
    <project>/conversations/YYYY-MM-DD.md    what was asked and answered in the project each day
    conversations/YYYY-MM-DD.md              the same for questions in no project

A project is a top-level folder with a state.md or a decisions folder, so other folders (Obsidian's
attachments, say) are left alone.

Notes hold only redacted text, with placeholders such as <HOST-1>, so they can go to Claude as they
are; the pre-commit hook refuses real names. The Markdown files are the truth. The full-text index
in the dispatcher's data folder is built from them, and rebuilt whenever they change.

    repo.py           Notes: the projects and what's in them; making projects and proposing decisions
    decisions.py      a decision file: reading it, and linking mentions of other decisions
    conversations.py  the day's conversation logs
    index.py          Index: the full-text index of decisions, and searching it
    inference.py      working out which project a question is about
    brief.py          what Claude is told about a question's project
    hook.py           setting up a notes repo, and the pre-commit check for real names
"""


class NotesError(Exception):
    """A note couldn't be read, or isn't as described above. Safe to log: it never contains a note's
    text."""