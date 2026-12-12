"""The redaction gateway: nothing that identifies the home leaves this machine.

Identifiers (names, hosts, addresses, people, rooms) are replaced with stable typed placeholders such
as <HOST-1>, and restore() puts the real names back into answers. Architecture terms (products, models,
how things connect) aren't replaced; they're reported, so the job can be held until it's approved.

That's the full mode, and the default. The secrets-only mode, redact(text, names=False), replaces only
secrets and personal details (emails, phone numbers, postal addresses, coordinates), and lets names,
network addresses and architecture through. Both are a safety net: secrets and personal details
shouldn't be in a request at all.

The gateway fails closed: any problem raises PrivacyGatewayError, and the caller must then send nothing.

    patterns.py  what an identifier looks like, besides the names in the term list
    files.py     the private files: the term list, the names learned from Home Assistant, the placeholders
    gateway.py   PrivacyGateway: redacts text, and restores answers
"""

import re


class PrivacyGatewayError(Exception):
    """Redaction couldn't be done safely, so nothing may be sent."""


def same(text: str) -> str:
    """The form two spellings of one name share: case and separators don't matter."""
    return re.sub(r"[-_\s]+", "", text.casefold())