"""The commands that work on the data: redact, restore and learn."""

import argparse, asyncio, os, sys

from dispatcher.cli.defaults import command_parser, gateway
from dispatcher.homeassistant import HAAccess
from dispatcher.homeassistant import HomeAssistantError
from dispatcher.homeassistant.names import changes, fetch, names, single_words, union
from dispatcher.privacy import PrivacyGatewayError
from dispatcher.privacy.files import read_learned, save_learned


def redact(args: argparse.Namespace) -> None:
    """Show exactly what would be sent to Claude for some text, without sending or saving anything."""
    text = " ".join(args.text) if args.text else sys.stdin.read()
    try:
        out = gateway(args).redact(text, save=False, names=not args.secrets_only)
    except PrivacyGatewayError as err:
        sys.exit(f"nothing would be sent: {err}")
    print("Would send:\n")
    print(out.text.rstrip("\n"))
    if out.replaced:
        print("\nReplaced:")
        width = max(map(len, out.replaced))
        for placeholder, original in out.replaced.items():
            print(f"  {placeholder.ljust(width)}  {original}")
    if out.architecture:
        print(f"\nHeld until approved, for mentioning: {', '.join(out.architecture)}")


def redact_parser() -> argparse.ArgumentParser:
    parser = command_parser("redact", redact.__doc__)
    parser.add_argument("text", nargs="*", help="the text to check (default: read from stdin)")
    parser.add_argument("--secrets-only", action="store_true",
                   help="replace only secrets and personal details, as the secrets-only mode does")
    return parser


def restore(args: argparse.Namespace) -> None:
    """Print a note with the real names put back for its placeholders. Only on this machine."""
    try:
        with open(args.file, encoding="utf-8") as f:
            text = f.read()
        print(gateway(args).restore(text), end="")
    except (OSError, UnicodeDecodeError) as err:
        sys.exit(f"couldn't read {args.file}: {err}")
    except PrivacyGatewayError as err:
        sys.exit(str(err))


def restore_parser() -> argparse.ArgumentParser:
    parser = command_parser("restore", restore.__doc__)
    parser.add_argument("file", help="the note to read")
    return parser


def learn(args: argparse.Namespace, ha: HAAccess) -> None:
    """Read the home's names from Home Assistant now, and show what was found."""
    if not ha:
        sys.exit("set HA_URL and HA_TOKEN (in .env) to learn from Home Assistant")
    path = os.path.join(args.data, "private", "learned.json")
    try:
        found = names(asyncio.run(fetch(ha.url, ha.token)))
        old = {} if args.forget else read_learned(path)
    except (HomeAssistantError, PrivacyGatewayError) as err:
        sys.exit(str(err))
    added, missing = changes(old, found)
    merged = union(old, found)
    for kind, values in merged.items():
        print(f"{kind}: {len(values)}")
    print(f"\n{added} new, {missing} no longer in Home Assistant{'' if args.forget else ' (kept)'}")
    words = single_words(merged)
    if words:
        print(f"\nOne-word names, which may be too generic. Add any that are to 'ignore' in terms.yaml:\n")
        print("  " + ", ".join(words))
    if args.dry_run:
        print("\nDry run: nothing saved.")
    else:
        save_learned(path, merged)
        print(f"\nSaved to {path}.")


def learn_parser() -> argparse.ArgumentParser:
    parser = command_parser("learn", learn.__doc__)
    parser.add_argument("--dry-run", action="store_true", help="show what would be learned without saving it")
    parser.add_argument("--forget", action="store_true", help="drop names learned before that Home Assistant no longer has")
    return parser