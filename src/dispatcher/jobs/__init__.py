"""The job queue: jobs are kept in SQLite and run by a pool of asyncio workers.

A job is saved before it's run, so nothing is lost if the service stops. Jobs that were running when
it stopped are queued again when it starts. A job whose kind finds a reason to hold it (such as
mentioning the home's architecture) waits as 'held' until it's approved or cancelled.

    kinds.py   what a kind of job does, and echo, the kind for testing
    store.py   Jobs: the store and the worker pool, and a few values kept across restarts
"""

from typing import Any

# A job as the store gives it: a row of the jobs table, by column
Job = dict[str, Any]


class JobError(Exception):
    """An expected way for a job to fail, such as an unreachable service. Logged without a traceback."""


class NotFound(LookupError):
    pass


class Conflict(ValueError):
    """The job isn't in a state that allows this."""