"""Where things are, what the options default to, and where Home Assistant is."""

import argparse, os
from dataclasses import dataclass

from dispatcher.homeassistant import HAAccess
from dispatcher.privacy.gateway import PrivacyGateway

# src/, which holds the dispatcher package, so the notes repo's hook can find it without an install
SRC = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# The project folder, above src/: data/ and a local logging.json live there
ROOT = os.path.dirname(SRC)


@dataclass(frozen=True)
class Defaults:
    """What the options default to, from the environment (see .env.example)."""
    data: str
    notes: str


# The notes repo, "memory", lives beside this project by default
DEFAULTS = Defaults(os.environ.get("DISPATCH_DATA", os.path.join(ROOT, "data")),
                    os.environ.get("DISPATCH_NOTES", os.path.join(os.path.dirname(ROOT), "memory")))


def homeassistant() -> HAAccess:
    """Where Home Assistant is and the token for it, from HA_URL and HA_TOKEN. Not an option's default:
    no option sets them."""
    return HAAccess(os.environ.get("HA_URL", ""), os.environ.get("HA_TOKEN", ""))


def command_parser(name: str, description: str | None) -> argparse.ArgumentParser:
    """The parser for 'dispatcher NAME', with --data."""
    parser = argparse.ArgumentParser(prog=f"dispatcher {name}", description=description)
    parser.add_argument("--data", default=DEFAULTS.data, help="where jobs and private files live")
    return parser


def gateway(args: argparse.Namespace) -> PrivacyGateway:
    """The gateway for the private files in --data."""
    return PrivacyGateway(os.path.join(args.data, "private"))