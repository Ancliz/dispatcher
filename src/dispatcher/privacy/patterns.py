"""What an identifier looks like: the patterns found without a term list (hosts on local names,
private addresses, MAC addresses, emails, phone numbers, postal addresses, coordinates, tokens and
secrets), which of them are always replaced, how a term from the list is matched, and what a
placeholder looks like."""

import math, re
from collections import Counter
from dataclasses import dataclass

# Between letters and digits; a term matches only as a whole word, never inside a longer one
EDGE_BEFORE, EDGE_AFTER = r"(?<![\w])", r"(?![\w])"
# Spoken and written forms differ ("gpu box", "gpu-box", "gpu_box"), so separators in terms match any of these
SEPARATOR = r"[-_\s]*"

# Longest first, so home.arpa isn't cut short at home
LOCAL_SUFFIXES = r"home\.arpa|ts\.net|localdomain|intranet|internal|local|home|lan"

# Australian street types, written out or abbreviated, in any case
STREET_TYPES = (r"(?i:street|st|road|rd|avenue|ave|drive|dr|court|ct|place|pl|lane|ln|crescent|cres|parade|pde"
                r"|boulevard|blvd|close|cl|terrace|tce|way|highway|hwy|circuit|cct|grove|gr|square|sq|esplanade|esp"
                r"|rise|mews|row|walk|loop|parkway|pkwy|promenade|prom|gardens|gdns|heights|hts|vista|chase|glade)")
STATES = r"(?:NSW|VIC|QLD|SA|WA|TAS|NT|ACT)"
# A capitalised word of a street or suburb name: Smith, O'Connell, Wagga-Wagga
PLACE_WORD = r"[A-Z][a-zA-Z'’-]*"

# A placeholder such as <HOST-1>, with or without its brackets
PLACEHOLDER = re.compile(r"<?\b([A-Z][A-Z0-9_]*-\d+)\b>?")


@dataclass(frozen=True)
class Pattern:
    type: str
    regex: re.Pattern[str]
    group: str | None = None  # replace only this named group, not the whole match
    random: bool = False  # also check the match looks random enough to be a key


