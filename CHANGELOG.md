# Changelog

## Unreleased

## 0.5.0 - 2026-12-15

The notes become a memory: everything in them is indexed, searched by meaning, linked and recalled, for
the local model and for Claude Code. Plugins can ask for a spoken yes.

### Added

- The local language model's own answers go in the day's conversation logs beside Claude's, as
  "Local model", posted by ollama-primer to the new `POST /conversations/local`. House commands and
  questions handed to Claude aren't logged.
- The local model's `search_memory` and `read_memory` tools (and scripts) search and read every note:
  project states, decisions, Claude Code session notes and what either model was asked and answered,
  by words, project, kind and dates, and one note by its id or a day's exchanges by its date.
- Notes are found by meaning as well as words: a small embedding model (bge-small-en-v1.5, in the
  image) runs on the CPU, and the two rankings are merged. `DISPATCH_EMBEDDINGS=0` turns it off. The
  image is about 280 MB bigger.
- Recall: before a question is answered, the notes it clearly refers to (by meaning, at least 0.74
  similar, at most 2, no small talk or the conversation going on now) are given with it: to the local
  model through ollama-primer and the new `POST /recall`, and in Claude's briefs, whether or not the
  question is in a project.
- Notes link to each other: a proposed decision says which exchange it came from, a new decision gets
  a related block of the notes most like it (written once), and the index keeps every link both ways,
  so `read_memory` shows a note's links, what links to it and the notes like it. Each exchange's id is
  returned when it's written.
- The memory is an MCP server at `/mcp` for Claude Code, by voice and at the keyboard: search and read
  it with the real names (secrets still taken out), link notes and propose decisions, fully redacted.
  `DISPATCH_MCP_TOKEN` turns it on.
- Facts: the local model's `remember` and `forget` tools (and scripts) keep facts in `facts.md`,
  redacted, where search and recall find them; forgetting waits for a spoken yes. The memory server
  has `remember` too.
- Commits are in the memory: plugins can add notes to the index (`index.add_source`), claude_code
  adds every commit in the household's repos, and a link to a decision by its number alone finds it.
  A search during a rebuild uses the index as it was rather than waiting.
- Plugins can ask for a spoken yes (`ctx.confirm`) and read a switch that asks for more care
  (`ctx.switched_on`), which claude_code uses for approvals.
- The notes index covers every note, not only decisions, and each note has an id that's also its
  link target. Each exchange in a conversation log ends in an anchor (`^e0905`) for linking to it.

### Removed

- The local model's `search_decisions` tool and script: `search_memory` with `kind: decision` does it.

### Changed

- The Home Assistant scripts' descriptions and the suggested instructions for the local model are
  shorter, about 1,000 tokens less of its prompt, with the same routing meant.

## 0.4.0 - 2026-12-14

Plugins can claim questions and keep a conversation going, which Claude Code sessions use, and
conversation mode no longer gets stuck.

### Added

- Plugins can see whether the Local only switch is on, as `ctx.local_only()`, so one that sends
  anything to Claude can refuse while it is.
- Plugins can claim questions on their way to Claude (`ctx.claim_questions`), turn conversation mode
  on (`ctx.start_talking`) and keep it from turning itself off while they wait on something slow
  (`ctx.keep_talking`).
- The notes repo takes session notes (`<project>/sessions/`) and revised states from plugins:
  `Notes.write_session`, `latest_session` and `write_state`.
- The Grafana dashboard has Claude Code rows (requests, sessions, write-ups), from the claude_code plugin's events.

### Fixed

- Conversation mode no longer gets stuck asking the satellite to listen about twice a second. It
  asked again in the half second between the clip and the listen opening, which cancelled each
  listen, and could leave linux-voice-assistant listening without sending audio until it restarted.
  It now waits a second before asking, so a listen the satellite opens itself comes first; gives a
  listen 3 seconds to start; ignores the idle Home Assistant reports just after a listen opens; and
  turns itself off if listens keep ending at once.
- "Let's talk" works again after the dispatcher restarts mid-conversation. The switch was left on,
  so turning it on changed nothing; it's now read when Home Assistant connects, and turned off if
  it was left on.

## 0.3.0 - 2026-12-13

The local model reads the shared notes, jobs and monitoring itself, and anything destructive waits
for a spoken yes.

### Added

- The local model has tools of its own over the shared notes and jobs: listing and reading the notes
  projects, searching their decisions, listing the jobs and cancelling one, and seeing and changing
  where answers go. Each is a script in the Home Assistant package, named as its tool, that sends the
  new `tool` action to `/voice`. Nothing leaves the house, so results have the real names in place
  of the notes' placeholders. The tools don't name a model. Each call is logged as `tool_called`.
