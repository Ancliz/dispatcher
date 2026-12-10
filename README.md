# Dispatcher

Lets the house assistant hand heavy questions to Claude without making you wait, and without sending
anything that identifies your home. The local assistant answers straight away and queues the job
here; the dispatcher strips names, addresses and the shape of your setup, sends what's left to a
worker, and speaks the answer in the room you're in when it's done.

Version 0.1.3. You ask by voice through Home Assistant. It queues the question, redacts it, holds it
if it mentions your architecture, asks Claude, and speaks a short answer on the speaker nearest you.
Questions can belong to a project in the notes repo, and Claude gets that project's background.

## Setting up

```sh
cp .env.example .env
mkdir -p data/private && cp config/terms.example.yaml data/private/terms.yaml  # then fill in your own
cp config/targets.example.yaml data/targets.yaml                               # and your speakers
docker compose up -d --build
curl http://localhost:11437/health
curl http://localhost:11437/metrics
```

## Jobs

Jobs are kept in `data/jobs.db`, so they survive a restart. Jobs that were running when the service
stopped run again when it starts. `DISPATCH_CONCURRENCY` jobs run at once.

```sh
# Queue a job. It answers 202 at once with the id
curl -X POST localhost:11437/jobs -d '{"kind": "echo", "request": "hello"}'
# Continue a thread by giving the id of its first job
curl -X POST localhost:11437/jobs -d '{"kind": "echo", "request": "more", "thread": 1}'
# Put a job in a notes project (a folder in the notes repo)
curl -X POST localhost:11437/jobs -d '{"kind": "quick", "request": "...", "project": "homelab"}'

curl localhost:11437/jobs/1                    # one job
curl localhost:11437/jobs/latest               # the newest job
curl 'localhost:11437/jobs/latest?status=done' # the newest finished job

curl -X POST localhost:11437/jobs/2/approve       # send one held job anyway
curl -X POST localhost:11437/jobs/latest/approve  # the newest held job ("send it anyway")
curl -X POST localhost:11437/jobs/3/cancel        # cancel a queued, held or running job
curl -X POST localhost:11437/jobs/latest/cancel   # the newest unfinished job ("cancel that")
```

A job's status is `queued`, `held`, `running`, `done`, `failed` or `cancelled`. A failed job's
`error` says why.

Kinds:
- `quick` asks a fast model (`claude-haiku-5-5` at low effort, by default).
- `think` asks a bigger one (`claude-opus-5-5` at high effort, by default), for planning and harder
  questions.
- `echo` waits `DISPATCH_ECHO_SECONDS`, then returns its request, which is announced. It's for
  testing the queue and the speakers without Claude.
- `redact` returns exactly what would be sent to Claude, with its placeholders saved. It goes through
  the same hold as `quick` and `think`, so it's for testing those.

### Asking Claude

`quick` and `think` redact the request, send it, and put the real names back into the answer. A
finished job's `say` is a line of at most two sentences, for speaking; `result` is the full answer in
Markdown.

```sh
curl -X POST localhost:11437/jobs -d '{"kind": "quick", "request": "why does my NAS fan spin up at night?"}'
curl 'localhost:11437/jobs/latest?status=done'  # say and result
```

- Claude may search the web, `DISPATCH_SEARCH_USES` times per answer. Its queries can only contain
  what it was sent, which has no real names, and it's told to search for general information only.
- If Claude declines a `think` question, Anthropic's servers retry it on another model
  (`DISPATCH_THINK_FALLBACKS`). A declined `quick` question fails, with the reason in `error`.
- The system prompt never changes, and is marked for caching. It's shorter than the least the API
  will cache, so it starts being cached when step 10 adds the project notes after it.
- `DISPATCH_MODE=capture` saves each request to `data/captures/` instead of sending it, and answers
  "Captured; nothing was sent." It needs no API key.

### Held jobs

A job that would send something out (`redact` now, the Claude kinds later) is checked when it's
added. If its redacted text still mentions an architecture term, it's `held` instead of queued; the
202 answer lists the terms in `held_for`, and the job's `reason` keeps them. They never leave the
house. Approving sends that one job, once; a later job that mentions the same terms is held again.
Every approval is logged as a warning.

