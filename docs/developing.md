# Developing

| Folder | What's in it |
| --- | --- |
| `src/dispatcher/` | The service, one package: `dispatcher` runs it, or a command. Its packages are below, with `logsetup.py` |
| `tests/` | pytest tests, a file for each package, with made-up data only. `support.py` has the fake Home Assistant they run against |
| `tools/` | `route_check.py`, where the local language model would send a list of sentences |
| `config/` | Log configs, and the example term list and targets |
| `grafana/` | The dashboard |
| `homeassistant/` | The Home Assistant package and sentences for asking by voice |
| `data/` | Jobs, private files and logs; never committed |

| Package in `src/dispatcher/` | What it does |
| --- | --- |
| `service/` | Makes the parts and runs them: the HTTP API, the job kinds that ask Claude, which project a question goes in, learning names, and the metrics |
| `cli/` | The command line: the service's options, and `redact`, `restore`, `learn` and `notes` |
| `privacy/` | The redaction gateway, and its private files: the term list, the learned names and the placeholders |
| `claude/` | The request sent to Claude, the client that sends it, and reading the answer |
| `jobs/` | The job store and its workers |
| `notes/` | The notes repo: projects, decisions, conversation logs, the search index, briefs, and the pre-commit check |
| `homeassistant/` | Home Assistant's API, and reading the home's names |
| `announce/` | Where answers go (`targets.yaml`), and saying them there |
| `house/` | Following Home Assistant: the satellites, the dropdowns, local only and conversation mode |
| `voice/` | The voice commands, their fixed replies, and how the services are |
| `tools/` | The local model's tools: running a call and asking for a spoken yes, the core's tools (the notes projects, the jobs, where answers go), and monitoring over Prometheus and Loki |
| `plugins/` | Loading the plugins named in `DISPATCH_PLUGINS`, and what each is given |

Each package's `__init__.py` says what's in its files.

```sh
conda env create -p .venv -f environment.yml  # also installs the package, for the dispatcher command
.venv/bin/dispatcher --data ./data
.venv/bin/python -m pytest
.venv/bin/pyright  # type checks: strict for privacy, homeassistant, claude, notes and announce; logsetup.py is skipped
```

`logsetup.py` is shared, unchanged, with claude-proxy, ollama-primer, chatterbox-stream-shim and
claude-runner. Keep the copies in sync.

claude-runner's `claude_code` plugin uses this package's own modules (`jobs`, `notes`, `privacy`, `voice` and
others), so a change to one can break it. Run its tests too, in `../claude-runner`, after changing what it
imports and before a release: they run against this folder as it is.