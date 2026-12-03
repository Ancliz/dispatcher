"""The redaction gateway: nothing that identifies the home leaves this machine.

Identifiers (names, hosts, addresses, people, rooms) are replaced with stable typed placeholders such
as <HOST-1>, and restore() puts the real names back into answers. Architecture terms (products, models,
how things connect) aren't replaced; they're reported, so the job can be held until it's approved.

The gateway fails closed: any problem raises GatewayError, and the caller must then send nothing.
"""

import json, logging, math, os, re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import cast

import yaml

log = logging.getLogger("dispatcher.gateway")

SECTIONS = ("identifiers", "architecture", "ignore")
TYPE_NAME = re.compile(r"[a-z][a-z0-9_]*")
PLACEHOLDER = re.compile(r"<?\b([A-Z][A-Z0-9_]*-\d+)\b>?")

# Between letters and digits; a term matches only as a whole word, never inside a longer one
EDGE_BEFORE, EDGE_AFTER = r"(?<![\w])", r"(?![\w])"
# Spoken and written forms differ ("gpu box", "gpu-box", "gpu_box"), so separators in terms match any of these
SEPARATOR = r"[-_\s]*"

# Longest first, so home.arpa isn't cut short at home
LOCAL_SUFFIXES = r"home\.arpa|ts\.net|localdomain|intranet|internal|local|home|lan"


@dataclass(frozen=True)
class Pattern:
    type: str
    regex: re.Pattern[str]
    group: str | None = None  # replace only this named group, not the whole match
    secret: bool = False  # also check the match looks random enough to be a secret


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
    Pattern("token", re.compile(r"\beyJ[\w-]+\.eyJ[\w-]+\.[\w-]+")),
    # The value after a word like password or token, however short
    Pattern("secret", re.compile(r"\b(?:password|passwd|pwd|passphrase|secret|token|api[_-]?key|access[_-]?key|auth)"
                                 r"[\"']?\s*[:=]\s*[\"']?(?P<value>[^\s\"',;]{4,})", re.IGNORECASE), group="value"),
    # Long random-looking strings: API keys, device ids, UUIDs, hashes
    Pattern("secret", re.compile(r"(?<![\w+/=-])[A-Za-z0-9+/=_-]{24,}(?![\w+/=-])"), secret=True)
]


def same(text: str) -> str:
    """The form two spellings of one name share: case and separators don't matter."""
    return re.sub(r"[-_\s]+", "", text.casefold())


class GatewayError(Exception):
    """Redaction couldn't be done safely, so nothing may be sent."""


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


@dataclass(frozen=True)
class Terms:
    identifiers: dict[str, list[str]] = field(default_factory=lambda: {})
    architecture: list[str] = field(default_factory=lambda: [])
    ignore: frozenset[str] = frozenset()
    learned: int = 0  # how many of the identifiers came from Home Assistant


def term_regex(term: str) -> re.Pattern[str]:
    words = [re.escape(w) for w in re.split(r"[-_\s]+", term.strip()) if w]
    return re.compile(EDGE_BEFORE + SEPARATOR.join(words) + EDGE_AFTER, re.IGNORECASE)


def mapping(value: object, message: str) -> dict[object, object]:
    if not isinstance(value, dict):
        raise GatewayError(message)
    return cast("dict[object, object]", value)


def strings(value: object, where: str) -> list[str]:
    if value is None:
        return []
    items = cast("list[object]", value) if isinstance(value, list) else None
    if items is None or not all(isinstance(v, str) for v in items):
        raise GatewayError(f"{where} must be a list of strings")
    return [v.strip() for v in cast("list[str]", items) if v.strip()]


def read_terms(path: str) -> Terms:
    try:
        with open(path, encoding="utf-8") as f:
            loaded: object = yaml.safe_load(f) or {}
    except FileNotFoundError:
        raise GatewayError(f"{path} doesn't exist; copy config/terms.example.yaml there and fill it in") from None
    except (OSError, yaml.YAMLError) as err:
        raise GatewayError(f"cannot read {path}: {err}") from None
    
    data = mapping(loaded, f"{path} must be a mapping with {', '.join(SECTIONS)}")
    unknown = [str(k) for k in data if k not in SECTIONS]

    if unknown:
        raise GatewayError(f"{path} has unknown sections: {', '.join(sorted(unknown))}")
    raw = mapping(data.get("identifiers") or {}, "identifiers must map each type (host, person, room...) to a list of names")
    identifiers: dict[str, list[str]] = {}

    for kind, names in raw.items():
        if not isinstance(kind, str) or not TYPE_NAME.fullmatch(kind):
            raise GatewayError(f"identifier type {kind!r} must be lowercase letters, digits and _")
        identifiers[kind] = strings(names, f"identifiers.{kind}")
    return Terms(identifiers, strings(data.get("architecture"), "architecture"),
                 frozenset(same(t) for t in strings(data.get("ignore"), "ignore")))


