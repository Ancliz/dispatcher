# Dispatcher

Lets the house assistant hand heavy questions to Claude without making you wait, and without sending
anything that identifies your home. The local assistant answers straight away and queues the job
here; the dispatcher strips names, addresses and the shape of your setup, sends what's left to a
worker, and speaks the answer in the room you're in when it's done.

You ask by voice through Home Assistant. It queues the question, redacts it, holds it
if it mentions your architecture, asks Claude, and speaks a short answer on the speaker nearest you.
Questions can belong to a project in the notes repo, and Claude gets that project's background. It also
says how the house's services are, such as whether the local model is up, without asking a model.

[CHANGELOG.md](CHANGELOG.md) has what's in each version; `/health` says which one is running.

## Setting up

```sh
cp .env.example .env
mkdir -p data/private && cp config/terms.example.yaml data/private/terms.yaml  # then fill in your own
cp config/targets.example.yaml data/targets.yaml                               # and your speakers
docker compose up -d --build
curl http://localhost:11437/health
curl http://localhost:11437/metrics
```

Then set up Home Assistant's side, to ask by voice: see [Asking by voice](docs/voice.md).

## Works with

All optional: the dispatcher runs without them.

| | Version | Without it |
| --- | --- | --- |
| [ollama-primer](../ollama-primer) | Later than 0.1.0, for `/status` | "Is the LLM reachable?" and the like can't be answered, and the local model's answers aren't logged or given recalled notes |
| [claude-runner](../claude-runner) | 0.1.3 or later with dispatcher 0.5. Its plugin says which dispatchers it works with, and is left out if this one is too old | No Claude Code by voice |
| [interrupter](../interrupter) | Any, with a dispatcher later than 0.5.0 | A reply can't be interrupted by talking over it, only by "stop" |

## Guides

| Guide | What's in it |
| --- | --- |
| [Jobs](docs/jobs.md) | The job API, the kinds of job, asking Claude, and held jobs |
| [Announcing](docs/announcing.md) | How the sink for an answer is chosen, the fallback, and `POST /announce` |
| [Asking by voice](docs/voice.md) | Home Assistant's side, the sentences, handing questions over without saying "ask Claude", how the services are, local only, conversation mode and follow-ups |
| [Notes](docs/notes.md) | The notes repo: projects, briefs, proposed decisions and conversation logs |
| [Redaction](docs/redaction.md) | What the gateway replaces and holds, and the names learned from Home Assistant |
| [Logs and metrics](docs/logs-and-metrics.md) | The metrics, every logged event, and what was left out on purpose |
| [Plugins](docs/plugins.md) | Adding job kinds and voice actions from a module of your own, and what a plugin is given |
| [Developing](docs/developing.md) | The code's layout, setting up the environment, the tests and type checks |