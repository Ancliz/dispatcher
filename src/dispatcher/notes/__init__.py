"""The notes repo: what Claude should know about each project, kept as Markdown in git.

    <project>/state.md                       where the project stands now
    <project>/decisions/NNNN-slug.md         one decision each, with YAML frontmatter
    <project>/conversations/YYYY-MM-DD.md    what was asked and answered in the project each day
    <project>/sessions/YYYY-MM-DD-HHMM-slug.md   a working session with Claude Code, summed up
    <project>/facts.md                       facts the household asked to be remembered
    conversations/, sessions/, facts.md      the same for no project

A project is a top-level folder with a state.md or a decisions folder, so other folders (Obsidian's
attachments, say) are left alone.

Notes hold only redacted text, with placeholders such as <HOST-1>, so they can go to Claude as they
are; the pre-commit hook refuses real names. The Markdown files are the truth. The full-text index
in the dispatcher's data folder is built from them, and rebuilt whenever they change.

    repo.py           Notes: the projects and what's in them; making projects and proposing decisions
    decisions.py      a decision file: reading it, and linking mentions of other decisions
    conversations.py  the day's conversation logs
    facts.py          facts the household asked to be remembered
    memory.py         every note as an item to search and read, and the links between them
    links.py          writing links between notes
    embeddings.py     the embedding model that finds notes by meaning
    index.py          Index: the index of every note, and searching it by words and meaning
    inference.py      working out which project a question is about
    brief.py          what Claude is told about a question's project
    hook.py           setting up a notes repo, and the pre-commit check for real names
"""


class NotesError(Exception):
    """A note couldn't be read, or isn't as described above. Safe to log: it never contains a note's
    text."""