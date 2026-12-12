"""Where things are, and what the options default to."""

import argparse, os
from dataclasses import dataclass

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
    ha_url: str
    ha_token: str


def defaults() -> Defaults:
    env = os.environ.get
    # The notes repo, "memory", lives beside this project by default
    return Defaults(env("DISPATCH_DATA", os.path.join(ROOT, "data")),
                    env("DISPATCH_NOTES", os.path.join(os.path.dirname(ROOT), "memory")),
                    env("HA_URL", ""), env("HA_TOKEN", ""))


def command(name: str, description: str | None, d: Defaults) -> argparse.ArgumentParser:
    """The parser for 'dispatcher NAME', with --data."""
    p = argparse.ArgumentParser(prog=f"dispatcher {name}", description=description)
    p.add_argument("--data", default=d.data, help="where jobs and private files live")
    return p


def gateway(args: argparse.Namespace) -> PrivacyGateway:
    """The gateway for the private files in --data."""
    return PrivacyGateway(os.path.join(args.data, "private"))