def read_learned(path: str) -> dict[str, list[str]]:
    """The names learned from Home Assistant (see homeassistant.py), or none if nothing was learned yet."""
    try:
        with open(path, encoding="utf-8") as f:
            loaded: object = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as err:
        raise GatewayError(f"cannot read {path}: {err}") from None
    data = mapping(loaded, f"{path} must be a mapping with 'identifiers'")
    raw = mapping(data.get("identifiers"), f"{path} must have an 'identifiers' mapping")
    learned: dict[str, list[str]] = {}
    for kind, names in raw.items():
        if not isinstance(kind, str) or not TYPE_NAME.fullmatch(kind):
            raise GatewayError(f"{path}: identifier type {kind!r} must be lowercase letters, digits and _")
        learned[kind] = strings(names, f"{path}: identifiers.{kind}")
    return learned


def merge(terms: Terms, learned: dict[str, list[str]]) -> Terms:
    """Add learned names to the term list's identifiers, skipping names it already has."""
    identifiers = {kind: list(names) for kind, names in terms.identifiers.items()}
    have = {same(name) for names in identifiers.values() for name in names}
    added = 0
    for kind, names in learned.items():
        for name in names:
            if same(name) not in have:
                have.add(same(name))
                identifiers.setdefault(kind, []).append(name)
                added += 1
    return Terms(identifiers, terms.architecture, terms.ignore, added)


@dataclass(frozen=True)
class Redacted:
    """The result of redaction. Only `text` may leave the machine; the rest is for local use."""
    text: str
    replaced: dict[str, str]  # placeholder -> the original text it stands for
    architecture: list[str]  # architecture terms still in `text`, which hold the job

    def counts(self) -> dict[str, int]:
        """How many of each placeholder type were used, safe to log."""
        return dict(Counter(p[1:-1].rsplit("-", 1)[0].lower() for p in self.replaced))


@dataclass(order=True, frozen=True)
class Match:
    start: int
    end: int
    type: str


