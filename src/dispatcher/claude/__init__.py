"""Asking Claude: sends redacted questions, and parses each answer into a line to speak and a full answer.

Only text that has been through the gateway may be passed in here. The system prompt is fixed, so it
can be cached; anything that changes between requests goes after it.

    prompt.py   the system prompt, and the request built for each question
    answer.py   reading the answer: its spoken line, the full answer, and any decision it proposes
    client.py   Claude: sends the request, or saves it instead in capture mode
"""


class ClaudeError(Exception):
    """The question couldn't be answered; the message says why, and is safe to show."""