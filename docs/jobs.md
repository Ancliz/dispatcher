# Jobs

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

## Asking Claude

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
- The system prompt never changes, and is marked for caching. On its own it's shorter than the least
  the API will cache, so it's cached with a project's background, which goes after it (see
  [Notes](notes.md)). A follow-up's earlier exchanges get a cache breakpoint of their own.
- `DISPATCH_MODE=capture` saves each request to `data/captures/` instead of sending it, and answers
  "Captured; nothing was sent." It needs no API key.

## Held jobs

A job that would send something out (`quick`, `think` and `redact`) is checked when it's
added. If its redacted text still mentions an architecture term, it's `held` instead of queued; the
202 answer lists the terms in `held_for`, and the job's `reason` keeps them. They never leave the
house. Approving sends that one job, once; a later job that mentions the same terms is held again.
Every approval is logged as a warning.

A queued job is checked again just before it runs, in case the term list changed, unless it was
approved. If the gateway can't run, such jobs are refused with a 503 and nothing is queued.