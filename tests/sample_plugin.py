"""A plugin for the tests: a job kind, two voice actions (one that fails), a tool, and a start and stop it
records."""

from typing import Any

from dispatcher.tools import Tool
from dispatcher.jobs import Job
from dispatcher.jobs.kinds import Kind
from dispatcher.plugins.context import Context, Plugin

events: list[str] = []


class Sample(Plugin):
    def __init__(self, ctx: Context):
        self.ctx = ctx

    async def start(self) -> None:
        events.append("start")

    async def stop(self) -> None:
        events.append("stop")


def setup(ctx: Context) -> Plugin:
    async def shout(job: Job) -> str:
        return job["request"].upper()

    async def hello(body: dict[str, object]) -> str:
        return f"Hello from {ctx.name}, {body.get('target', 'you')}."

    async def broken(body: dict[str, object]) -> str:
        raise RuntimeError("it broke")

    ctx.add_kind("shout", Kind(shout))
    ctx.add_action("hello", hello)
    ctx.add_action("broken", broken)

    async def greet(given: dict[str, Any]) -> str:
        return f"Hello, {given['name']}."

    async def claim(body: dict[str, Any]) -> str | None:
        request = body["request"]
        if request.startswith("boom"):
            raise RuntimeError("the claim broke")
        if body.get("more"):
            return "More from sample." if claimed else None
        if request.startswith("sample:"):
            claimed.append(request)
            return f"Sample has {request.removeprefix('sample:').strip()}."
        return None

    claimed: list[str] = []
    ctx.claim_questions(claim)

    ctx.add_tool(Tool("greet", "Greet someone by name.", greet, {"name": {"type": "string"}}, ("name",)))
    return Sample(ctx)