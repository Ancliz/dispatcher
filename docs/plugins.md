# Plugins

A plugin adds to the dispatcher without changing it: kinds of job, voice actions, and anything it runs
itself, such as a server or a timer. It's a Python module named in `DISPATCH_PLUGINS`. Without that
setting the dispatcher is exactly what it is without plugins.

## Turning one on

```sh
DISPATCH_PLUGINS=desktop,claude_code
```

Each name is a module Python can import: installed into the dispatcher's environment
(`.venv/bin/pip install -e ../desktop`), or in a folder on `PYTHONPATH`. In Docker, install the plugin
into the image or mount its folder and set `PYTHONPATH` in `compose.yaml`; neither is set up yet.

`GET /health` lists the plugins that loaded. A plugin that fails to import or set up is logged
(`plugin_failed`) and left out, and the dispatcher runs without it. Anything a plugin added before it
failed is dropped with it.

## Writing one

A plugin is a module with a `setup(ctx)` function. It adds what it brings through `ctx`, and returns a
`Plugin` if it has something to start and stop, or `None`:

```python
from dispatcher.jobs.kinds import Kind
from dispatcher.plugins.context import Context, Plugin


class Lights(Plugin):
    async def start(self) -> None: ...   # after the job workers start
    async def stop(self) -> None: ...    # after they stop, so none of its jobs is still running


def setup(ctx: Context) -> Plugin:
    async def count(job) -> str:
        return f"{len(job['request'].split())} words"

    async def hello(body) -> str:
        return f"Hello, {body.get('target', 'you')}."

    ctx.add_kind("count", Kind(count, announce=True))
    ctx.add_action("hello", hello)
    return Lights()
```

- **Kinds of job** take the job and return its result, as text or an `Outcome`, the same as the
  built-in kinds (see `jobs/kinds.py`). They're added with `POST /jobs` or `ctx.jobs.add`, and run by
  the same workers, so `DISPATCH_CONCURRENCY` covers them too.
- **Voice actions** take the body Home Assistant sent and return the sentence to say, or the sentence
  and a note for the local model. One that raises says "Sorry, that didn't work." and is logged
  (`plugin_action_failed`), without what was asked.
- A name that's already taken, by the dispatcher or a plugin loaded earlier, stops the plugin loading.

## What a plugin is given

| `ctx.` | What it is |
| --- | --- |
| `name` | The module's name, as in `DISPATCH_PLUGINS` |
| `args` | The dispatcher's options |
| `data` | A folder of its own, `data/plugins/<name>`, made for it |
| `log` | A logger named `dispatcher.plugins.<name>` |
| `jobs` | The job store: add jobs and look them up |
| `notes`, `index` | The notes repo and its search index |
| `speaker` | Says things where you are: `await ctx.speaker.speak("The backup finished.")` |
| `answers` | Finished jobs' answers, and following up on one |
| `projects` | Which notes project a question goes in, and making projects |
| `gateway` | The redaction gateway, up to date: call `ctx.gateway()` each time. `redact(text)` replaces every identifier; `redact(text, names=False)` replaces only secrets and personal details (see [Redaction](redaction.md#secrets-only)). It raises `PrivacyGatewayError` when it can't run, and then nothing may be sent out of the house |

These are the dispatcher's own parts. Use them, but don't replace them.

## Home Assistant's side

A plugin's sentences and intent scripts are its own files, next to `claude.yaml`: a
`custom_sentences/en/<plugin>.yaml`, and a package whose intent scripts call the dispatcher through
`script.claude_voice` with the plugin's action:

```yaml
intent_script:
  PluginHello:
    action:
      - action: script.claude_voice
        data:
          body:
            action: hello
            target: "{{ target }}"
        response_variable: result
      - stop: Done
        response_variable: result
    speech:
      text: "{{ action_response.speech }}"
```

`/voice` takes any action a plugin added, so nothing in `claude.yaml` changes.

## Not yet

- **Tools for Claude.** Claude has no tools of ours to call yet. Plugins will add them once there's a
  tool loop (steps 17 and 20).