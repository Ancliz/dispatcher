"""The command line. Without a command it runs the service; the commands work on the data and the notes:

    dispatcher redact TEXT     show exactly what would be sent to Claude for some text
    dispatcher restore FILE    show a note with the real names put back
    dispatcher learn           read the home's names from Home Assistant now
    dispatcher notes COMMAND   work on the notes repo: init, check, redact, proposed or search

    defaults.py  where things are, and what the options default to
    serve.py     the service's options, and running it
    commands.py  redact, restore and learn
    notes.py     notes
"""

import sys

from dispatcher.cli import commands, notes, serve
from dispatcher.cli.defaults import homeassistant


COMMANDS = {"redact": (commands.redact_parser, commands.redact),
            "restore": (commands.restore_parser, commands.restore),
            "learn": (commands.learn_parser, lambda args: commands.learn(args, homeassistant())),
            "notes": (notes.parser, notes.run)}


def main() -> None:
    name = sys.argv[1] if len(sys.argv) > 1 else ""
    if name in COMMANDS:
        parser, run = COMMANDS[name]
        run(parser().parse_args(sys.argv[2:]))
    else:
        serve.run(serve.parser().parse_args(), homeassistant())