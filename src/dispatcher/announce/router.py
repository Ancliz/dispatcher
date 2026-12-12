"""Router: chooses where each message is said, from data/targets.yaml. A sink is chosen when there is
something to say, in this order:

1. a manual override, set by voice through an input_select ("send updates to the lounge"), unless
   it's "Follow me"
2. the area of the satellite last spoken to, through that area's preferred sink, or the satellite
   itself if the area has none
3. the default sink

During quiet hours anything that would make a sound goes to the quiet sink instead, usually a plain
phone notification.
"""

import logging, os, re
from dataclasses import dataclass
from datetime import time

import yaml

from dispatcher.announce.targets import Sink, Targets, TargetsError, parse
from dispatcher.privacy import same

log = logging.getLogger("dispatcher.announce")

FOLLOW_ME = "Follow me"


@dataclass(frozen=True)
class Choice:
    """The sink chosen, and why: override, area, satellite, default or quiet; asked, for a sink asked
    for by name; or fallback, when the one chosen first couldn't say it."""
    sink: Sink
    reason: str


class Router:
    """Reads `path` (targets.yaml) again whenever it changes, and chooses sinks from it."""

    def __init__(self, path: str):
        self.path = path
        self.loaded: float | None = None
        self.targets = Targets()
        self.error: str | None = None

    def load(self) -> bool:
        """Read targets.yaml if it changed. Returns True if it was read again. Raises TargetsError if
        it's missing or wrong; the last good version isn't used, so a mistake is noticed."""
        try:
            stamp = os.stat(self.path).st_mtime
        except OSError:
            self.loaded = None
            raise self.fail(f"{self.path} doesn't exist; copy config/targets.example.yaml there and fill it in") from None
        if stamp == self.loaded:
            return False
        try:
            with open(self.path, encoding="utf-8") as f:
                loaded: object = yaml.safe_load(f)
            targets = parse(loaded)
        except (OSError, yaml.YAMLError) as err:
            raise self.fail(f"cannot read {self.path}: {err}") from None
        except TargetsError as err:
            raise self.fail(f"{self.path}: {err}") from None
        self.targets, self.loaded, self.error = targets, stamp, None
        log.info("loaded %d sink(s) and %d area(s); the default is %s%s", len(targets.sinks), len(targets.areas),
                 targets.default, f", quiet hours {targets.quiet.start:%H:%M}-{targets.quiet.end:%H:%M}" if targets.quiet else "",
                 extra={"event": "targets", "sinks": len(targets.sinks), "areas": len(targets.areas),
                        "quiet": targets.quiet is not None})
        return True

    def fail(self, reason: str) -> TargetsError:
        """Log a new problem once, not on every announcement."""
        if reason != self.error:
            log.error("can't announce anything: %s", reason, extra={"event": "targets_error", "reason": reason})
        self.error = reason
        return TargetsError(reason)

    def find(self, name: str) -> Sink | None:
        """The sink a spoken or chosen target means: a sink's name or alias, or an area (its preferred
        sink, or else the first sink in it). Case and separators don't matter."""
        targets = self.targets
        sink = targets.named(name)
        if sink is not None:
            return sink
        key = same(name)
        for area, sink_name in targets.areas.items():
            if same(area) == key:
                return targets.sink(sink_name)
        return next((s for s in targets.sinks if s.area and same(s.area) == key), None)

    def option(self, name: str) -> str | None:
        """The override option a spoken target means: Follow me, a sink's name (also for its aliases)
        or an area, spelled as options() lists it. A leading "the" is ignored if nothing matches with
        it ("the lounge"). None if it's none of these."""
        for spoken in dict.fromkeys([name, re.sub(r"^\s*the\s+", "", name, flags=re.IGNORECASE)]):
            sink = self.targets.named(spoken)
            if sink is not None:
                return sink.name
            found = next((option for option in self.options() if same(option) == same(spoken)), None)
            if found:
                return found
        return None

    def resolve(self, override: str | None, satellite: str | None, now: time) -> Choice:
        """Choose a sink, in the order the module describes. `override` is the input_select's option
        (or None), `satellite` the entity id of the satellite last spoken to (or None)."""
        targets = self.targets
        choice: Choice | None = None
        if override and same(override) != same(FOLLOW_ME):
            sink = self.find(override)
            if sink is None:
                log.warning("the override %r isn't a sink or area in targets.yaml, so it's ignored", override,
                            extra={"event": "unknown_override"})
            else:
                choice = Choice(sink, "override")
        if choice is None and satellite:
            spoken = targets.for_entity(satellite)
            if spoken is None:
                log.debug("satellite %s isn't in targets.yaml, so its area isn't known", satellite)
            elif spoken.area and spoken.area in targets.areas:
                choice = Choice(targets.sink(targets.areas[spoken.area]), "area")
            else:
                choice = Choice(spoken, "satellite")
        if choice is None:
            choice = Choice(targets.sink(targets.default), "default")
        if targets.quiet and targets.quiet.active(now) and not choice.sink.silent:
            choice = Choice(targets.sink(targets.quiet.sink), "quiet")
        return choice

    def fallback(self, failed: Choice, satellite: str | None, now: time) -> Choice | None:
        """Where to try when `failed` couldn't be said: the satellite last spoken to, then the default,
        whichever is another sink first. None if there's no other, and never anything audible during
        quiet hours, so a fallback can't make a sound they would have kept quiet."""
        targets = self.targets
        quiet = targets.quiet is not None and targets.quiet.active(now)
        for sink in [targets.for_entity(satellite), targets.sink(targets.default)]:
            if sink is not None and sink.name != failed.sink.name and not (quiet and not sink.silent):
                return Choice(sink, "fallback")
        return None

    def options(self) -> list[str]:
        """The override's options: Follow me, then every sink and area, each once."""
        targets = self.targets
        seen: set[str] = set()
        result: list[str] = []
        for option in [FOLLOW_ME, *(s.name for s in targets.sinks), *targets.areas,
                       *(s.area for s in targets.sinks if s.area)]:
            if same(option) not in seen:
                seen.add(same(option))
                result.append(option)
        return result