# Asking by voice

[homeassistant/config/](../homeassistant/config/) has the Home Assistant side: a package with the override dropdown,
one REST command, scripts and intent scripts, and the sentences. The dispatcher decides what to say;
Home Assistant only passes each command on and speaks the answer.

1. Add the dispatcher's address to Home Assistant's `secrets.yaml`:
   ```yaml
   dispatcher_voice_url: http://<the dispatcher's host>:11437/voice
   ```
2. Copy [homeassistant/config/packages/claude.yaml](../homeassistant/config/packages/claude.yaml) to `packages/` in
   Home Assistant's config folder, and load packages from `configuration.yaml` if you don't already:
   ```yaml
   homeassistant:
     packages: !include_dir_named packages
   ```
   The package defines `input_select.claude_updates_to` and `input_select.claude_project`. If you
   made either in the UI, delete it first, or the YAML one gets a `_2` suffix.
3. Copy [homeassistant/config/custom_sentences/en/claude.yaml](../homeassistant/config/custom_sentences/en/claude.yaml)
   to `custom_sentences/en/` in the config folder.
4. Restart Home Assistant.
5. In Settings → Voice assistants, turn on **Prefer handling commands locally** for your assistant,
   so these sentences match before the language model sees them. To let the language model hand
   questions to Claude by itself, expose `script.ask_claude` and `script.claude_answer` on the
   Expose tab, and see [Without saying "ask Claude"](#without-saying-ask-claude). Expose
   `script.claude_pick_project` too, so a bare project name answers "which project is that about?",
   `script.claude_create_project`, so it can make a project when you ask in your own words, and the
   scripts in [The local model's tools](#the-local-models-tools). A script that isn't exposed isn't
   offered to the model at all, so its questions go to Claude instead.
6. Optionally, group the scripts: `.venv/bin/python tools/script_groups.py --apply` puts them in the
   categories (Scripts page) and labels (Entities page) Assistant, Notes and jobs, and Monitoring,
   which YAML can't set. It reads `HA_URL` and `HA_TOKEN` from `.env`; without `--apply` it only
   reports.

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
| "Let's talk", "start a conversation", "keep listening" | Turns conversation mode on: the satellite keeps listening after every reply (see [Conversation mode](#conversation-mode)) |
| "That's all", "stop listening", "we're done" | Turns conversation mode off |
| "The {project} one", "neither of them" | Answers "which project is that about?" |
| "Is the LLM reachable?", "is it thinking?", "is Claude busy?" | Says how the services are, without the language model (see [How things are](#how-things-are)) |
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

## Without saying "ask Claude"

The local language model can pass anything that isn't about the house to Claude by itself, so you
just say what you want. It needs `script.ask_claude` exposed, and lines like these at the start of
the conversation agent's instructions (Settings → Voice assistants → the agent → Instructions):

```text
You work with Claude, a more capable assistant outside the house.
Handle the house yourself: devices, climate, music, volume, timers, lists, the time and date, greetings and thanks.
Read the shared memory yourself with its scripts: projects and how they stand, decisions, earlier conversations, jobs (and cancelling one), and where answers go. Whenever the user refers to something from before, or asks where something is kept, call script__search_memory, then script__read_memory for more. When the user asks you to remember something, call script__remember; to forget it, script__forget.
Check the house's computers and network yourself with script__whats_down, script__recent_restarts, script__host_status, script__network_status, script__log_errors and script__search_logs. For why something restarted, call script__recent_restarts, then script__search_logs up to that time.
Answer from what a script returns, briefly.
Everything else goes to Claude, even when you know the answer: call script__ask_claude with exactly what the user said, then say only what it returns. That includes facts, the weather, advice, jokes, stories, plans, anything technical, work on a project, and follow-ups to Claude's answers, including after a short acknowledgement such as "On it". The general knowledge questions mentioned further down go to Claude too.
For example, "tell me a joke" and "help me plan the network project" go to Claude. "What's the network project up to" is script__read_project, "what did we decide about the shed" and "what did I ask about the backups yesterday" are script__search_memory, and "cancel the Opus one" is script__list_jobs, then script__cancel_job.
Never say something went to Claude without calling script__ask_claude. Call script__claude_answer only when asked what Claude said, never after script__ask_claude.
When the user asks to start or stay in a conversation, or says you stopped listening, call script__start_conversation; to end it, script__end_conversation.
To create a project, call script__claude_create_project with the name given, and say only what it returns.
Replies are spoken: plain sentences only, with no markdown, lists, emoji, links or code. Say symbols and units as words.
```

Take out any line telling it to answer general questions or tell jokes itself. Most lines are
there for a mistake qwen3.5:4b made without them: answering itself, rewording the question, saying
something was "one for Claude" without passing it on, or looking for a forecast among the devices.
The last is for what it says itself: qwen3.5-35b-a3b, answering with local only on, wrote 150 to 200
words with bold and lists, which text-to-speech reads badly. It doesn't limit how long an answer is.
"Ask Claude ..." still goes straight to Claude, for when it gets one wrong.

[tools/route_check.py](../tools/route_check.py) shows where a list of sentences would go, with the
instructions as they are or with ones you're trying. It replays Home Assistant's exact request
through ollama-primer, and only reads the model's first choice, so nothing in the house changes.
With the lines above, qwen3.5:4b routed 112 of 118 sentences (house and not, each run twice) as
expected; the misses were easy questions it answered itself. At temperature 0.2 it was 116 of 118,
missing only the weather, where it offers to ask Claude instead. qwen3.5-35b-a3b, which the house
uses now, routed 70 of 70 (35 sentences, each run twice).

Handing a question over costs time before the acknowledgement is heard. Measured with
qwen3.5-35b-a3b on llama.cpp (December 2026), from when you stop speaking: about a second for
speech to text, 2 to 4 s for the model to call `ask_claude`, about 1.5 s for it to say the reply,
and about a second for the first audio, so 5.5 to 7.5 s in all, against about 2 s for "Ask Claude
...", which skips the model. A quick answer follows about 10 s after you stop; a `think` one takes
30 s or more.

Where a quick answer's time goes, measured on 3 December 2026. Claude, on the quick settings (Haiku
at low effort, web search allowed), over 6 everyday questions asked twice each:

| | Range | Typical |
| --- | --- | --- |
| First text | 1.1–3.7 s | 2.1 s |
| Spoken line complete | 1.5–3.9 s | 2.4 s |
| Full answer | 3.0–6.1 s | 4.2 s |

The slowest were the two that searched the web. Home Assistant takes about 0.5 s from the end of
speech to text to calling `/voice`. Chatterbox, through chatterbox-stream-shim, doesn't stream within
a sentence: its first audio comes when the whole sentence is made, so it depends on how long the
sentence is (3 runs each, nothing played):

| Text | First audio |
| --- | --- |
| "Okay, I've asked Claude." | 1.4–1.8 s |
| "On it. I'll let you know what turns up." | 1.7–1.8 s |
| One 64-character sentence | 2.3–2.6 s |
| One 90-character sentence | 2.9–3.8 s |
| Two sentences sent as one (160 characters) | 5.1–5.5 s |

wyoming-chatterbox splits a reply into sentences, so the first plays while the next is made. That's
why the spoken line's first sentence is kept short. Chatterbox runs one model on one GPU, and two
requests at once crashed it (nothing was heard), so the shim sends them one at a time.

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
curl -X POST localhost:11437/voice -d '{"action": "tool", "tool": "read_project", "input": {"project": "homelab"}}'
```

`POST /override {"target": ...}` sets the override for anything else, with the same loose
matching, and answers `{"option": ..., "follow": ...}`, or 404 if nothing matches.

## The local model's tools

The notes and jobs are one memory, shared by the local model, Claude and anything a plugin adds,
such as an agent working on a project. The local model reads them itself rather than asking Claude,
so these answers are quicker and cost nothing. The tools don't name a model: a job's line says which
did it. Each is a script in the package, named as its tool is, which
sends the `tool` action to `/voice` with the tool's name and input; expose the scripts to Assist to
use them.

| Script and tool | Does |
| --- | --- |
| `list_projects` | The notes projects, and which one new questions go in |
| `read_project` | A project's `state.md` and its decisions |
| `search_memory` | Searches every note (states, decisions, work sessions, and what was asked and answered by either model) by words, project, kind (`decision`, `conversation`, `session`, `state`) and dates (`since`, `until`). With words, the 6 best matches; without, the newest. Each comes with its id |
| `remember` | Keeps a fact in the memory, redacted, in the named project's `facts.md` or the top one (see [Facts](notes.md#facts)) |
| `forget` | Forgets the newest fact, or one by its id, after a spoken yes, so "forget that" works after `remember` |
| `read_memory` | One note in full by its id, with the ids of the notes it links to, that link to it and that are like it in meaning; or every exchange on a day given as `2026-12-15` |
| `list_jobs` | The jobs that are queued, held or running, and the latest 8 finished: each one's number, model ("think, on Opus 5.5 at high effort"), age, project, request and answer |
| `cancel_job` | Cancels a job by its number, after a spoken yes, so "cancel the Opus one" works after `list_jobs` |
| `where_answers_go` | Where answers go now, and every place they can go |
| `send_answers_to` | Sends them to one place, or "Follow me" |
| `start_conversation`, `end_conversation` | Turn [conversation mode](#conversation-mode) on and off, when it's asked for in words its sentences don't match |

Plugins add tools with `ctx.add_tool` (see [Plugins](plugins.md)); each needs its own script.

### The local model's own answers

What the local model answers itself goes in the day's conversation log beside Claude's (see
[Notes](notes.md#conversation-logs)), so `search_memory` can find it later, whichever model
answered. Home Assistant doesn't pass turns on, so ollama-primer does: with `PRIMER_DISPATCHER` set
in its `.env`, it posts each finished turn (the model's last reply, without a tool call) to
`POST /conversations/local` as `{"question", "reply", "tools", "turn"}`: the tools it called on the
way, by Home Assistant's names (`script__list_jobs`, `HassTurnOff`), and which turn of Home
Assistant's conversation it is, from 1. The dispatcher keeps only answers:

- A turn that called only the dispatcher's own tools, or none, is logged.
- One that used any of Home Assistant's own tools (`HassTurnOff`, `GetLiveContext`, a timer) is a
  house command, and isn't.
- One that called anything with Claude in its name isn't either, since Claude's answer is logged when
  it comes. While local only is on, `ask_claude` and the "ask Claude" intents only tell the model to
  answer itself, so that answer is logged.

Each new question also gets the notes it clearly refers to, added by ollama-primer from
`POST /recall` before the model reads it (see [Recall](notes.md#recall)).

The project is worked out from the conversation's first logged turn, as a question for Claude's is but
without asking when it's ambiguous, and the later turns go in the same project. Changing the project
dropdown, by voice or by hand, moves the rest of the conversation: turns already logged stay where they
are. A turn more than seven minutes after the last starts a new conversation, whatever its number, since
Home Assistant counts the turns it answers itself, which don't come here. The answer is
`{"outcome": ...}`: `logged`, `house`, `claude`, `off` (`DISPATCH_CONVERSATIONS=0`) or `failed`.

What a tool returns is text for the model to answer from, not to read out, so it comes as the
`speech` with a `note` saying so. A failed call's speech starts "That didn't work:", with why ("there's
no project called attic; there's garden, homelab"). Nothing leaves the house, so nothing is redacted:
the notes' placeholders, such as `<HOST-1>`, are turned back into the real names, and a job held for
mentioning architecture shows its request. Calls work while local only is on. A call has 9 seconds,
under the REST command's 10, and what it returns is cut at 8,000 characters (a project's `state.md`
at 6,000). Each call is logged as `tool_called`, without what it was given or returned.

### Monitoring

Six more tools read the house's Prometheus and Loki, so "is anything down?" and "why did joyboy
restart?" are answered locally from real metrics and logs. They're there when
`DISPATCH_PROMETHEUS_URL` and `DISPATCH_LOKI_URL` are set (either alone gives its own), and they
only read, so none asks for a yes. The model never writes PromQL or LogQL: each tool asks fixed
questions and the model only fills in a machine, a service, some words or a number of hours.

| Script and tool | Does |
| --- | --- |
| `whats_down` | Services not answering, machines (as Alloy reports them) and containers that stopped in the last day, filesystems over 90% full, and the NAS's disk health, disk state and storage pools |
| `recent_restarts` | Machines that booted and containers that started in the last 24 hours, or `hours` |
| `host_status` | One machine: services answering, uptime, load, memory, disks, the hottest sensor and its containers; `nas` gives the NAS's CPU, pools and disks |
| `network_status` | The router (the `router` job's host): uptime, internet traffic now and in the last day, Wi-Fi devices, DHCP leases, DNS lookups in the last hour |
| `log_errors` | Error lines by machine and service in the last hour, or `hours`, with the latest five |
| `search_logs` | Up to 25 lines, newest first, by `host`, `service` (the exact name, else names that start with it, else ones that have it: "llama" is llama-server), `contains`, `errors_only`, and `hours` back from now or from `until` ("14:05") |

Machines are the `host` label Alloy sets; the NAS reports over SNMP as the `nas` job, with disk ids
decoded to "Disk 1" and so on. Lines are cut at 200 characters, with their own timestamp taken off
and JSON lines cut down to level and message. Each query has 4 seconds, and `whats_down`'s run
together. `<LLM-HOST>`'s cAdvisor doesn't label its containers, so `host_status` can't list them there.

### A spoken yes for anything destructive

A destructive tool, `cancel_job` among the core's, doesn't run when the model calls it. The model is
told to say "Hold on." and stop; once the satellite has said it, the satellite asks the call back as a
question ("Cancel job 4, the think question "plan the disks"?") with Home Assistant's
`assist_satellite.ask_question`, and listens. Home Assistant matches what you say against yes and no
sentences ("yes", "do it", "go ahead", "no", "leave it" and so on), and the answer comes back to the
dispatcher, never to the model, so the model can't confirm anything itself. On yes the call runs and
the satellite says the outcome; on no, anything else or silence, it says it's left it. Without a
satellite to ask on, as from the phone, a destructive call is refused. It needs a satellite that can
start a conversation (as conversation mode does) and Home Assistant 2025.7 or later.

Approving a held job isn't a tool. "Send it anyway" stays the way to send one.

The routing check takes the tool scripts from the package even before Home Assistant has them, and
reports a call to one by its tool's name, so a case such as `{say: "cancel the Opus one", route:
list_jobs}` checks it. The model's choice among these scripts hasn't been measured yet.

## How things are

Questions about the services themselves are answered by the dispatcher, not the language model, so they work
while it's busy or down. They match Home Assistant's `ServiceStatus` sentences, which send the `status` action
with what it's `about`:

| Say | `about` | Answer |
| --- | --- | --- |
| "Is the LLM reachable?", "is the LLM down?" | `llm` | Whether it's up, loading or not answering, and whether it's busy |
| "Is it thinking?" | `thinking` | The same as the next, and whether Claude is working too |
| "What's the LLM doing?", "is the LLM busy?" | `llm_doing` | Reading the question, thinking, answering or waiting on a tool, and for how long |
| "When did it start its last job?" | `llm_last` | When, and how long it took |
| "How long has the LLM been running?", "how long did its last job take?" | `llm_running` | How long so far, or how long the last one took |
| "How fast is the LLM?" | `llm_speed` | Tokens a second in its last answer |
| "What model is the LLM running?" | `llm_model` | The name llama-server gives it |
| "When did the LLM last fail?" | `llm_failure` | When, and why |
| "Is Claude thinking?", "what's Claude working on?" | `claude` | What kind of job and for how long, and what's waiting. Claude Code's jobs count |
| "When did Claude start its last job?" | `claude_last` | What kind, when, and how long it took |
| "How long has Claude been working?", "how long did Claude take?" | `claude_running` | How long so far, or how long the last one took |
| "Is everything up?", "is anything down?" | `services` | What `whats_down` finds, at most three read out |
| "Is the attic server up?" | `machine` | Whether it's reporting, and how long it's been up. "Server", "box" or "node" has to be said, so "is the garage door up?" and "is the washing machine running?" aren't caught |
| "When did the attic server last restart?" | `machine_restart` | When it last booted |
| "Status report" | `report` | The language model, Claude and the services, whatever's wrong first |
| "Is anything waiting for me?" | `waiting` | How many questions are held for "send it anyway" |

The answers about the language model come from ollama-primer, which every one of its requests from Home Assistant
goes through: set `DISPATCH_PRIMER_URL` to its address. Put another way than these sentences, a question still
reaches the primer, which answers the ones it knows itself. Those about the house's services and machines need
`DISPATCH_PROMETHEUS_URL`, and a machine that stopped reporting is still known for a week. All of them work while local only is on.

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

The sentences match only a whole command, so "that's not what I asked, start a conversation" goes to the
local model, which turns it on with `start_conversation` (expose the script to Assist). The tool says it's on
only once the switch has changed. While it's off, Home Assistant still listens once more by itself after a
reply that ends in a question, which can look like conversation mode stopping after one reply.

It needs `DISPATCH_URL`, the address satellites reach the dispatcher at. A listen that hears
nothing ends with the satellite's "pipeline ended" sound, so give the satellite a silent one, or it
chirps every few seconds; for linux-voice-assistant, put a short silent file in its custom sounds
and set `PIPELINE_ENDED_SOUND=/app/sounds/custom/<file>` in its `.env`.

Between one listen and the next the microphone is closed for about a second (measured at 0.8 s from
the call to the satellite streaming again, plus the moment it takes to notice the satellite has gone
quiet), so the first word or two said in that time can be lost. The wake word still works then.

### Interrupting a reply

Say "stop" while linux-voice-assistant is speaking and it goes quiet; in conversation mode it then listens
again. To interrupt by just talking over it, without losing a word, install the
[interrupter](../../interrupter/README.md), a repo beside this one, on the satellite's machine. It calls `GET /talk`, which says whether conversation mode is on and on which satellite,
and `POST /talk/interrupted` once it has stopped the reply, for the satellite to listen at once. Outside
conversation mode it leaves replies alone.

### Listening past 15 seconds

Home Assistant stops listening 15 seconds after the microphone opens, even mid-sentence, and has no setting
for it. [listen_longer](../homeassistant/config/custom_components/listen_longer/__init__.py) is a small custom
integration that makes it 60:

1. Copy `custom_components/listen_longer/` to `custom_components/` in Home Assistant's config folder, then
   `packages/listen_longer.yaml` to `packages/`, and restart Home Assistant.
2. Set `DISPATCH_LISTEN_SECONDS=60` in the dispatcher's `.env` and recreate its container, so conversation
   mode doesn't cut in on a long listen.

It changes a default inside Home Assistant, so an update can undo it: it then logs an error and the limit is
15 seconds again. A command still ends at the usual silence, but in a noisy room, where silence isn't heard,
the satellite listens for the whole 60. An answer from Claude still waits at most 15 seconds for you to finish.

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