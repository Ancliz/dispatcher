# Logs and metrics

What happens is logged, and what's true right now is a metric:

- **Loki** gets the logs, as JSON lines on stdout that Alloy picks up as `{container="dispatcher"}`.
  Jobs finishing, failing and being rejected, and how long they took, are counted from these.
- **Prometheus** gets the queue's current state from `GET /metrics`, which Alloy scrapes.

[grafana/dashboard.json](../grafana/dashboard.json) is a dashboard that uses both (Dashboards → New →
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
| `request` | info | `kind`, `model`, `messages` (turns sent), `chars` (of the request) |
| `request_body` | debug | `kind`, `model`; the whole redacted request in `msg`, as the audit of what was sent. Set `LOG_LEVEL=debug` to log it |
| `reply` | info | `kind`, `model`, `seconds`, `input_tokens`, `cache_read_tokens`, `cache_write_tokens`, `output_tokens`, `searches`, `stop_reason`; never the answer |
| `refused` | warning | Claude declined: `category`, and the `reply` fields |
| `error` | error | `kind`, `model`, `reason`, `seconds` (none if nothing was sent): Claude gave no answer, such as a refused key, a rate limit or no connection. The job then fails |
| `cut_short` | warning | The answer reached its token limit; the `reply` fields |
| `captured` | info | `kind`; capture mode saved a request instead of sending it |
| `tool_called` | info | The local model called a tool: `tool`, `ok`, `seconds`, `chars` (of the result), `asking` (only its question was made, for a spoken yes); never what it was given or returned |
| `confirm_asked` | info | `tool`; a destructive call is waiting for a spoken yes |
| `confirm_answered` | info | `tool`, `answer` (`yes`, `no`, or null for anything else, nothing, or a question that couldn't be asked); it ran only on `yes` |
| `switch_unknown` | warning | `entity`, `reason`: a switch that asks for more care couldn't be read, so it counts as on |
| `confirm_failed` | error | `satellite`, `reason`: the question couldn't be asked, so nothing was done |
| `status_asked` | info | `about` (`llm`, `thinking`, `claude` and so on), `seconds`: how the services are was asked by voice |
| `primer_outdated` | warning | `version` (null before it said), `about`: ollama-primer is too old to answer that |
| `primer_unreachable` | warning | `reason`: ollama-primer couldn't be asked how the language model is |
| `tool_error` | error | `tool`; the traceback: a tool raised something other than a `ToolError` |
| `held` | info | `job`, `kind`, `terms` (how many); the terms are in `msg` |
| `approved` | warning | `job`, `kind`; the terms are in `msg` |
| `cancelled` | info | `job`, `kind`, `was` (queued, held or running), `seconds` if it was running |
| `redacted` | info | `mode` (`full`, or `secrets` for the secrets-only mode), `replaced`, `new`, `types` (counts by type), `architecture` (count); never the names |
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
| `notes_indexed` | info | `decisions`, `accepted`, `projects`, `sessions`, `exchanges`, `commits`, `seconds`: the notes index was rebuilt; never the notes |
| `notes_source_failed` | warning | `source`: a plugin's notes (such as the commits) couldn't be read, so the index was built without them |
| `notes_searched` | info | `project`, `hits`: a brief's decisions were searched; never what was searched for |
| `memory_searched` | info | `project`, `hits`, `words` (whether words were given), `by_meaning` (notes the embedding model found): the memory was searched or listed; never what for |
| `mcp_initialized` | info | `version`: a client started using the memory server |
| `mcp_called` | info | `tool`, `ok`: a memory server tool was called; never what with, or what it returned |
| `mcp_refused` | warning | `reason` (`token` or `origin`): a request to the memory server was refused |
| `memory_related` | info | `hits`, `best`: notes like one note were found, for its related block or read_memory |
| `fact_remembered` | info | `project`, `file`: a fact was added to a facts file |
| `fact_forgotten` | info | `project`, `file`: a fact was taken out, after a spoken yes |
| `note_linked` | info | `source`, `target`, `added`: a link was added to a note's related block |
| `notes_related` | info | `note`, `related`: a new note was given its related block |
| `decision_cited` | info | `note`, `source`: a decision was given the line saying where it came from |
| `links_failed` | warning | `job`, `reason`: a proposed decision couldn't be linked; it and the answer still stand |
| `memory_recalled` | info | `project`, `hits`, `best` (the best similarity, offered or not): notes were recalled for a question, or none were; never the question |
| `recall_error` | error | a recall failed unexpectedly; the question goes on without it |
| `embeddings_loaded` | info | `model`, `seconds`: the embedding model loaded |
| `embeddings_failed` | warning | `reason`: the embedding model can't load or run, so the notes are searched by words alone until a restart; logged once |
| `notes_embedded` | info | `made`, `cached`: notes embedded while the index was rebuilt, and those whose vectors were cached |
| `project_inferred` | info | `project` (or none), `why` (named, notes, continued or ambiguous), `candidates`: Automatic chose a project, or found it ambiguous; never the question |
| `unknown_project` | info | A project was asked for by voice that isn't in the notes |
| `project_made` | info | `project`: a project was made by voice |
| `project_named` | info | A project wasn't made, because its name has a real name in it; never the name |
| `project_failed` | warning | `reason`: a project couldn't be made, or the project dropdown couldn't be set |
| `project_not_chosen` | warning | `project`, `reason`: a project was made, but the dropdown couldn't be switched to it |
| `conversation` | info | `satellite`: it asked which project and listened for the answer |
| `conversation_failed` | error | `satellite`, `reason`: it couldn't ask on the satellite |
| `talk_on` | info | `satellite`: conversation mode was turned on, listening on that satellite |
| `talk_off` | info | Conversation mode was turned off |
| `talk_quiet` | info | `seconds`: nothing was said for `DISPATCH_TALK_MINUTES`, so conversation mode turned itself off |
| `talk_reset` | info | The switch was found on when Home Assistant connected, left on by a dispatcher that stopped mid-conversation, so it was turned off |
| `talk_waiting` | info | `satellite`: an announcement started just after a stopped reply, so conversation mode listens once that ends |
| `talk_interrupted` | info | `satellite`: you talked over a reply there, so it was stopped and asked to listen |
| `talk_failed` | error, warning | `satellite`, `reason`: a satellite couldn't be asked to listen again, so conversation mode is off; or the switch couldn't be turned off |
| `notes_error` | warning | `reason`, `job` if a question went without its notes: the notes couldn't be read |
| `memory_proposed` | info | `project`, `decision` (the file name), `supersedes`: a decision from an answer, written for review |
| `memory_dropped` | info | `job`: Claude proposed a decision for a question with no project, so it wasn't kept |
| `memory_failed` | warning | `job`, `reason`: a proposed decision couldn't be written; the answer still stands |
| `conversation_logged` | info | `file`, `conversation` (its thread), `project`: an exchange was added to the day's conversation log |
| `conversation_log_failed` | warning | `job`, `reason`: an exchange couldn't be logged; the answer still stands |
| `local_conversation_logged` | info | `file`, `project`: the local model's own answer was added to the day's conversation log |
| `local_turn_skipped` | info | `reason` (`house`, `claude` or `off`), `tools` (how many it called): a turn of the local model's wasn't logged |
| `local_turn_failed` | warning | `reason`: the local model's answer couldn't be logged |
| `threaded` | info | `job`, `turns` (sent in full), `summed`: a follow-up went with its conversation so far |
| `briefed` | info | `job`, `project`, `state_chars`, `decisions`, `recalled`: what went with a question; never the notes |
| `session_noted` | info | `project`, `file`: a plugin's session note was written |
| `state_revised` | info | `project`, `chars`: a plugin rewrote a `state.md`, for review |
| `state_over_budget` | warning | `project`, `chars`, `budget`: a `state.md` to trim |
| `notes_unredacted` | warning | `project`, `count`: real names in the notes, replaced before sending; run `notes check` |
| `override_failed` | warning | `reason`: the dropdown couldn't be set |
| `unknown_target` | info | No sink or area matched a spoken target; what was heard isn't logged |
| `ha_connected` | info | Following Home Assistant over the websocket |
| `ha_starting` | info | Connected while Home Assistant is still starting; the options are set once it has |
| `ha_lost` | warning | `reason`; reconnecting, backing off from 5 s to a minute. Logged when the problem changes |
| `local_only` | info | `on`: the Local only switch changed, so questions do or don't go to Claude |
| `local_unknown` | warning | `reason`: the Local only switch couldn't be read, so it's left as it was |
| `started` | info | `workers`, `waiting` |
| `requeued` | warning | `count`, jobs that were running when the service stopped |
| `interrupted` | warning | `count`, jobs still running at shutdown |
| `finish_hook_failed` | error | `job`; the traceback: a finished job couldn't be passed on to be announced |
| `plugin_loaded` | info | `plugin`, `kinds`, `actions` and `tools`, the job kinds, voice actions and tools it added |
| `plugin_failed` | error | `plugin`, `reason`: it didn't import or set up, so it's left out and the service runs without it |
| `plugin_start_failed` | error | `plugin`, `reason`; its kinds and actions stay, but whatever it runs itself didn't start |
| `plugin_stop_failed` | error | `plugin`, `reason` |
| `plugin_action_failed` | error | `plugin`, `action`, `reason`; the voice assistant said sorry instead. What was asked isn't logged |
| `plugin_claim_failed` | error | `plugin`, `reason`; the question went on to Claude as usual. What was asked isn't logged |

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