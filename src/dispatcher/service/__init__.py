"""The dispatcher service: hands heavy questions from the house assistant to Claude, and brings the
answers back to the room you're in.

The local assistant stays quick and private; this service takes the slow work off its hands. Each job
is queued, stripped of anything that identifies the home, sent to a worker, and announced when done.

    app.py       Dispatcher: makes the parts, and starts and stops them
    api.py       the HTTP API, and the web app that serves it
    metrics.py   the /metrics page for Prometheus
    kinds.py     the kinds of job that send text out: redact, and quick and think, which ask Claude
    projects.py  Projects: which notes project a question goes in, and making projects
    learning.py  Learner: learns the home's names from Home Assistant
"""

VERSION = "0.4.0"