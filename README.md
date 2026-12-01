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

Logs go to stdout as JSON lines, so Alloy picks them up as `{container="dispatcher"}`.

## Developing

```sh
conda env create -p .venv -f environment.yml
.venv/bin/python dispatcher.py --data ./data
.venv/bin/python -m pytest
```

`logsetup.py` is shared, unchanged, with claude-proxy, ollama-primer and chatterbox-stream-shim.
Keep the copies in sync.