class Gateway:
    """Reads the term list from `directory`/terms.yaml, and names learned from Home Assistant from
    `directory`/learned.json, whenever either changes. Keeps the placeholder map in
    `directory`/placeholders.json. All three hold real names, so they never leave the machine."""

    def __init__(self, directory: str):
        self.terms_path = os.path.join(directory, "terms.yaml")
        self.learned_path = os.path.join(directory, "learned.json")
        self.map_path = os.path.join(directory, "placeholders.json")
        self.loaded: tuple[float | None, float | None] | None = None
        self.terms = Terms()
        self.regexes: list[tuple[str, re.Pattern[str]]] = []
        self.architecture: list[tuple[str, re.Pattern[str]]] = []
        self.placeholders: dict[str, str] = {}  # placeholder -> original
        self.known: dict[tuple[str, str], str] = {}  # (type, same(original)) -> placeholder
        self.load_map()

    def load(self) -> None:
        """Read terms.yaml and learned.json again if either changed. Raises GatewayError if terms.yaml
        is missing, or either can't be read."""
        def mtime(path: str) -> float | None:
            try:
                return os.stat(path).st_mtime
            except OSError:
                return None
        stamps = mtime(self.terms_path), mtime(self.learned_path)
        if stamps[0] is not None and stamps == self.loaded:
            return

        terms = merge(read_terms(self.terms_path), read_learned(self.learned_path))
        self.terms = terms

        # Longest first, so the longer of two overlapping terms of different types wins ties
        self.regexes = sorted(((kind, term_regex(name)) for kind, names in terms.identifiers.items() for name in names),
                              key=lambda pair: -len(pair[1].pattern))
        self.architecture = [(name, term_regex(name)) for name in terms.architecture]
        self.loaded = stamps
        count = sum(len(names) for names in terms.identifiers.values())
        log.info("loaded %d identifier(s) (%d learned from Home Assistant), %d architecture term(s) and %d ignored word(s)",
                 count, terms.learned, len(terms.architecture), len(terms.ignore),
                 extra={"event": "terms", "identifiers": count, "learned": terms.learned,
                        "architecture": len(terms.architecture), "ignore": len(terms.ignore)})

    def load_map(self) -> None:
        try:
            with open(self.map_path, encoding="utf-8") as f:
                loaded: object = json.load(f)
        except FileNotFoundError:
            return
        except (OSError, ValueError) as err:
            raise GatewayError(f"cannot read {self.map_path}: {err}") from None
        
        data = mapping(loaded, f"{self.map_path} must map placeholders like HOST-1 to names")
        placeholders: dict[str, str] = {}

        for key, value in data.items():
            if not isinstance(key, str) or not isinstance(value, str) or not PLACEHOLDER.fullmatch(f"<{key}>"):
                raise GatewayError(f"{self.map_path} must map placeholders like HOST-1 to names")
            placeholders[f"<{key}>"] = value
        self.placeholders = placeholders
        self.known = {(p[1:-1].rsplit("-", 1)[0], same(v)): p for p, v in placeholders.items()}

    def save_map(self) -> None:
        """Write the map atomically, so a crash can't leave a half-written one."""
        os.makedirs(os.path.dirname(self.map_path), exist_ok=True)
        temp = self.map_path + ".tmp"
        try:
            with open(temp, "w", encoding="utf-8") as f:
                json.dump({p[1:-1]: v for p, v in self.placeholders.items()}, f, indent=2, ensure_ascii=False)
            os.replace(temp, self.map_path)
        except OSError as err:
            raise GatewayError(f"cannot save {self.map_path}: {err}") from None

    def matches(self, text: str) -> Iterator[Match]:
        for kind, regex in self.regexes:
            for m in regex.finditer(text):
                yield Match(m.start(), m.end(), kind.upper())

        for pattern in PATTERNS:
            for m in pattern.regex.finditer(text):
                start, end = m.span(pattern.group) if pattern.group else m.span()
                if pattern.secret and not looks_random(m.group()):
                    continue
                yield Match(start, end, pattern.type.upper())

    def choose(self, text: str) -> list[Match]:
        """Pick non-overlapping matches, longest first; placeholders and ignored words are left alone."""
        taken = [m.span() for m in PLACEHOLDER.finditer(text) if f"<{m.group(1)}>" in self.placeholders]
        chosen: list[Match] = []
        for m in sorted(self.matches(text), key=lambda m: (-(m.end - m.start), m.start)):
            if same(text[m.start:m.end]) in self.terms.ignore:
                continue
            if any(m.start < end and start < m.end for start, end in taken):
                continue
            taken.append((m.start, m.end))
            chosen.append(m)
        return sorted(chosen)

    def placeholder(self, kind: str, original: str, new: dict[str, str]) -> str:
        key = (kind, same(original))
        if key not in self.known:
            used = sum(1 for p in self.placeholders if p[1:-1].rsplit("-", 1)[0] == kind)
            p = f"<{kind}-{used + 1}>"
            self.known[key] = p
            self.placeholders[p] = original
            new[p] = original
        return self.known[key]

    def redact(self, text: str, save: bool = True) -> Redacted:
        """Replace identifiers with placeholders and report architecture terms left in the result.

        With save=False (a dry run) new placeholders are numbered but forgotten afterwards. Raises
        GatewayError when it can't be done safely; the caller must then send nothing."""
        snapshot = dict(self.placeholders), dict(self.known)
        try:
            self.load()
            new: dict[str, str] = {}
            parts: list[str] = []
            replaced: dict[str, str] = {}
            last = 0

            for m in self.choose(text):
                original = text[m.start:m.end]
                p = self.placeholder(m.type, original, new)
                replaced[p] = self.placeholders[p]
                parts += [text[last:m.start], p]
                last = m.end

            parts.append(text[last:])
            out = "".join(parts)

            if new and save:
                self.save_map()
            elif new:
                self.placeholders, self.known = snapshot
            found = [name for name, regex in self.architecture if regex.search(out)]
            result = Redacted(out, replaced, found)
            
            if save:
                # Counts only: the names themselves never go in the log
                counts = result.counts()
                log.info("replaced %d identifier(s)%s, %d new; %d architecture term(s) left",
                         len(replaced), f" ({', '.join(f'{n} {k}' for k, n in sorted(counts.items()))})" if counts else "",
                         len(new), len(found), extra={"event": "redacted", "replaced": len(replaced), "new": len(new),
                                                      "types": counts, "architecture": len(found)})
            return result
        except Exception as err:
            # Forget placeholders that weren't saved. Any bug here must block sending, not let text through
            self.placeholders, self.known = snapshot
            if isinstance(err, GatewayError):
                raise
            raise GatewayError(f"redaction failed: {type(err).__name__}: {err}") from err

    def restore(self, text: str) -> str:
        """Put the real names back for placeholders this gateway made, with or without the brackets."""
        def back(m: re.Match[str]) -> str:
            return self.placeholders.get(f"<{m.group(1)}>", m.group())
        return PLACEHOLDER.sub(back, text)