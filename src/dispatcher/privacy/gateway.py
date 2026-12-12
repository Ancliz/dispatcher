"""PrivacyGateway: replaces identifiers with placeholders, and puts the real names back in answers."""

import logging, os, re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass

from dispatcher.privacy import PrivacyGatewayError, same
from dispatcher.privacy.files import Terms, merge, read_learned, read_placeholders, read_terms, save_placeholders
from dispatcher.privacy.patterns import ALWAYS, PATTERNS, PLACEHOLDER, looks_random, placeholder_type, term_regex

log = logging.getLogger("dispatcher.privacy.gateway")

# Joins the texts redact_parts() redacts together. It can't be in them, and no pattern matches it
PARTS = "\n\x00\n"


@dataclass(frozen=True)
class Redacted:
    """The result of redaction. Only `text` may leave the machine; the rest is for local use."""
    text: str
    replaced: dict[str, str]  # placeholder -> the original text it stands for
    architecture: list[str]  # architecture terms still in `text`, which hold the job

    def counts(self) -> dict[str, int]:
        """How many of each placeholder type were used, safe to log."""
        return dict(Counter(placeholder_type(p).lower() for p in self.replaced))


@dataclass(order=True, frozen=True)
class Match:
    start: int
    end: int
    type: str


class PrivacyGateway:
    """Reads the term list from `directory`/terms.yaml, and names learned from Home Assistant from
    `directory`/learned.json, whenever either changes. Keeps the placeholder map in
    `directory`/placeholders.json."""

    def __init__(self, directory: str):
        self.terms_path = os.path.join(directory, "terms.yaml")
        self.learned_path = os.path.join(directory, "learned.json")
        self.map_path = os.path.join(directory, "placeholders.json")
        self.loaded: tuple[float | None, float | None] | None = None
        self.terms = Terms()
        self.regexes: list[tuple[str, re.Pattern[str]]] = []
        self.architecture: list[tuple[str, re.Pattern[str]]] = []
        self.placeholders: dict[str, str] = read_placeholders(self.map_path)  # placeholder -> original
        self.known: dict[tuple[str, str], str] = {  # (type, same(original)) -> placeholder
            (placeholder_type(p), same(v)): p for p, v in self.placeholders.items()}

    def load(self) -> None:
        """Read terms.yaml and learned.json again if either changed. Raises PrivacyGatewayError if terms.yaml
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

    def matches(self, text: str, names: bool) -> Iterator[Match]:
        """Every identifier in `text`, overlapping; with names=False, only secrets and personal details."""
        if names:
            for kind, regex in self.regexes:
                for m in regex.finditer(text):
                    yield Match(m.start(), m.end(), kind.upper())

        for pattern in PATTERNS:
            if not names and pattern.type not in ALWAYS:
                continue
            for m in pattern.regex.finditer(text):
                start, end = m.span(pattern.group) if pattern.group else m.span()
                if pattern.random and not looks_random(m.group()):
                    continue
                yield Match(start, end, pattern.type.upper())

    def choose(self, text: str, names: bool) -> list[Match]:
        """Pick non-overlapping matches, longest first; placeholders and ignored words are left alone."""
        taken = [m.span() for m in PLACEHOLDER.finditer(text) if f"<{m.group(1)}>" in self.placeholders]
        chosen: list[Match] = []
        for m in sorted(self.matches(text, names), key=lambda m: (-(m.end - m.start), m.start)):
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
            used = sum(1 for p in self.placeholders if placeholder_type(p) == kind)
            p = f"<{kind}-{used + 1}>"
            self.known[key] = p
            self.placeholders[p] = original
            new[p] = original
        return self.known[key]

    def redact(self, text: str, save: bool = True, names: bool = True) -> Redacted:
        """Replace identifiers with placeholders and report architecture terms left in the result.

        With names=False (secrets only) only secrets (tokens, passwords, keys, long random strings) and
        personal details (emails, phone numbers, postal addresses, coordinates) are replaced. Names,
        network addresses and architecture go through as they are, and none is reported. It's a
        safety net: neither should be in a request in the first place. With
        save=False (a dry run) new placeholders are numbered but forgotten afterwards. Raises
        PrivacyGatewayError when it can't be done safely; the caller must then send nothing."""
        snapshot = dict(self.placeholders), dict(self.known)
        try:
            self.load()
            new: dict[str, str] = {}
            parts: list[str] = []
            replaced: dict[str, str] = {}
            last = 0

            for m in self.choose(text, names):
                original = text[m.start:m.end]
                p = self.placeholder(m.type, original, new)
                replaced[p] = self.placeholders[p]
                parts += [text[last:m.start], p]
                last = m.end

            parts.append(text[last:])
            out = "".join(parts)

            if new and save:
                save_placeholders(self.map_path, self.placeholders)
            elif new:
                self.placeholders, self.known = snapshot
            found = [name for name, regex in self.architecture if regex.search(out)] if names else []
            result = Redacted(out, replaced, found)

            if save:
                # Counts only: the names themselves never go in the log
                counts = result.counts()
                mode = "full" if names else "secrets"
                log.info("replaced %d identifier(s)%s, %d new; %d architecture term(s) left (%s)",
                         len(replaced), f" ({', '.join(f'{n} {k}' for k, n in sorted(counts.items()))})" if counts else "",
                         len(new), len(found), mode, extra={"event": "redacted", "mode": mode, "replaced": len(replaced),
                                                            "new": len(new), "types": counts, "architecture": len(found)})
            return result
        except Exception as err:
            # Forget placeholders that weren't saved. Any bug here must block sending, not let text through
            self.placeholders, self.known = snapshot
            if isinstance(err, PrivacyGatewayError):
                raise
            raise PrivacyGatewayError(f"redaction failed: {type(err).__name__}: {err}") from err

    def redact_parts(self, *parts: str, names: bool = True) -> tuple[list[str], Redacted]:
        """Redact several texts in one pass, so they're one redaction in the log. NULs are taken out of
        each first, so none can hold the separator."""
        out = self.redact(PARTS.join(part.replace("\x00", "") for part in parts), names=names)
        return out.text.split(PARTS), out

    def restore(self, text: str) -> str:
        """Put the real names back for placeholders this gateway made, with or without the brackets."""
        def back(m: re.Match[str]) -> str:
            return self.placeholders.get(f"<{m.group(1)}>", m.group())
        return PLACEHOLDER.sub(back, text)