"""Hands heavy questions from the house assistant to Claude, and brings the answers back to the room you're in.

`dispatcher` (or `python -m dispatcher`) runs the service, and `dispatcher COMMAND` one of the commands
(see cli/). The code is in these packages:

    service/        the service: its parts, the HTTP API, the job kinds and the metrics
    cli/            the command line
    privacy/        the redaction gateway: nothing that identifies the home leaves the machine
    claude/         asking Claude
    jobs/           the job queue
    notes/          the notes repo: what Claude should know about each project
    homeassistant/  Home Assistant's API, and the home's names
    announce/       saying things where you are
    house/          following Home Assistant: the satellites, switches and dropdowns
    voice/          the voice commands
    tools/          the local language model's tools
    plugins/        optional parts, loaded from modules named in DISPATCH_PLUGINS
    logsetup.py     logging, shared unchanged with the other services
"""