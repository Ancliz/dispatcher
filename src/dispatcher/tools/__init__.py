"""Tools: the dispatcher's own abilities as tools the local language model can call, through Home
Assistant scripts that send {"action": "tool", "tool": ..., "input": {...}} to /voice.

    toolbox.py   Toolbox: the core's tools (the notes projects, the jobs, where answers go), and the
                 ones plugins add

A tool is a name, a description saying when to call it, the JSON Schema of what it takes, and an async
function that does it and returns text for the model to answer from. A ToolError's message goes back
as a failed call; any other exception is logged and goes back as a plain failure."""

import asyncio, logging, time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger("dispatcher.tools")

# A call that takes longer than this fails. Home Assistant's rest_command gives up after 10 seconds
TOOL_SECONDS = 9
# What a tool returns is cut at this many characters, so one result can't swamp the local model
TOOL_CHARS = 8000

# JSON Schema types, as Python checks them. A bool is an int in Python, but not an integer here
TYPES: dict[str, Callable[[Any], bool]] = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool)
}


class ToolError(Exception):
    """A call that can't be done, with a message for the model: "there's no job 12"."""


Run = Callable[[dict[str, Any]], Awaitable[str]]


@dataclass(frozen=True)
class Tool:
    """One tool. `properties` and `required` are the JSON Schema of its input, an object that takes
    nothing else; `call` checks the input against them before the tool runs."""
    name: str
    description: str
    run: Run
    properties: dict[str, Any] = field(default_factory=dict[str, Any])
    required: tuple[str, ...] = ()


def checked(tool: Tool, given: Any) -> dict[str, Any]:
    """`given`, if it's what the tool takes. Home Assistant's templates can turn a number into text, so
    an integer may come as digits."""
    if given is None:
        given = {}
    if not isinstance(given, dict):
        raise ToolError("the input must be an object")
    given = dict(given)  # pyright: ignore[reportUnknownArgumentType]
    for name, value in list(given.items()):
        schema = tool.properties.get(name)
        if schema is None:
            raise ToolError(f"{tool.name} doesn't take {name}")
        kind = schema.get("type")
        if kind == "integer" and isinstance(value, str) and value.strip().lstrip("-").isdigit():
            given[name] = value = int(value)
        if kind in TYPES and not TYPES[kind](value):
            raise ToolError(f"{name} must be a{'n' if kind == 'integer' else ''} {kind}")
    missing = [name for name in tool.required if name not in given]
    if missing:
        raise ToolError(f"{tool.name} needs {', '.join(missing)}")
    return given


async def call(tool: Tool | None, name: str, given: Any) -> tuple[str, bool]:
    """Run one call; returns what to tell the model, and whether it failed. Logs the tool's name, how
    long it took and whether it worked, never what it was given or returned."""
    began = time.perf_counter()
    failed = True
    try:
        if tool is None:
            raise ToolError(f"there's no tool called {name}")
        result = await asyncio.wait_for(tool.run(checked(tool, given)), TOOL_SECONDS)
        if len(result) > TOOL_CHARS:
            result = result[:TOOL_CHARS] + "\n\n(Cut short here.)"
        failed = False
    except ToolError as err:
        result = str(err)
    except TimeoutError:
        result = f"{name} took longer than {TOOL_SECONDS} seconds, so it was stopped"
    except Exception as err:
        log.exception("the %s tool failed", name, extra={"event": "tool_error", "tool": name})
        result = f"{name} failed ({type(err).__name__}); it may work if tried again"
    seconds = round(time.perf_counter() - began, 3)
    log.info("%s %s in %.1f s", name, "failed" if failed else "answered", seconds,
             extra={"event": "tool_called", "tool": name, "ok": not failed, "seconds": seconds, "chars": len(result)})
    return result, failed