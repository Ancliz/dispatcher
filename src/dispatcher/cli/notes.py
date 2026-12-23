"""dispatcher notes: work on the notes repo. Its pre-commit hook runs 'notes check --staged'."""

import argparse, os, subprocess, sys
from pathlib import Path

from dispatcher.cli.defaults import DEFAULTS, SRC, command_parser, gateway
from dispatcher.notes import NotesError, hook
from dispatcher.notes.index import Index
from dispatcher.notes.repo import Notes
from dispatcher.privacy import PrivacyGatewayError


def init(args: argparse.Namespace) -> None:
    """Make a notes repo: git, the folders, a README, a .gitignore and the pre-commit hook. Commits nothing."""
    try:
        made = hook.init(args.notes, sys.executable, SRC)
    except (OSError, subprocess.CalledProcessError) as err:
        sys.exit(f"couldn't set up {args.notes}: {err}")
    print(f"{args.notes}: made {', '.join(made)}.")


def check(args: argparse.Namespace) -> None:
    """Refuse notes with real names in them, and warn about architecture terms. The pre-commit hook runs
    this with --staged. Exits 1 if any file has a real name."""
    try:
        files = hook.staged_notes(os.getcwd()) if args.staged else [(path, Path(path).read_text(encoding="utf-8")) for path in args.files]
        findings = hook.check(gateway(args), files)
    except (OSError, UnicodeDecodeError, subprocess.CalledProcessError) as err:
        sys.exit(f"couldn't check the notes: {err}")
    except PrivacyGatewayError as err:
        sys.exit(f"the privacy check can't run, so nothing is allowed: {err}")
    refused = False
    for found in findings:
        for placeholder, name in found.identifiers.items():
            print(f"{found.path}: real name {name!r}; write {placeholder} instead", file=sys.stderr)
            refused = True
        if found.architecture:
            print(f"{found.path}: mentions {', '.join(found.architecture)} (allowed, but it's architecture)", file=sys.stderr)
    if refused:
        sys.exit("Notes hold only redacted text, so nothing was committed. 'dispatcher notes redact FILE' "
                 "puts the placeholders in for you.")


def redact(args: argparse.Namespace) -> None:
    """Replace the real names in notes with placeholders, in place, saving the placeholders so
    'restore' can put the names back. Architecture terms are left, and listed."""
    gw = gateway(args)
    for path in args.files:
        try:
            text = Path(path).read_text(encoding="utf-8")
            out = gw.redact(text)
            if out.replaced:
                Path(path).write_text(out.text, encoding="utf-8")
        except (OSError, UnicodeDecodeError) as err:
            sys.exit(f"couldn't redact {path}: {err}")
        except PrivacyGatewayError as err:
            sys.exit(f"the privacy check can't run, so {path} is unchanged: {err}")
        print(f"{path}: replaced {len(out.replaced)} name(s)"
              + (f"; mentions {', '.join(out.architecture)}" if out.architecture else ""))


def proposed(args: argparse.Namespace) -> None:
    """List the decisions written from Claude's answers that are waiting for review."""
    try:
        waiting = Notes(args.notes).proposed()
    except NotesError as err:
        sys.exit(str(err))
    if not waiting:
        print("Nothing is waiting for review.")
    for d in waiting:
        print(f"{d.project}/decisions/{d.name}  {d.title}  ({d.decided})")
    if waiting:
        print("\nTo accept one, set its status to accepted and commit it; to reject one, delete it.")


def search(args: argparse.Namespace) -> None:
    """Show the accepted decisions in a project that best match some text, as a worker would get them."""
    try:
        hits = Index(Notes(args.notes), os.path.join(args.data, "notes.db")).search(args.project, " ".join(args.text), args.limit)
    except NotesError as err:
        sys.exit(str(err))
    if not hits:
        print("Nothing matches.")
    for hit in hits:
        print(f"{hit.name}  {hit.title}  ({hit.decided})")


COMMANDS = {"init": init, "check": check, "redact": redact, "proposed": proposed, "search": search}


def run(args: argparse.Namespace) -> None:
    """Run the notes command the arguments name."""
    COMMANDS[args.command](args)


def parser() -> argparse.ArgumentParser:
    parser = command_parser("notes", "The notes repo.")
    parser.add_argument("--notes", default=DEFAULTS.notes, help="the notes repo")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help=init.__doc__)
    c = sub.add_parser("check", help=check.__doc__)
    c.add_argument("files", nargs="*", help="the notes to check")
    c.add_argument("--staged", action="store_true", help="check what's staged in the git repo here")
    r = sub.add_parser("redact", help=redact.__doc__)
    r.add_argument("files", nargs="+", help="the notes to redact in place")
    sub.add_parser("proposed", help=proposed.__doc__)
    s = sub.add_parser("search", help=search.__doc__)
    s.add_argument("project")
    s.add_argument("text", nargs="+")
    s.add_argument("--limit", type=int, default=5)
    return parser