- Monitoring tools for the local model, over the house's Prometheus and Loki: `whats_down`,
  `recent_restarts`, `host_status` (the NAS too), `network_status`, `log_errors` and `search_logs`.
  They only read, and the model fills in a machine, service, words or hours rather than writing
  queries. Set `DISPATCH_PROMETHEUS_URL` and `DISPATCH_LOKI_URL` to have them.
- Anything destructive waits for a spoken yes. A tool with a `confirm` function, such as
  `cancel_job`, doesn't run when the model calls it: the satellite asks the call back as a question
  with `assist_satellite.ask_question`, and it runs only if you say yes. The answer comes back to the
  dispatcher, never to the model. Logged as `confirm_asked` and `confirm_answered`.
- Plugins can add tools with `ctx.add_tool`, with `confirm` for destructive ones.
- `tools/script_groups.py` puts the package's scripts into categories and labels in Home Assistant.

### Changed

- `ask_claude`'s description no longer claims questions about the notes, jobs, where answers go or
  the monitoring; the suggested instructions send those to the new scripts.
- The routing check takes every script from the package, and reports a call to a tool script by the
  tool's name.

## 0.2.0 - 2026-12-12

Plugins, a secrets-only mode for full context, conversation mode and the code in one package.

### Added

- Plugins: `DISPATCH_PLUGINS` names Python modules that add job kinds and voice actions through a
  `setup(ctx)` function. A plugin that fails to load, start or stop is logged and left out, and the
  service runs on. `/health` lists the plugins that loaded. See [docs/plugins.md](docs/plugins.md).
- A secrets-only mode for the gateway, `redact(text, names=False)`: it replaces only secrets
  (tokens, passwords, keys, long random strings) and personal details (emails, phone numbers, postal
  addresses, coordinates), and lets names, network addresses and architecture through.
  `dispatcher redact --secrets-only` shows what it would send. The full mode stays the default.
- Australian postal addresses are replaced in both modes: street addresses with an optional unit,
  suburb, state and postcode, a suburb with its state and postcode, and PO boxes.
- A password in credentials before a host (`https://user:password@host`) is replaced as a secret,
  where nothing else caught it.
- "Create a project called ..." makes a notes project by voice, with a starting `state.md`, and
  puts new questions in it. The language model can do the same through `script.claude_create_project`.
- Conversation mode: "Let's talk" has the satellite listen again after every reply, without the wake
  word, until "That's all" or `DISPATCH_TALK_MINUTES` of silence.
- A Local only switch (`input_boolean.claude_local_only`) that stops anything going to Claude.
  The local model answers instead. Repeating, cancelling and choosing where answers go still work.
- If Home Assistant refuses the sink an answer was meant for, the answer is tried once more on the
  satellite last spoken to, or else the default sink. It's never louder than quiet hours allow.
- `tools/route_check.py --reply` flags a reply that calls another tool after asking Claude.

### Changed

- The code is one `dispatcher` package of subpackages. Run it with `dispatcher` or
  `python -m dispatcher` instead of `src/dispatcher.py`. Run `dispatcher notes init` once to rewrite
  the notes repo's pre-commit hook.
- `Gateway` is now `PrivacyGateway`, and `GatewayError` is now `PrivacyGatewayError`.
- The README is split into guides under `docs/`.
- Each project's conversation logs are kept in `<project>/conversations/`. Questions in no project
  still go in the top-level `conversations/`.
- The Home Assistant package and sentences live in `homeassistant/config`, laid out as they go in
  Home Assistant's config folder.

### Fixed

- Every announcement now waits for the satellite to finish speaking. Before, an answer requeued
  after a restart could cut it off.
- "What did Claude say" no longer reads an older answer while the newest question is pending. The
  local model took that answer for an error and talked over Claude.
- The local model is told, in its instructions and in a note on `/voice` replies, not to fetch or
  give its own answer once Claude has a question. In 32 test replies this went from 9 doing so to 0.
- `tools/route_check.py` reads the primer's `last_request.json`.
- `POST /jobs` with a body that isn't JSON says "must be a JSON object". `/voice` with an action
  that isn't a string returns 400 instead of 500.

### Removed

- Unused code: `Answer.usage`, Claude's retries, `Decision.number`, `Notes.projects_dir` and the
  `current_job` context variable.

## 0.1.3 - 2026-12-05

### Added

- A daily log of every question Claude answers, in `conversations/YYYY-MM-DD.md` in the notes repo.
  It's redacted like the other notes. `DISPATCH_CONVERSATIONS=0` turns it off.

