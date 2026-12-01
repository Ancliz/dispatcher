# Dispatcher

Lets the house assistant hand heavy questions to Claude without making you wait, and without sending
anything that identifies your home. The local assistant answers straight away and queues the job
here; the dispatcher strips names, addresses and the shape of your setup, sends what's left to a
worker, and speaks the answer in the room you're in when it's done.

Version 0.0.1. So far it only answers a health check.

## Setting up

```sh
cp .env.example .env
docker compose up -d --build
curl http://localhost:11437/health
```

Logs go to stdout as JSON lines, so Alloy picks them up as `{container="dispatcher"}`.

## Developing

```sh
conda env create -p .venv -f environment.yml
.venv/bin/python dispatcher.py --data ./data
```

`logsetup.py` is shared, unchanged, with claude-proxy, ollama-primer and chatterbox-stream-shim.
Keep the copies in sync.