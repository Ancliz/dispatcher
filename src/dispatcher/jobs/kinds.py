"""What a kind of job does, and echo, the kind for testing."""

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any

from dispatcher.jobs import Job


@dataclass(frozen=True)
class Outcome:
    """What a kind can return instead of plain text: the full result, and a short line to speak. A kind
    that sends text out of the house also gives what it sent and got back, redacted, so a follow-up in
    the same thread can send them again exactly."""
    result: str
    say: str | None = None
    sent: str | None = None
    reply: str | None = None


@dataclass(frozen=True)
class Kind:
    """What a kind of job does. `run` takes the job and returns the result, as text or an Outcome;
    raising fails the job. `check`, if set, takes the request text and returns what the job should be
    held for (empty to go ahead). It's asked when the job is added and again just before it runs,
    unless it was approved; raising from it refuses the job when it's added and fails it when it's
    about to run. `announce` passes each job that ends done or failed to the store's `on_finish`."""
    run: Callable[[Job], Coroutine[Any, Any, str | Outcome]]
    check: Callable[[str], list[str]] | None = None
    announce: bool = False  # whether a finished (done or failed) job is spoken


def echo(seconds: float) -> Kind:
    """A test kind: waits, then returns the request unchanged. Its result is announced, so it tests
    the whole path to a speaker without Claude."""
    async def run(job: Job) -> str:
        await asyncio.sleep(seconds)
        return job["request"]
    return Kind(run, announce=True)