### Changed

- A project is any top-level folder of the notes repo with a `state.md` or a `decisions` folder,
  instead of a folder under `projects/`.

## 0.1.2 - 2026-12-05

### Added

- A question asked within five minutes of Claude's last answer carries on its conversation and
  project, unless it's clearly about another project.
- `tools/route_check.py` replays Home Assistant's request to the local model and shows where a list
  of sentences would go.

### Changed

- Claude now answers small talk and quick facts too, and passes requests to control the house back
  to the local assistant.
- `ask_claude`'s description covers everything but the house and asks for your words as you said them.

## 0.1.1 - 2026-12-04

### Added

- "Claude, tell me more" and "follow up with Claude, ..." continue the last answered question's
  thread, in its project and kind.
- The last exchanges of a thread are sent to Claude as conversation turns, cached, with a summary of
  the ones before them.

## 0.1.0 - 2026-12-04

The first release: a privacy-preserving gateway between Home Assistant and Claude, with a job queue,
spoken answers, voice commands and a notes repo. 0.1.0 adds nothing to 0.0.15.

## 0.0.15 - 2026-12-04

### Added

- An answer that settles something ends with a `MEMORY:` block, which is never spoken. It's written
  to the project's notes as a proposed decision for review. `notes proposed` lists them.

## 0.0.14 - 2026-12-04

### Added

- Each question tells Claude the local date and time.

## 0.0.13 - 2026-12-04

### Fixed

- A note's file name, such as `0001-separate-iot-network`, is no longer mistaken for a secret key.

## 0.0.12 - 2026-12-04

### Added

- A question's project is worked out from the project it names or shares the most words with.
- "Switch Claude to the ... project", "Claude, no project" and "Claude, work out the project
  yourself" set the project. When the project is unclear, Claude asks which one and sends nothing
  until you answer.

## 0.0.11 - 2026-12-04

### Added

- A question in a project goes to Claude with that project's `state.md` as cached background, and
  with the accepted decisions that best match it.

## 0.0.10 - 2026-12-04

### Added

- The notes store: each project's `state.md` and decisions, kept as redacted Markdown and indexed
  for full-text search. The `notes init`, `check`, `redact` and `search` commands and `restore`
  work on the notes by hand. Jobs carry a project.

## 0.0.9 - 2026-12-04

### Added

- A quick voice question is acknowledged at once, and Claude's spoken line follows as soon as it's
  written.

### Changed

- `dispatcher.py` is split into `announcer.py` and `voice.py`, and `ha.py` is renamed
  `homeassistant.py`.

## 0.0.8 - 2026-12-03

### Added

- Metrics for announcing.
- Asking Claude by voice through Home Assistant: a package, custom sentences and `POST /voice`.
- `POST /override` sets where answers go, from a loosely matched spoken name.

## 0.0.7 - 2026-12-03

### Added

- Metrics for Claude.
- Finished answers are spoken in the room you're in, through the sinks and areas in
  `data/targets.yaml`, with quiet hours. `POST /announce` does the same for automations.

### Changed

- All code is type-checked with pyright, strictly for the gateway, Home Assistant and Claude
  modules.

## 0.0.6 - 2026-12-02

### Added

- Metrics for learning.
- The `quick` and `think` kinds ask Claude through the redaction gateway. Web search is optional,
  and `DISPATCH_MODE=capture` saves requests to disk without sending them.

## 0.0.5 - 2026-12-02

### Added

- Metrics for held jobs.
- Identifiers are learned from Home Assistant's areas, devices, entities, people and places, and
  refreshed every `DISPATCH_LEARN_HOURS`.

## 0.0.4 - 2026-12-02

### Added

- Metrics for the redaction gateway.
- A job whose redacted text still mentions an architecture term is held until approved.
  `POST /jobs/{id}/approve` sends it, and `POST /jobs/{id}/cancel` cancels it.

### Changed

- Code moves to `src/`, configs to `config/` and the dashboard to `grafana/`.

## 0.0.3 - 2026-12-01

### Added

- Metrics for the job queue at `GET /metrics`, and a Grafana dashboard.
- The redaction gateway: identifiers become typed placeholders such as `<HOST-1>` and are restored
  in answers. If anything goes wrong, nothing is sent.

## 0.0.2 - 2026-12-01

### Added

- An SQLite job queue run by a pool of workers. Jobs are added with `POST /jobs` and read with
  `GET /jobs/{id}`.

## 0.0.1 - 2026-12-01

### Added

- The service skeleton: Docker image, compose file and structured logging.