# Plugins

A plugin adds to the dispatcher without changing it: kinds of job, voice actions, tools for the local
model, and anything it runs itself, such as a server or a timer. It's a Python module named in `DISPATCH_PLUGINS`. Without that
setting the dispatcher is exactly what it is without plugins.

## Turning one on

```sh
DISPATCH_PLUGINS=desktop,claude_code
```

Each name is a module Python can import: installed into the dispatcher's environment
(`.venv/bin/pip install -e ../desktop`), or in a folder on `PYTHONPATH`. In Docker, install the plugin
into the image, or mount its folder and set `PYTHONPATH` in a `compose.override.yaml`, as
[claude-runner's README](../../claude-runner/README.md#the-dispatcher) does.

`GET /health` lists the plugins that loaded. A plugin that fails to import or set up is logged
(`plugin_failed`) and left out, and the dispatcher runs without it. Anything a plugin added before it
failed is dropped with it.

## Writing one

A plugin is a module with a `setup(ctx)` function. It adds what it brings through `ctx`, and returns a
`Plugin` if it has something to start and stop, or `None`:

```python
from dispatcher.jobs.kinds import Kind
from dispatcher.plugins.context import Context, Plugin
from dispatcher.tools import Tool, ToolError


class Lights(Plugin):
    async def start(self) -> None: ...   # after the job workers start
    async def stop(self) -> None: ...    # after they stop, so none of its jobs is still running


def setup(ctx: Context) -> Plugin:
    async def count(job) -> str:
        return f"{len(job['request'].split())} words"

    async def hello(body) -> str:
        return f"Hello, {body.get('target', 'you')}."

    async def lamp_state(given) -> str:
        if given["lamp"] not in ("desk", "floor"):
            raise ToolError("there's a desk lamp and a floor lamp")
        return f"The {given['lamp']} lamp is on."

    ctx.add_kind("count", Kind(count, announce=True))
    ctx.add_action("hello", hello)
    ctx.add_tool(Tool("lamp_state", "Say whether a lamp is on.", lamp_state,
                      {"lamp": {"type": "string", "description": "desk or floor"}}, ("lamp",)))
    return Lights()
```

- **Kinds of job** take the job and return its result, as text or an `Outcome`, the same as the
  built-in kinds (see `jobs/kinds.py`). They're added with `POST /jobs` or `ctx.jobs.add`, and run by
  the same workers, so `DISPATCH_CONCURRENCY` covers them too.
- **Voice actions** take the body Home Assistant sent and return the sentence to say, or the sentence
  and a note for the local model. One that raises says "Sorry, that didn't work." and is logged
  (`plugin_action_failed`), without what was asked.
- **Tools** are for the local model, which calls them through a Home Assistant script (below). One
  takes its input, checked against `properties` and `required` first, and returns text for the model
  to answer from. Raise `ToolError` with a message when a call can't be done; anything else raised is
  logged (`tool_error`) and the model is told it failed. A call has 9 seconds, and what it returns is
  cut at 8,000 characters. Nothing it takes or returns leaves the house. See
  [The local model's tools](voice.md#the-local-models-tools).
- **Anything destructive needs a spoken yes:** deleting, cancelling, sending data out of the house,
  running commands on other machines, copying files to or from them, pushing or merging code, changing
  the network, spending money. Give such a tool `confirm`, an async function that takes the checked
  input and says the call back as a question ("Delete the 3 old backups on the NAS?"), or raises
  `ToolError` if it can't be done. The call doesn't run when the model makes it: the satellite asks
  the question, and it runs only on a yes there. Reading things, and changes that are easily undone,
  need no `confirm`.
- **Claiming questions:** `ctx.claim_questions(claim)` has the plugin asked first about every
  question on its way to Claude, by voice or from the local model, and "tell me more". `claim` takes
  `{"request": ..., "think": ...}` (with `"more": true` for a follow-up) and returns the reply,
  having dealt with the question, or `None` to leave it to the core. Plugins are asked in the order
  they loaded; one whose claim raises is logged (`plugin_claim_failed`) and the question goes on as
  usual. Local only is checked before any plugin is asked.
- **Which dispatcher it works with:** a plugin that uses more than `ctx` depends on modules that can change in any
  release. Compare `dispatcher.service.VERSION` before importing them, and raise `PluginError` if it's too old, so
  the log says that rather than naming a failed import. claude_code's `needs.py` is an example.
- A name that's already taken, by the dispatcher or a plugin loaded earlier, stops the plugin loading.

## What a plugin is given

| `ctx.` | What it is |
| --- | --- |
| `name` | The module's name, as in `DISPATCH_PLUGINS` |
| `args` | The dispatcher's options |
| `data` | A folder of its own, `data/plugins/<name>`, made for it |
| `log` | A logger named `dispatcher.plugins.<name>` |
| `jobs` | The job store: add jobs and look them up |
| `notes`, `index` | The notes repo and its search index. `index.add_source(name, notes, signature)` adds notes of the plugin's own, such as claude_code's commits: `notes()` gives them as `Item`s, already redacted, and `signature()` changes whenever they do |
| `speaker` | Says things where you are: `await ctx.speaker.speak("The backup finished.")` |
| `answers` | Finished jobs' answers, and following up on one |
| `projects` | Which notes project a question goes in, and making projects |
| `gateway` | The redaction gateway, up to date: call `ctx.gateway()` each time. `redact(text)` replaces every identifier; `redact(text, names=False)` replaces only secrets and personal details (see [Redaction](redaction.md#secrets-only)). It raises `PrivacyGatewayError` when it can't run, and then nothing may be sent out of the house |
| `local_only` | Whether the Local only switch is on: `ctx.local_only()`. While it is, nothing may be sent to Claude, so a plugin that sends anything refuses, as the core does |
| `start_talking` | Turns conversation mode on: `await ctx.start_talking()`. Does nothing without conversation mode set up |
| `keep_talking` | Counts as something said, so conversation mode doesn't turn itself off for quiet: `ctx.keep_talking()`, while you wait on something slow that will be spoken |
| `confirm` | Asks for a spoken yes: `ctx.confirm(question, then)` has the satellite last spoken to ask `question`, then says what `await then(answer)` returns. `answer` is `True` for yes, `False` for no, and `None` for neither, or if it couldn't be asked. Returns `False`, having asked nothing, when there's no satellite. For a tool, give it `confirm` instead |
| `switched_on` | Whether a Home Assistant switch that asks for more care is on: `await ctx.switched_on("input_boolean.…")`. One that can't be read counts as on, and one that doesn't exist as off |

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

A tool needs a script exposed to Assist, which the local model sees as a tool, sending the `tool`
action with the tool's name and input:

```yaml
script:
  lamp_state:
    alias: Lamp state
    description: Says whether the desk or floor lamp is on. Call it when the user asks about a lamp.
    mode: parallel
    fields:
      lamp:
        description: desk or floor
        required: true
        selector:
          text:
    sequence:
      - action: script.claude_voice
        data:
          body:
            action: tool
            tool: lamp_state
            input:
              lamp: "{{ lamp }}"
        response_variable: result
      - stop: Done
        response_variable: result
```