A queued job is checked again just before it runs, in case the term list changed, unless it was
approved. If the gateway can't run, such jobs are refused with a 503 and nothing is queued.

## Announcing

When a `quick`, `think` or `echo` job finishes, its `say` line (or, for `echo`, its result) is spoken
in the room you're in. A failed job says "Sorry, I couldn't get an answer to that"; the reason is in
the job's `error`. The job's `sink` and `announced` record where and when it was said. This needs
`HA_URL`, `HA_TOKEN` and `data/targets.yaml` (see
[config/targets.example.yaml](config/targets.example.yaml)), which lists every sink and area.

A sink is chosen when the answer is ready, not when you ask:

1. **The override**, `input_select.claude_updates_to` (`DISPATCH_OVERRIDE_ENTITY`), if it's set to a
   sink or an area rather than "Follow me". The dispatcher fills its options from `targets.yaml`
   whenever it connects to Home Assistant (so after Home Assistant restarts too) and whenever the
   file changes, so voice targets always match. Create it in Home Assistant as a dropdown with the
   one option "Follow me".
2. **The area of the satellite you last spoke to**, through that area's preferred sink in `areas`,
   or else the satellite itself. Any command counts, not only those for Claude: the dispatcher
   follows Home Assistant over the websocket and notes each satellite that starts processing a
   command. The last one is kept in `jobs.db`, so it survives restarts of either, and it never
   expires. A satellite not listed in `targets.yaml` has no known area, so the default is used.
3. **The default** sink.

During `quiet_hours`, if set, anything that would make a sound goes to the quiet sink instead,
usually a plain phone notification.

If Home Assistant refuses the sink chosen this way, such as a soundbar whose integration can't
play media, the answer is tried once more on the satellite you last spoke to, or else the default,
so it isn't lost. A fallback is never louder than quiet hours allow, and a sink asked for by name
gets no fallback. Both are logged: `announce_failed` for the sink that refused, `announce_fallback`
for where it went instead, then `announced` with `fell_back_from`.

| Kind | How it's said |
| --- | --- |
| `satellite` | `assist_satellite.announce` |
| `media_player` | `tts.speak` through the `tts` entity; with `announce: true`, `media_player.play_media` as an announcement, which ducks and resumes what's playing |
| `phone` | A companion-app notification that the phone reads aloud (Android) |
| `notify` | A plain notification |

Anything else can use the same routing, such as a Home Assistant automation that should speak
"wherever I am":

```sh
curl -X POST localhost:11437/announce -d '{"message": "The washing is done"}'
# On one sink, alias or area; the override and quiet hours don't apply
curl -X POST localhost:11437/announce -d '{"message": "Testing", "sink": "Study"}'
```

It answers `{"sink": ..., "reason": ...}`, where the reason is `override`, `area`, `satellite`,
`default`, `quiet`, `asked` or `fallback`. `title` sets a `notify` sink's notification title (default "Claude").
It answers 404 for an unknown sink, 503 if announcing isn't set up or `targets.yaml` is wrong, and
502 if Home Assistant refused or couldn't be reached. An announcement that fails isn't tried again.

## Asking by voice

[homeassistant/config/](homeassistant/config/) has the Home Assistant side: a package with the override dropdown,
one REST command, scripts and intent scripts, and the sentences. The dispatcher decides what to say;
Home Assistant only passes each command on and speaks the answer.

1. Add the dispatcher's address to Home Assistant's `secrets.yaml`:
   ```yaml
   dispatcher_voice_url: http://<the dispatcher's host>:11437/voice
   ```
2. Copy [homeassistant/config/packages/claude.yaml](homeassistant/config/packages/claude.yaml) to `packages/` in
   Home Assistant's config folder, and load packages from `configuration.yaml` if you don't already:
   ```yaml
   homeassistant:
     packages: !include_dir_named packages
   ```
   The package defines `input_select.claude_updates_to` and `input_select.claude_project`. If you
   made either in the UI, delete it first, or the YAML one gets a `_2` suffix.
