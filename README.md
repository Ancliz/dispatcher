# Dispatcher

Lets the house assistant hand heavy questions to Claude without making you wait, and without sending
anything that identifies your home. The local assistant answers straight away and queues the job
here; the dispatcher strips names, addresses and the shape of your setup, sends what's left to a
worker, and speaks the answer in the room you're in when it's done.

Version 0.0.2. So far it queues jobs and runs a test `echo` kind; nothing is sent to Claude yet.

## Setting up

```sh
cp .env.example .env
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

curl localhost:11437/jobs/1                    # one job
curl localhost:11437/jobs/latest               # the newest job
curl 'localhost:11437/jobs/latest?status=done' # the newest finished job
```

A job's status is `queued`, `held`, `running`, `done` or `failed`. A failed job's `error` says why.

## Logs and metrics

What happens is logged, and what's true right now is a metric:

- **Loki** gets the logs, as JSON lines on stdout that Alloy picks up as `{container="dispatcher"}`.
  Jobs finishing, failing and being rejected, and how long they took, are counted from these.
- **Prometheus** gets the queue's current state from `GET /metrics`, which Alloy scrapes.

[grafana-dashboard.json](grafana-dashboard.json) is a dashboard that uses both (Dashboards → New →
Import). Its `job` box must match the scrape's `job_name`.

To scrape `/metrics`, add this to Alloy's config. Use the name of your own `prometheus.remote_write`
component:

```alloy
prometheus.scrape "dispatcher" {
  targets         = [{"__address__" = "<GPU-BOX>:11437"}]
  job_name        = "dispatcher"
  scrape_interval = "30s"
  forward_to      = [prometheus.remote_write.default.receiver]
}
```

| Metric | Meaning |
| --- | --- |
| `dispatcher_jobs{status}` | Jobs in the database with each status |
| `dispatcher_oldest_job_seconds{status}` | How long the oldest `queued` job has waited, and the oldest `running` job has run. A value that keeps climbing means a stuck queue or a hung job |
| `dispatcher_workers` | Jobs that can run at once |
| `dispatcher_info{version}` | Always 1; shows the running version |

| `event` | Level | Fields |
| --- | --- | --- |
| `queued` | info | `job`, `kind` |
| `running` | info | `job`, `kind`, `waited` (seconds in the queue) |
| `done` | info | `job`, `kind`, `seconds` |
| `failed` | error | `job`, `kind`, `seconds`; the traceback |
| `rejected` | info | `reason` |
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

## Developing

```sh
conda env create -p .venv -f environment.yml
.venv/bin/python dispatcher.py --data ./data
.venv/bin/python -m pytest
```

`logsetup.py` is shared, unchanged, with claude-proxy, ollama-primer and chatterbox-stream-shim.
Keep the copies in sync.