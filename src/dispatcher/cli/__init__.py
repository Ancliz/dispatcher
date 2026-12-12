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
from dispatcher.cli.defaults import defaults


def main() -> None:
    d = defaults()
    command = {"redact": commands.redact_parser, "restore": commands.restore_parser,
               "learn": commands.learn_parser, "notes": notes.parser}.get(sys.argv[1] if len(sys.argv) > 1 else "")
    args = command(d).parse_args(sys.argv[2:]) if command else serve.parser(d).parse_args()
    args.run(args)