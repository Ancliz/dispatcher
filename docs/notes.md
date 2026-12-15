# Notes

A separate git repo, `memory/` beside this project by default, holds what Claude should know about each project:

    <project>/state.md                       where the project stands now
    <project>/decisions/NNNN-slug.md         one decision each, with YAML frontmatter
    <project>/conversations/YYYY-MM-DD.md    what was asked and answered in the project each day
    <project>/sessions/YYYY-MM-DD-HHMM-slug.md   a working session with Claude Code, summed up when it closed
    sessions/YYYY-MM-DD-HHMM-slug.md             the same for a session in no project
    conversations/YYYY-MM-DD.md              the same for questions in no project

A project is a top-level folder with a `state.md` or a `decisions` folder, so other folders, such as
Obsidian's attachments, are left alone.

The **Claude project** dropdown in Home Assistant lists the project folders (checked every minute),
with **Automatic** (the default) and **No project**. Set it by voice ("switch Claude to the homelab
project") or in Home Assistant. Like the override, the choice is put back after Home Assistant
restarts. Set to a project, every question asked by voice goes in it. On Automatic, each question's
project is worked out on this machine, with nothing extra sent anywhere:

1. **Named:** a question naming a project goes in it. "Home lab", "home-lab" and "homelab" all
   name `homelab`.
2. **From the notes:** otherwise, the project whose `state.md` and accepted decisions share the most
   words with the question, if at least two (a placeholder such as `<HOST-1>` counts twice, being
   specific; short and common words don't count).
3. **Carrying on:** otherwise, a question that says "continue", "carry on", "keep going", "next
   step", "where were we" and the like goes in the last question's project, if it was asked in the
   last 6 hours.

If two projects are named, or the runner-up shares at least 60% as much as the best, it's ambiguous,
so it asks. The reply is "Hold on.", then the satellite asks "Is that about homelab or networking?"
and listens without the wake word. Answer "the homelab one", or "neither of them" for no project; a
bare "homelab" goes to the language model, which passes it on through `script.claude_pick_project`.
Nothing is sent to Claude until you answer, "cancel that" drops the question, and it's forgotten
after 3 minutes. Without a satellite to ask on, the reply asks instead, and you answer "the homelab
one" with the wake word.

A `quick` or `think` question in a project goes to Claude with a brief: the project's `state.md`,
then the accepted decisions that best match the question (up to five, each cut at 2,000 characters),
then the question. `state.md` comes first with a cache breakpoint after it, so questions in the same
project reuse it until it changes. It goes with every question, so keep it short: over
`DISPATCH_STATE_BUDGET` characters (8,000, about 2,000 tokens) logs a warning. The brief is redacted
again before it's sent, since an edit that hasn't been committed hasn't been through the hook; a real
name found there is replaced and logged as a warning. If the notes can't be read, the question goes
without them and a warning says why.

Notes hold **only redacted text**, with placeholders such as `<HOST-1>` for real names, so they can be
sent as they are. A pre-commit hook runs the gateway over what's staged: it refuses a commit with a
real name in it (folder and file names included), saying which placeholder to write instead, and
warns about architecture terms. To make the repo, with its README, `.gitignore` and hook (it commits
nothing):

```sh
.venv/bin/dispatcher notes init              # --notes DIR for somewhere else
.venv/bin/dispatcher notes check FILE...     # what the hook does, for any files
.venv/bin/dispatcher notes redact FILE...    # put the placeholders in, in place
.venv/bin/dispatcher restore homelab/state.md   # read it with the real names
.venv/bin/dispatcher notes search homelab "when do backups run"
.venv/bin/dispatcher notes proposed           # decisions from answers, waiting for review
```

Running `notes init` again leaves the repo alone and rewrites only the hook, which is how an existing
repo picks up a change to it.

A decision's frontmatter has `project`, `date`, `status` (`accepted`, `superseded` or `proposed`)
and, when superseded, `superseded_by` with the newer decision's file name. Only accepted decisions
are given to Claude or used to work out a project; superseded ones are kept for the record.

When a question in a project settles something, Claude ends its answer with a `MEMORY:` block, and
the dispatcher writes it as the project's next decision with `status: proposed`, uncommitted. It's
written as Claude wrote it, with placeholders, and redacted once more in case. The answer itself says
"Proposed as decision network/0003-..., for review", and the block isn't read aloud. If it would
replace an earlier decision, it says so with a link, and `supersedes` in its frontmatter; the earlier
one is left as it is. To review: `notes proposed` lists them, or look at `git status` in the repo.
Accept one by setting its `status` to `accepted` (and marking any decision it replaces `superseded`,
with `superseded_by`), then commit; reject one by deleting it. A question without a project keeps
nothing. Link notes with standard Markdown (`[foo](0007-foo.md)`), not
`[[wikilinks]]`, so links work everywhere.

The Markdown files are the truth. Search uses a full-text index in `data/notes.db` of every note:
each project's `state.md`, its decisions, the session notes and every exchange in the conversation
logs. It's rebuilt from the files whenever any of them is added, removed or edited, so it can be
deleted at any time. A malformed decision stops the index being rebuilt, and the error names the
file.

Search matches words and meaning. The words are SQLite's full-text search, ranked by BM25 with a
title's words counting three times. The meaning comes from a small embedding model,
bge-small-en-v1.5, which runs on this machine's CPU through fastembed: each note is turned into a
vector, and so is the search, so "the fish tank light" finds a note about the aquarium lamp. Only
the redacted notes are embedded, and nothing leaves the house. The two rankings are merged by
reciprocal rank fusion, so a note found both ways comes first. A note found by meaning alone must
be at least 0.6 similar, which keeps small talk out (measured: paraphrases scored 0.62 to 0.81, small
talk 0.48 to 0.56). A search takes a few milliseconds. Vectors are cached in `data/embeddings.db` by
text, so a rebuild embeds only notes that changed; the first build of 53 notes took about 5 s.

The image has the model (about 280 MB with its runtime) and never downloads it. Outside the image,
it's downloaded once to `DISPATCH_MODELS` (`data/models`). `DISPATCH_EMBEDDINGS=0` searches by words
alone, and so does a model that can't load, with one warning in the log.

Each note has an id, which is where it is in the repo without `.md`, so it's also what a link
points at: `homelab/state`, `homelab/decisions/0003-move-backups`,
`homelab/sessions/2026-12-14-1030-slow-backups`, and for one exchange,
`homelab/conversations/2026-12-05#e0905`. That last part is the exchange's anchor, an Obsidian block
id at the end of its question (`^e0905`: the time, with `-2` and so on for more in the same minute).
Exchanges logged before anchors were added are numbered by their place in the day's log instead
(`#n3`).

The repo can be opened as an Obsidian vault for reading and review; Obsidian's window layout is
gitignored. To read it on the phone, sync it with git or Syncthing rather than Obsidian Sync.

## Conversation logs

Every question Claude answers is added to the day's log: in the project's own `conversations/`
folder, or the top-level `conversations/` for a question in no project (or whose project has since
been renamed). The exchanges of one conversation (a thread, so including follow-ups) go under one
heading with its time and number; a later question in an earlier conversation gets a new heading.
The local language model's own answers go in the same logs, as **Local model:**, under a "local
conversation" heading for each conversation in Home Assistant; ollama-primer passes them on (see
[The local model's own answers](voice.md#the-local-models-own-answers)). Each exchange is the question and Claude's spoken line, with the full answer folded
away in an Obsidian callout. Like the rest of the notes it's redacted, so it shows placeholders;
`restore` puts the names back for reading. The commit hook still refuses a real name in a log, but
doesn't warn about architecture terms there, since each was approved when it was sent (or, for the
local model's, never left the house). House commands aren't logged. `DISPATCH_CONVERSATIONS=0` turns
the logs off.

The logs, like every other note, are read back by the local model's `search_memory` and
`read_memory` tools, with the real names put back, so either model's earlier answers can be found,
and an exchange a new question clearly refers to is recalled (see [Recall](#recall)).

## Session notes

The claude_code plugin (in the claude-runner repo) writes these when a session with Claude Code
closes: the session sums itself up in one more turn, and the plugin writes, fully redacted and
uncommitted for review:

- `<project>/sessions/YYYY-MM-DD-HHMM-slug.md`: the goal, what was found, the decisions it proposed
  (linked), open threads, the next step and a link to the day's conversation log. Its frontmatter has
  the project, the date, when it opened and closed, the conversation (thread) and Claude Code's
  session id.
- Proposed decisions, as an answer's `MEMORY:` block makes them.
- A revised `state.md`, replacing the old one, so `git diff` shows what the session changed. Over
  `DISPATCH_STATE_BUDGET` logs a warning, as for briefs.

The next session in the project starts from a brief, not from an old transcript: `state.md`, the
latest session note's open threads and next step, and the decisions that match its first request,
with the real names put back, since Claude Code works with them. That keeps each session's context
short and current: what's settled lives in the notes, and an old transcript comes back only as an
exchange the request clearly refers to (see [Recall](#recall)). The commit hook checks session notes like
any other note.

## Links

Notes link to each other with standard Markdown links, relative to their file, so they work in Obsidian
and on any Markdown viewer. One exchange is linked by its anchor: `../conversations/2026-12-05.md#^e0905`.
The dispatcher writes the links it's sure of when it writes a note:

- A decision proposed by an answer ends in "Proposed in [the conversation](...)", linking the exchange,
  and the day's log links back to the decision, as it always has.
- A Claude Code session note links each of its turns' exchanges under `## Conversation`, and a decision
  the session proposed ends in "Proposed in [the work session](...)".
- A new decision or session note gets a related block at its end: the notes most like it in meaning,
  by recall's rules, up to 3:

  ```markdown
  <!-- related: links added by the dispatcher; edit outside these lines -->
  ## Related

  - [Run a cable to the garage node](0002-cable-to-garage-node.md) (decision, 2026-12-04)
  <!-- /related -->
  ```

  It's written once, when the note is, and never rewritten, so the notes don't change by themselves
  under review. A model's link (`link_memory`, for Claude Code, coming with the memory server) is added
  to the block, with why. What's in the block is kept out of the note's text for search, so other
  notes' titles don't change what it's found by, but its links count.

Only decisions, session notes and states are written to; a day's log is only ever added to, so an
exchange is linked to but never from. Every link is in the index both ways, so `read_memory` shows a
note's links, what links to it, and the notes like it in meaning, worked out when it's read and so
always current. A link to a note that isn't there is left out.

An exchange logged before anchors were added has no block id in its log, so a link to it (`#^n3`, its
place in the log) is followed by the index and `read_memory`, but Obsidian opens the day's log at the
top rather than at the exchange. Old logs aren't rewritten to add the ids.

## Facts

"Remember the shed key is under the pot": the local model calls `remember`, and the fact goes, redacted,
as one dated line in `facts.md`, in the project if one was named, or at the top of the repo:

```markdown
# Facts

Things the household asked to be remembered, newest last.

- 2026-12-15 09:05: The shed key is under the pot. ^f202612150905
```

Each fact is a note (`kind: fact`), with the id `facts#f202612150905`, so search finds it, and recall
can offer it unasked: "where's the shed key?" brings it back. Facts are short, so recall is less sure
of them: measured on 2026-12-15 with three made-up facts, "where's the shed key" (0.79) and "what's the
wifi password" (0.74) were recalled, "where did I put the spare fuses" (0.72) wasn't, and "is the
fridge door open" (0.75) wrongly brought back the fact that mentions the fridge. A recalled note is
offered for the model to use only if it fits, and the instructions have it search the memory when
asked where something is kept, which finds what recall misses. "Forget that" calls `forget`, which forgets
the newest fact, or one by its id, after a spoken yes on the satellite, as cancelling a job does; the
fact is the one asked about, even if another is remembered before the yes. There's no fixed sentence
for remembering: "remember that thing about the garage?" is a question, which only the model can tell
apart. Claude Code remembers through the memory server, but can't forget.

## Commits

The commits in the household's code are notes too, so "why does the router do this?" finds the commit
and the decision behind it. claude-runner reads every commit on every branch (merges left out) in each
project's folders and every repo under its `repos` folders, apart from `repos_exclude`, and the
claude_code plugin syncs them every 30 minutes, keeps them fully redacted in
`data/plugins/claude_code/commits.json`, and gives them to the index. A commit's id is
`commits/<repo>/<its hash's first 12 characters>`; its project is the one whose folders its repo is in,
or none. A commit names the decisions it carries out in trailers, by id or, in its project, by number:

```text
Move the backups off the render box

Decision: homelab/decisions/0003-move-backups
Decision: 0004
```

A link to a decision by its number alone (`homelab/decisions/0003`) finds the decision with that
number. A Claude Code session note lists what was committed in its project while it was open, under
`## Commits` and as `commits:` in its frontmatter, which link to them. Recall leaves commits out (it
was measured without them); search, links and `read_memory` find them, and `kind: commit` searches only
them. While the index is rebuilt in a thread, as after a sync, a search uses it as it was rather than
waiting. With 501 commits, the first build, embedding them all, took about 11 s, once; after that a
rebuild takes about 35 ms.

## The memory server, for Claude Code

The dispatcher serves the memory to Claude Code as an MCP server at `/mcp`, with five tools:
`search_memory`, `read_memory` and `remember` (the local model's own), `link_memory` (a link with
why, in the first note's related block) and `propose_decision` (written as `proposed`, with
`proposed_by: Claude Code`, and given a related block). Its instructions tell Claude Code to search
whenever something from before comes up, link notes that belong together, propose a decision when
something is settled, and remember a fact when asked to. Forgetting isn't there: it waits for a spoken
yes, which only a satellite can hear.

- **Who can reach it:** every request needs the bearer token, `DISPATCH_MCP_TOKEN`; without it set, there's
  no `/mcp`. A request with an `Origin` header, which only a browser sends, is refused, so a web page
  can't reach it.
- **Names:** what it reads has the real names put back, as decided for Claude Code, and then secrets and
  personal details are taken out again by the gateway's secrets-only mode. If the gateway can't run,
  notes go as stored, with placeholders. What it writes is fully redacted, like every note, and left
  uncommitted for review.
- **By voice:** claude-runner gives each session the server, when it has the token as
  `CLAUDE_RUNNER_MEMORY_TOKEN`, and allows its five tools.
- **At the keyboard,** once for every project:

  ```sh
  claude mcp add --transport http --scope user memory http://127.0.0.1:11437/mcp \
      --header "Authorization: Bearer <DISPATCH_MCP_TOKEN's value>"
  ```

It's MCP's Streamable HTTP transport without sessions or an event stream: each POST is one JSON-RPC
message answered with JSON, and GET and DELETE are refused (405), which the protocol allows. Checked
with the official MCP Python client (mcp 2.3): it starts, lists the tools, calls them and closes.

## Recall

Before a question is answered, the notes it clearly refers to are found by meaning and given with it,
unasked, so "what cable are we running to the garage" brings back the decision about the garage
node's cable. Recall is stricter than a search, since nobody asked for it:

- It works by meaning only, with the embedding model; words alone are too loose (on "tell me a joke",
  "tell" matched "Tell me about Genghis Khan"). Without the model nothing is recalled.
- A note must be at least 0.74 similar (`RECALL_FLOOR`), at most 2 are given, and never a superseded
  decision.
- An exchange must have an answer of at least 120 characters, which leaves out logged small talk
  ("thanks", "good morning") and one-liners.
- Exchanges from the last 30 minutes aren't recalled: that's the conversation going on now, which the
  model already has.

Measured on the real notes on 2026-12-15 with sentences written for it: 10 of 11 paraphrases of
earlier questions and decisions recalled the right note (the one missed scored 0.73), and none of 20
house commands, small talk and new questions recalled anything. Each recall logs `memory_recalled`
with the best score, offered or not, so the floor can be tuned from real use.

Where it goes:

- **The local model:** ollama-primer asks `POST /recall` for each new question (waiting at most
  300 ms), and adds the note it gets, with the real names, to the question in what the model reads:
  the notes' ids and a short part of each, and that `script__read_memory` reads one in full. Home
  Assistant's own request isn't changed, and the conversation log keeps the question as it was said.
- **Claude:** a `quick` or `think` question's brief gets the recalled notes, redacted, after the
  decisions and before the question, whether it's in a project or not. Notes already in the brief
  (the project's state and matching decisions) aren't given twice.
- **Claude Code:** a new session's first turn gets them too, with the real names, after where the
  last session left off and the decisions.