3. Copy [homeassistant/config/custom_sentences/en/claude.yaml](homeassistant/config/custom_sentences/en/claude.yaml)
   to `custom_sentences/en/` in the config folder.
4. Restart Home Assistant.
5. In Settings → Voice assistants, turn on **Prefer handling commands locally** for your assistant,
   so these sentences match before the language model sees them. To let the language model hand
   questions to Claude by itself, expose `script.ask_claude` and `script.claude_answer` on the
   Expose tab, and see [Without saying "ask Claude"](#without-saying-ask-claude). Expose
   `script.claude_pick_project` too, so a bare project name answers "which project is that about?", and
   `script.claude_create_project`, so it can make a project when you ask in your own words.

| Say | Does |
| --- | --- |
| "Ask Claude {question}" | Asks the quick model and acknowledges it ("On it", "Will do, sir" and so on), then the answer follows; or says it's held and why |
| "Ask Claude to think about {question}" | Asks the bigger model, and says it's asked; the answer is announced |
| "What did Claude say?" | Repeats the last answer, and says if a newer question is still waiting |
| "Send it anyway" | Sends the newest held question; a quick one's answer follows like any other |
| "Cancel that" | Cancels the newest question that hasn't finished |
| "Send updates to {sink or room}" | Sets the override; "the" in front is fine |
| "Follow me" | Clears the override |
| "Switch Claude to the {project} project" | Puts new questions in a notes project; also "Claude, no project" and "Claude, work out the project yourself" (Automatic) |
| "Create a project called {name}", "make a new {name} project" | Makes the project in the notes repo, with a `state.md` to start it, and puts new questions in it; a name with a real name in it is refused |
| "Let's talk", "keep listening" | Turns conversation mode on: the satellite keeps listening after every reply (see [Conversation mode](#conversation-mode)) |
| "That's all", "stop listening", "we're done" | Turns conversation mode off |
| "The {project} one", "neither of them" | Answers "which project is that about?" |
| "Claude, tell me more", "follow up with Claude, {question}" | Continues the last answer's conversation, in its project |

The acknowledgement plays at once: each is fixed text, so Home Assistant caches its speech after its first use. The answer follows
as soon as Claude has written its spoken line, which comes first, without the announcement chime and
once the satellite has finished the acknowledgement (it waits at most 15 seconds). The full answer
finishes in the background and isn't announced again. If the question fails, that's said instead.

"Claude" is also matched as "Claud" and "Clyde", which speech-to-text tends to hear. If the
dispatcher can't be reached, the assistant says so.

The override is remembered: Home Assistant puts a YAML dropdown back to its first option when it
restarts, so the dispatcher sets it back to the last choice once it has filled the options again.
A choice made in Home Assistant's UI counts too.

### Without saying "ask Claude"

The local language model can pass anything that isn't about the house to Claude by itself, so you
just say what you want. It needs `script.ask_claude` exposed, and lines like these at the start of
the conversation agent's instructions (Settings → Voice assistants → the agent → Instructions):

```text
You work with Claude, a more capable assistant outside the house.
You handle the house yourself: devices, climate, music, volume, timers, lists, the time and date, greetings and thanks.
Everything else goes to Claude: call script__ask_claude with exactly what the user said, then say only what it returns, never an answer of your own as well. That includes every question about the world, the weather and forecasts (the house has none), facts, advice, recommendations, jokes, stories, poems, plans, anything technical, anything about projects or what was decided before, and follow-ups to what Claude answered. Do this even when you think you know the answer. The general knowledge questions mentioned further down go to Claude too.
If your last reply was a short acknowledgement such as "On it" or "Will do, sir", Claude answered that question, so a follow-up to it goes to Claude as well.
For example, all of these go to Claude: "why does my container keep restarting", "should I water the garden today", "what's the network project up to", "remind me what we decided about the shed", "which one would you use", "tell me a joke".
Never say a request is for Claude without calling script__ask_claude. script__claude_answer only repeats Claude's last answer, when the user asks what Claude said. Never call it after script__ask_claude: Claude's new answer is spoken by itself when it's ready.
To create, make or start a project (a folder in Claude's memory for one topic), call script__claude_create_project with the name the user gave, then say only what it returns. Nothing else can create one, so never say a project was created without calling it.
```

Take out any line telling it to answer general questions or tell jokes itself. Each line is
there for a mistake qwen3.5:4b made without it: answering itself, rewording the question, saying
something was "one for Claude" without passing it on, or looking for a forecast among the devices.
"Ask Claude ..." still goes straight to Claude, for when it gets one wrong.

[tools/route_check.py](tools/route_check.py) shows where a list of sentences would go, with the
instructions as they are or with ones you're trying. It replays Home Assistant's exact request
through ollama-primer, and only reads the model's first choice, so nothing in the house changes.
With the lines above, qwen3.5:4b routed 112 of 118 sentences (house and not, each run twice) as
expected; the misses were easy questions it answered itself. At temperature 0.2 it was 116 of 118,
missing only the weather, where it offers to ask Claude instead.

`POST /voice` is what the scripts call. It always answers 200 with `{"speech": ...}`, because
Home Assistant's REST command can't read the body of an error answer. Once a question is queued it
adds a `note`, which `claude_voice` passes to the local model but never speaks: that Claude will
answer aloud by itself, so say only the speech and call no other tools. Without it, qwen3.5-35b-a3b
fetched Claude's answer or asked again in 9 to 12 of 32 replies (`route_check.py --reply`); with it,
in none:

```sh
curl -X POST localhost:11437/voice -d '{"action": "ask", "request": "why is my NAS loud", "think": false}'
curl -X POST localhost:11437/voice -d '{"action": "latest"}'     # also approve, cancel and follow
curl -X POST localhost:11437/voice -d '{"action": "updates", "target": "the lounge"}'
```

`POST /override {"target": ...}` sets the override for anything else, with the same loose
matching, and answers `{"option": ..., "follow": ...}`, or 404 if nothing matches.

## Local only

While `input_boolean.claude_local_only` ("Local only") is on, nothing is sent to Claude. A question
that would have gone to Claude gets "Local only is on, so Claude wasn't asked.", and the local model
gets a note to answer it itself instead. Following up, picking a project for a held question and
sending a held one are refused the same way. Repeating Claude's last answer, cancelling and choosing
where answers go still work. Turn it on from a dashboard, an automation, or by voice if you expose it
to Assist. It's off when first added, and the dispatcher reads it when it connects to Home Assistant
and follows it from then on; `DISPATCH_LOCAL_ENTITY` names another switch, or none.

## Conversation mode

While `input_boolean.claude_conversation` is on, you can keep talking without the wake word: each
time the satellite you last spoke to finishes a reply, its own or Claude's, the dispatcher has it
listen again (`assist_satellite.start_conversation`, opened with a tenth of a second of silence it
serves at `/sounds/listening.wav`). Speaking to another satellite moves the listening there. "Let's
talk" turns it on and "that's all" off, or flip the switch in Home Assistant; after
`DISPATCH_TALK_MINUTES` (3) without anything said, or if a satellite can't be asked to listen, the
dispatcher turns it off.

It needs `DISPATCH_URL`, the address satellites reach the dispatcher at. A listen that hears
nothing ends with the satellite's "pipeline ended" sound, so give the satellite a silent one, or it
chirps every few seconds; for linux-voice-assistant, put a short silent file in its custom sounds
and set `PIPELINE_ENDED_SOUND=/app/sounds/custom/<file>` in its `.env`.

Between one listen and the next the microphone is closed for about a second (measured at 0.8 s from
the call to the satellite streaming again, plus the moment it takes to notice the satellite has gone
quiet), so the first word or two said in that time can be lost. The wake word still works then.

## Follow-ups

"Claude, tell me more" or "follow up with Claude, what about Cat5e" continues the conversation of the
last answered question: the same thread, project and kind (`quick` or `think`). Claude gets the last
two exchanges in full, exactly as they were sent and answered (redacted), and the questions and
spoken lines of up to ten before them, as a short summary. A cache breakpoint goes after the latest
reply, so a run of follow-ups reuses it. Claude's name is needed: a bare "tell me more" would also
catch follow-ups meant for the local language model. `POST /jobs` with `"thread"` does the same for
anything else.

A question asked within five minutes of Claude's last answer carries on its conversation too, since
the language model passes on a follow-up such as "and the other one?" as it was said. It starts a
new conversation instead if it's clearly about another project, or the project dropdown says
otherwise.

## Notes

A separate git repo, `memory/` beside this project by default, holds what Claude should know about each project:

    <project>/state.md                       where the project stands now
    <project>/decisions/NNNN-slug.md         one decision each, with YAML frontmatter
    <project>/conversations/YYYY-MM-DD.md    what was asked and answered in the project each day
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
.venv/bin/python src/dispatcher.py notes init              # --notes DIR for somewhere else
.venv/bin/python src/dispatcher.py notes check FILE...     # what the hook does, for any files
.venv/bin/python src/dispatcher.py notes redact FILE...    # put the placeholders in, in place
.venv/bin/python src/dispatcher.py restore homelab/state.md   # read it with the real names
.venv/bin/python src/dispatcher.py notes search homelab "when do backups run"
.venv/bin/python src/dispatcher.py notes proposed           # decisions from answers, waiting for review
```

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

The Markdown files are the truth. Search uses a full-text index in `data/notes.db`, rebuilt from them
whenever a decision is added, removed or edited, so it can be deleted at any time. A malformed
decision stops the index being rebuilt, and the error names the file.

The repo can be opened as an Obsidian vault for reading and review; Obsidian's window layout is
gitignored. To read it on the phone, sync it with git or Syncthing rather than Obsidian Sync.

### Conversation logs

Every question Claude answers is added to the day's log: in the project's own `conversations/`
folder, or the top-level `conversations/` for a question in no project (or whose project has since
been renamed). The exchanges of one conversation (a thread, so including follow-ups) go under one
heading with its time and number; a later question in an earlier conversation gets a new heading. Each exchange is the question and Claude's spoken line, with the full answer folded
away in an Obsidian callout. Like the rest of the notes it's redacted, so it shows placeholders;
`restore` puts the names back for reading. The commit hook still refuses a real name in a log, but
doesn't warn about architecture terms there, since each was approved when it was sent. Only
questions that reach Claude are logged: the local language model's own replies never pass through
the dispatcher. `DISPATCH_CONVERSATIONS=0` turns the logs off.

## Redaction

Nothing that identifies the home leaves this machine. Before anything is sent, the gateway:

- **replaces identifiers** with stable typed placeholders such as `<HOST-1>` or `<PERSON-2>`, and puts
  the real names back into answers. Identifiers are the names in `data/private/terms.yaml`, plus
  anything that looks like a private or IPv6 address, a MAC or Zigbee address, an email, an
  Australian phone number, coordinates, a token or password, a long random-looking key or id, or a
  host on a local name (`.lan`, `.local`, `.home.arpa`, `.ts.net`...), including its port.
- **reports architecture terms** (products, models, how things connect) still in the text. These
  aren't replaced; from step 4 they hold the job until you approve it.

The term list is read again whenever it changes. Matching ignores case, and `-`, `_` and spaces in a
name match each other, so "render box" is the same as "render-box". Names match whole words only, and
the longest match wins. Words in `ignore` are never replaced. The placeholder map is kept in
`data/private/placeholders.json`, so the same name gets the same placeholder in every job.

It fails closed: if the term list is missing or malformed, or the map can't be saved, nothing is
sent. To see exactly what would go out, without sending or saving anything:

```sh
.venv/bin/python src/dispatcher.py redact "Ask Robin why render box can't reach fileserver.lan"
docker compose exec dispatcher python src/dispatcher.py redact "..."  # in the container
```

### Names from Home Assistant

With `HA_URL` and `HA_TOKEN` set, the dispatcher reads the home's names from Home Assistant on start
and every `DISPATCH_LEARN_HOURS`, and keeps them in `data/private/learned.json`. `terms.yaml` is
never changed; the gateway uses both, and `ignore` applies to learned names too.

| Type | From |
| --- | --- |
| `room`, `floor` | Area and floor names and aliases |
| `device` | Device names, yours first |
| `entity` | Entity friendly names, names you set, aliases and entity ids (`light.robin_lamp`) |
| `person` | People |
| `place` | Zones and the home's name |

Names shorter than 3 characters, or only digits, are skipped. Learned names are never dropped, even
if Home Assistant stops reporting them: it can report less than it has while it starts up, and a
dropped name would leak. If reading fails, the names already learned are kept, and it tries again
in 5 minutes.

```sh
.venv/bin/python src/dispatcher.py learn --dry-run  # show what would be learned
.venv/bin/python src/dispatcher.py learn            # learn now
.venv/bin/python src/dispatcher.py learn --forget   # start afresh, dropping names that are gone
```

`learn` lists one-word names, since some ("Kitchen", "Lamp") may be too generic to replace; add
those to `ignore`.

It errs towards replacing too much: version numbers that look like private addresses, or code like
`a::b` that looks like an IPv6 address, are replaced too. It can't catch a name that isn't in the
term list and doesn't match a pattern, such as a public address, a street name or a nickname. Add
those to `terms.yaml`.

## Logs and metrics

What happens is logged, and what's true right now is a metric:

- **Loki** gets the logs, as JSON lines on stdout that Alloy picks up as `{container="dispatcher"}`.
  Jobs finishing, failing and being rejected, and how long they took, are counted from these.
- **Prometheus** gets the queue's current state from `GET /metrics`, which Alloy scrapes.

[grafana/dashboard.json](grafana/dashboard.json) is a dashboard that uses both (Dashboards → New →
Import). Its `job` box must match the scrape's `job_name`.

Alloy scrapes `/metrics` from any container labelled `metrics.scrape=true`, on `metrics.port`, and
names the job after the container. compose.yaml sets both labels, so the job is `dispatcher`.

| Metric | Meaning |
| --- | --- |
| `dispatcher_jobs{status}` | Jobs in the database with each status |
| `dispatcher_oldest_job_seconds{status}` | How long the oldest `queued` job has waited, the oldest `held` job has waited for approval, and the oldest `running` job has run. A value that keeps climbing means a stuck queue, a forgotten held job or a hung job |
| `dispatcher_workers` | Jobs that can run at once |
| `dispatcher_info{version}` | Always 1; shows the running version |
| `dispatcher_gateway_ready` | 1 if the redaction gateway can run. At 0 nothing can be sent to Claude; worth an alert |
| `dispatcher_terms{section}` | Entries in the term list: `identifiers`, `architecture` and `ignore`, plus `learned`, the identifiers from Home Assistant not already in `terms.yaml`. Missing while the gateway is broken |
| `dispatcher_claude_ready` | 1 if `quick` and `think` can reach Claude: forward mode with an API key. 0 in capture mode or without a key |
| `dispatcher_ha_connected` | 1 while following Home Assistant over the websocket, which is how the satellite you last spoke to is known. 0 while disconnected, or if `HA_URL` and `HA_TOKEN` aren't set; worth an alert if it stays 0 |
| `dispatcher_targets_ready` | 1 if `data/targets.yaml` can be read. At 0 nothing is announced |
| `dispatcher_learned_timestamp_seconds` | When names were last learned from Home Assistant. Missing until the first success. If `time() - this` passes `DISPATCH_LEARN_HOURS`, learning keeps failing; worth an alert |

| `event` | Level | Fields |
| --- | --- | --- |
| `queued` | info | `job`, `kind`, `project` if it has one |
| `running` | info | `job`, `kind`, `waited` (seconds in the queue) |
| `done` | info | `job`, `kind`, `seconds` |
| `failed` | error | `job`, `kind`, `seconds`; the traceback |
| `rejected` | info | `reason` |
| `request` | info | `kind`, `model`; the whole redacted request in `msg`, as the audit of what was sent |
| `reply` | info | `kind`, `model`, `seconds`, `input_tokens`, `cache_read_tokens`, `cache_write_tokens`, `output_tokens`, `searches`, `stop_reason`; never the answer |
| `refused` | warning | Claude declined: `category`, and the `reply` fields |
| `cut_short` | warning | The answer reached its token limit; the `reply` fields |
| `captured` | info | `kind`; capture mode saved a request instead of sending it |
| `held` | info | `job`, `kind`, `terms` (how many); the terms are in `msg` |
| `approved` | warning | `job`, `kind`; the terms are in `msg` |
| `cancelled` | info | `job`, `kind`, `was` (queued, held or running), `seconds` if it was running |
| `redacted` | info | `replaced`, `new`, `types` (counts by type), `architecture` (count); never the names |
| `terms` | info | `identifiers` (with `learned`, those from Home Assistant), `architecture`, `ignore`: counts loaded |
| `learned` | info | `names`, `new`, `missing` (no longer in Home Assistant, kept), `types` (counts by type); never the names |
| `learn_failed` | warning, error | `reason`; tried again in 5 minutes |
| `learn_reset` | warning | `learned.json` couldn't be read, so it was started afresh |
| `gateway_error` | error | `reason`; nothing can be sent until it's fixed. Logged once per new problem |
| `gateway_ok` | info | The gateway works again after an error |
| `announced` | info | `sink`, `sink_kind`, `reason` (override, area, satellite, default, quiet, asked or fallback), `fell_back_from` (the sink that refused, for a fallback), `seconds` (for a satellite, until it finished speaking), `chars`; never the message |
| `announce_failed` | error | `reason`, `sink` if one was chosen |
| `announce_fallback` | warning | `sink` (tried instead), `failed` (the sink that refused) |
| `followed_up` | info | `job`, `seconds` (from the acknowledgement until the answer was asked for), `waited` (for the satellite to finish), `sink`: a quick voice question's answer followed the acknowledgement |
| `satellite_busy` | warning | `satellite`: a follow-up went ahead after 15 s because the satellite still looked busy |
| `heard` | info | `satellite`: a different satellite than last time started processing a command |
| `unknown_override` | warning | The override is set to something not in `targets.yaml`, so it's ignored |
| `targets` | info | `sinks`, `areas`, `quiet`: `targets.yaml` was read |
| `targets_error` | error | `reason`; nothing can be announced until it's fixed. Logged once per new problem |
| `options_set` | info | `entity`, `options`: a dropdown's options were filled, from `targets.yaml` or the notes projects |
| `options_failed` | warning | `entity`, `reason`; usually the input_select doesn't exist yet |
| `override` | info | `option`: where updates go now, whether set by voice or in Home Assistant |
| `override_restored` | info | `option`: put back after Home Assistant reset the dropdown |
| `project` | info | `option`: the project new questions go in, whether set in Home Assistant or put back |
| `project_restored` | info | `option`: put back after Home Assistant reset the dropdown |
| `notes_indexed` | info | `decisions`, `accepted`, `projects`, `seconds`: the notes index was rebuilt; never the notes |
| `notes_searched` | info | `project`, `hits`; never what was searched for |
| `project_inferred` | info | `project` (or none), `why` (named, notes, continued or ambiguous), `candidates`: Automatic chose a project, or found it ambiguous; never the question |
| `unknown_project` | info | A project was asked for by voice that isn't in the notes |
| `conversation` | info | `satellite`: it asked which project and listened for the answer |
| `conversation_failed` | error | `satellite`, `reason`: it couldn't ask on the satellite |
| `notes_error` | warning | `reason`, `job` if a question went without its notes: the notes couldn't be read |
| `memory_proposed` | info | `project`, `decision` (the file name), `supersedes`: a decision from an answer, written for review |
| `memory_dropped` | info | `job`: Claude proposed a decision for a question with no project, so it wasn't kept |
| `memory_failed` | warning | `job`, `reason`: a proposed decision couldn't be written; the answer still stands |
| `threaded` | info | `job`, `turns` (sent in full), `summed`: a follow-up went with its conversation so far |
| `briefed` | info | `job`, `project`, `state_chars`, `decisions`: what went with a question; never the notes |
| `state_over_budget` | warning | `project`, `chars`, `budget`: a `state.md` to trim |
| `notes_unredacted` | warning | `project`, `count`: real names in the notes, replaced before sending; run `notes check` |
| `override_failed` | warning | `reason`: the dropdown couldn't be set |
| `unknown_target` | info | No sink or area matched a spoken target; what was heard isn't logged |
| `ha_connected` | info | Following Home Assistant over the websocket |
| `ha_starting` | info | Connected while Home Assistant is still starting; the options are set once it has |
| `ha_lost` | warning | `reason`; reconnecting, backing off from 5 s to a minute. Logged when the problem changes |
| `started` | info | `workers`, `waiting` |
| `requeued` | warning | `count`, jobs that were running when the service stopped |
| `interrupted` | warning | `count`, jobs still running at shutdown |

For example: `{container="dispatcher"} | json | event="done"`. Request and result text is never
logged.

Left out on purpose:
- **Prometheus counters and histograms for finished jobs and run times.** Loki already counts these
  from `done`, `failed` and `rejected`, and the dashboard charts them. A second copy would add a
  dependency and could disagree with the logs.
- **Process and Python runtime metrics** (CPU, memory, garbage collection). Container resources
  come from Docker's own metrics (cAdvisor), and the garbage collector numbers are noise for a
  service this small.
- **Per-endpoint HTTP metrics.** Traffic is a few requests a day, and the access log already has them.
- **Replacements by placeholder type in Prometheus.** Each `redacted` event has them in `types`, for
  Loki queries such as `| json | types_host > 0`; the dashboard shows totals only.
- **How many times each term matched.** Counting by term would put the real names in the logs or
  metrics, which is the leak the gateway exists to stop.
- **The size of the placeholder map.** It only ever grows, and nothing is done differently because
  of its size.
- **How long held jobs wait before they're approved, and how many terms hold each job.** These
  describe your habits rather than the service's health. The `held` and `approved` events have the
  times if you ever want them.
- **Learned names by type in Prometheus.** Each `learned` event has them in `types`; the total is
  enough to notice a sudden change.
- **How long reading from Home Assistant takes.** It runs every few hours in the background, so its
  speed doesn't matter.
- **Claude's tokens and answer times in Prometheus.** Each `reply` event has them, and the dashboard
  charts them from Loki.
- **Announcements by sink and reason in Prometheus.** Each `announced` event has `sink` and
  `reason`, for Loki queries; the dashboard shows how many fell back to the default, which is the
  one that signals a problem.
- **The satellite last spoken to, and when.** That records where you are in the house, not how the
  service is doing; `heard` events have it if you ever need to debug tracking.
- **The override's current setting.** Home Assistant already shows it.
- **Voice commands by action.** Each command logs what it did (`queued`, `held`, `approved`,
  `cancelled`, `override`), and the dashboard already counts those.
- **An estimated cost.** Prices change, so a price table here would go stale; the Anthropic Console
  shows what was actually billed. Tokens in and out are on the dashboard.

## Developing

| Folder | What's in it |
| --- | --- |
| `src/` | The service: `dispatcher.py` (the HTTP API, job kinds and the command line), `announcer.py` (says answers and follows Home Assistant), `voice.py` (the voice commands), `notes.py` (the notes repo and its index), `jobs.py`, `gateway.py`, `homeassistant.py` (talks to Home Assistant), `claude.py`, `announce.py` (where answers go), `logsetup.py` |
| `tests/` | pytest tests, with made-up data only |
| `tools/` | `route_check.py`, where the local language model would send a list of sentences |
| `config/` | Log configs, and the example term list and targets |
| `grafana/` | The dashboard |
| `homeassistant/` | The Home Assistant package and sentences for asking by voice |
| `data/` | Jobs, private files and logs; never committed |

```sh
conda env create -p .venv -f environment.yml
.venv/bin/python src/dispatcher.py --data ./data
.venv/bin/python -m pytest
.venv/bin/pyright  # type checks: strict for gateway, ha, claude and announce; logsetup.py is skipped
```

`logsetup.py` is shared, unchanged, with claude-proxy, ollama-primer and chatterbox-stream-shim.
Keep the copies in sync.