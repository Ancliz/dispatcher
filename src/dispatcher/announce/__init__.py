"""Saying things where you are: choosing a sink (any speaker in the house, or a phone) for each
message, and saying it there. Messages are never logged.

    targets.py   targets.yaml: the sinks and areas, quiet hours, and how each kind of sink is called
    router.py    Router: chooses the sink for a message
    speaker.py   Speaker: says a message, falling back to another sink if the one chosen refuses
    answers.py   Answers: says finished jobs, and follows up a voice question as soon as it's answered
"""


class AnnounceError(Exception):
    """Nothing was said, or nothing was changed in Home Assistant. `status` is the HTTP status that fits."""
    def __init__(self, reason: str, status: int = 503):
        super().__init__(reason)
        self.status = status