PATTERNS = [
    # Hosts on local names, with an optional scheme, credentials and port: http://nas.lan:5000
    Pattern("host", re.compile(rf"(?:[a-z][a-z0-9+.-]*://)?(?:[^\s/@:]+(?::[^\s/@]*)?@)?"
                               rf"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+(?:{LOCAL_SUFFIXES})(?::\d{{1,5}})?{EDGE_AFTER}",
                               re.IGNORECASE)),
    # Private, loopback, link-local and carrier-grade NAT (Tailscale) IPv4, with an optional prefix length
    Pattern("ip", re.compile(r"(?<![\d.])(?:10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2}"
                             r"|127(?:\.\d{1,3}){3}|169\.254(?:\.\d{1,3}){2}|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])(?:\.\d{1,3}){2})"
                             r"(?:/\d{1,2}|:\d{1,5})?(?![\d.]*\d)")),
    # MAC addresses, and 8-byte Zigbee and Thread addresses
    Pattern("mac", re.compile(r"(?<![\w:-])[0-9a-f]{2}(?:([:-])[0-9a-f]{2})(?:\1[0-9a-f]{2}){4}(?:(?:\1[0-9a-f]{2}){2})?(?![\w:-])",
                              re.IGNORECASE)),
    # Any IPv6 address; a home's global prefix identifies it as well as a private one does
    Pattern("ip", re.compile(r"(?<![\w:])(?:(?:[0-9a-f]{1,4}:){7}[0-9a-f]{1,4}|(?:[0-9a-f]{1,4}:){1,7}:(?:[0-9a-f]{1,4}(?::[0-9a-f]{1,4}){0,6})?"
                             r"|::(?:[0-9a-f]{1,4}:){0,6}[0-9a-f]{1,4})(?:/\d{1,3})?(?![\w:])", re.IGNORECASE)),
    Pattern("email", re.compile(r"(?<![\w.+-])[\w.+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+", re.IGNORECASE)),
    # Australian phone numbers: mobiles and landlines, local or international
    Pattern("phone", re.compile(r"(?<![\w+])(?:\+61[\s-]?\(?0?|\(?0)[2-478]\)?(?:[\s-]?\d){8}(?!\d)")),
    # A latitude and longitude pair, or one labelled value as in Home Assistant's config
    Pattern("coordinates", re.compile(r"(?<![\w.])-?\d{1,2}\.\d{3,}\s*,\s*-?\d{1,3}\.\d{3,}(?![\d.])")),
    Pattern("coordinates", re.compile(r"\b(?:lat|latitude|lon|lng|long|longitude)[\"']?\s*[:=]\s*(?P<value>-?\d{1,3}\.\d+)",
                                      re.IGNORECASE), group="value"),
    # A street address, with an optional unit, suburb, state and postcode: Unit 3, 12-14 Smith St, Newtown NSW 2042.
    # The street's name must be capitalised, so "5 km down the road" isn't one
    Pattern("address", re.compile(rf"(?<![\w./:-])(?:(?i:unit|apt|apartment|flat|shop|suite|level)\s*\d+[a-zA-Z]?,?\s*|\d+[a-zA-Z]?\s*/\s*)?"
                                  rf"\d{{1,5}}[a-zA-Z]?(?:\s*-\s*\d{{1,5}}[a-zA-Z]?)?"
                                  rf"(?:\s+{PLACE_WORD}){{1,3}}\s+{STREET_TYPES}\b\.?"
                                  rf"(?:,?\s+(?:{PLACE_WORD}\s+){{1,3}}{STATES}\b(?:\s+\d{{4}}\b)?)?")),
    # A suburb with its state and postcode, or a post office box: Newtown NSW 2042, PO Box 123
    Pattern("address", re.compile(rf"\b(?:{PLACE_WORD}\s+){{1,3}}{STATES}\s+\d{{4}}\b")),
    Pattern("address", re.compile(r"\b(?:P\.?\s?O\.?|G\.?P\.?O\.?)\s*Box\s+\d+\b", re.IGNORECASE)),
    # The password in credentials before a host, with or without a scheme: https://admin:pw@example.com
    Pattern("secret", re.compile(r"(?<![^\s/])[\w.+-]+:(?P<value>[^\s/@:]+)@(?=[\w\[])"), group="value"),
    Pattern("token", re.compile(r"\beyJ[\w-]+\.eyJ[\w-]+\.[\w-]+")),
    # The value after a word like password or token, however short
    Pattern("secret", re.compile(r"\b(?:password|passwd|pwd|passphrase|secret|token|api[_-]?key|access[_-]?key|auth)"
                                 r"[\"']?\s*[:=]\s*[\"']?(?P<value>[^\s\"',;]{4,})", re.IGNORECASE), group="value"),
    # Long random-looking strings: API keys, device ids, UUIDs, hashes
    Pattern("secret", re.compile(r"(?<![\w+/=-])[A-Za-z0-9+/=_-]{24,}(?![\w+/=-])"), random=True)
]

# The types replaced in both modes: secrets, and personal details that pin down a person or the home.
# The secrets-only mode replaces nothing else
ALWAYS = frozenset({"token", "secret", "email", "phone", "address", "coordinates"})


def looks_random(text: str) -> bool:
    """True for strings with letters and digits and high entropy, as keys and ids have and words don't.
    A slug of plain words and numbers, like a note's file name 0007-move-the-backups, isn't random:
    its words are still checked one by one against the names."""
    if not (any(c.isdigit() for c in text) and any(c.isalpha() for c in text)):
        return False
    parts = [p for p in re.split(r"[-_/]+", text) if p]
    if len(parts) >= 3 and all(p.isalpha() or p.isdigit() for p in parts):
        return False
    counts = Counter(text)
    entropy = -sum(n / len(text) * math.log2(n / len(text)) for n in counts.values())
    return entropy >= 3.5


def term_regex(term: str) -> re.Pattern[str]:
    """A term from the list as a regex: whole words, in any case, with any separator between them."""
    words = [re.escape(w) for w in re.split(r"[-_\s]+", term.strip()) if w]
    return re.compile(EDGE_BEFORE + SEPARATOR.join(words) + EDGE_AFTER, re.IGNORECASE)


def placeholder_type(placeholder: str) -> str:
    """The type a placeholder stands for, as it's written there: <HOST-1> is a HOST."""
    return placeholder[1:-1].rsplit("-", 1)[0]