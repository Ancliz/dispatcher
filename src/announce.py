"""Chooses where spoken output goes, and how to send it there.

Every spoken answer goes through here. Sinks (any speaker in the house, or a phone) and areas are
listed in data/targets.yaml. A sink is chosen when there is something to say, in this order:

1. a manual override, set by voice through an input_select ("send updates to the lounge"), unless
   it's "Follow me"
2. the area of the satellite last spoken to, through that area's preferred sink, or the satellite
   itself if the area has none
3. the default sink

During quiet hours anything that would make a sound goes to the quiet sink instead, usually a plain
phone notification.
"""

import logging, os, re
from dataclasses import dataclass, field
from datetime import time
from typing import cast
from urllib.parse import quote

import yaml

from gateway import same

log = logging.getLogger("dispatcher.announce")

FOLLOW_ME = "Follow me"

# What each kind of sink is, and the domain its entity must be in
KINDS = {"satellite": "assist_satellite", "media_player": "media_player", "phone": "notify", "notify": "notify"}

SECTIONS = ("tts", "sinks", "areas", "default", "quiet_hours")


class TargetsError(Exception):
    """targets.yaml is missing or wrong, so nothing can be announced."""


@dataclass(frozen=True)
class Sink:
    """Somewhere to send spoken output.

    `kind` is one of:
    - satellite: a voice satellite, through assist_satellite.announce
    - media_player: a speaker, through tts.speak, or media_player.play_media with announce (which
      ducks and resumes what's playing) if `announce` is set
    - phone: a companion-app notification that the phone reads aloud (Android only)
    - notify: a plain notification, silent apart from the phone's own sound; for quiet hours
    """
    name: str
    kind: str
    entity: str
    area: str | None = None
    aliases: tuple[str, ...] = ()
    tts: str | None = None
    announce: bool = False

    @property
    def silent(self) -> bool:
        return self.kind == "notify"


@dataclass(frozen=True)
class Quiet:
    start: time
    end: time
    sink: str

    def active(self, now: time) -> bool:
        if self.start <= self.end:
            return self.start <= now < self.end
        return now >= self.start or now < self.end  # across midnight


@dataclass(frozen=True)
class Targets:
    sinks: list[Sink] = field(default_factory=lambda: [])
    areas: dict[str, str] = field(default_factory=lambda: {})  # area -> preferred sink name
    default: str = ""
    tts: str = "tts.chatterbox"
    quiet: Quiet | None = None

    def sink(self, name: str) -> Sink:
        """The sink with exactly this name, which parse() has made sure exists."""
        return next(s for s in self.sinks if s.name == name)


@dataclass(frozen=True)
class Choice:
    """The sink chosen, and why: override, area, satellite, default or quiet (or asked, for an
    explicit sink)."""
    sink: Sink
    reason: str


def mapping(value: object, where: str) -> dict[str, object]:
    if not isinstance(value, dict) or not all(isinstance(k, str) for k in cast("dict[object, object]", value)):
        raise TargetsError(f"{where} must be a mapping")
    return cast("dict[str, object]", value)


def text(value: object, where: str, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value.strip():
        raise TargetsError(f"{where} must be a non-empty string")
    return value.strip()


def clock(value: object, where: str) -> time:
    # YAML reads an unquoted 22:00 as the number of minutes in base 60, so accept that too
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 24 * 60:
        return time(value // 60, value % 60)
    if isinstance(value, str):
        try:
            return time.fromisoformat(value.strip())
        except ValueError:
            pass
    raise TargetsError(f"{where} must be a time such as \"22:00\"")


def parse(loaded: object) -> Targets:
    """Check a loaded targets.yaml. Raises TargetsError for anything that would make routing guess."""
    data = mapping(loaded or {}, "targets.yaml")
    unknown = sorted(k for k in data if k not in SECTIONS)
    if unknown:
        raise TargetsError(f"targets.yaml has unknown sections: {', '.join(unknown)}")
    tts = text(data.get("tts", "tts.chatterbox"), "tts")
    assert tts is not None
    raw = data.get("sinks")
    if not isinstance(raw, list) or not raw:
        raise TargetsError("sinks must be a list with at least one sink")
    sinks: list[Sink] = []
    names: dict[str, str] = {}  # same(name or alias) -> sink name, so voice targets can't clash
    for n, item in enumerate(cast("list[object]", raw), start=1):
        entry = mapping(item, f"sink {n}")
        name = text(entry.get("name"), f"sink {n}: name")
        assert name is not None
        where = f"sink {name!r}"
        known = ("name", "kind", "entity", "area", "aliases", "tts", "announce")
        extra = sorted(k for k in entry if k not in known)
        if extra:
            raise TargetsError(f"{where} has unknown keys: {', '.join(extra)}")
        kind = entry.get("kind")
        if kind not in KINDS:
            raise TargetsError(f"{where}: kind must be one of {', '.join(KINDS)}")
        kind = cast(str, kind)
        entity = text(entry.get("entity"), f"{where}: entity")
        assert entity is not None
        if not entity.startswith(KINDS[kind] + ".") or len(entity) <= len(KINDS[kind]) + 1:
            raise TargetsError(f"{where}: a {kind} sink's entity must be {KINDS[kind]}.something")
        aliases_raw: object = entry.get("aliases") or []
        if not isinstance(aliases_raw, list):
            raise TargetsError(f"{where}: aliases must be a list")
        aliases = tuple(a for a in (text(a, f"{where}: aliases") for a in cast("list[object]", aliases_raw)) if a)
        announce = entry.get("announce", False)
        if not isinstance(announce, bool):
            raise TargetsError(f"{where}: announce must be true or false")
        if announce and kind != "media_player":
            raise TargetsError(f"{where}: announce only applies to media_player sinks")
        for spelling in (name, *aliases):
            key = same(spelling)
            if key in names:
                raise TargetsError(f"{where}: {spelling!r} is already used by sink {names[key]!r}")
            names[key] = name
        sinks.append(Sink(name, kind, entity, text(entry.get("area"), f"{where}: area", optional=True), aliases,
                          text(entry.get("tts"), f"{where}: tts", optional=True), announce))
    areas: dict[str, str] = {}
    for area, sink in mapping(data.get("areas") or {}, "areas").items():
        sink_name = text(sink, f"areas: {area}")
        assert sink_name is not None
        if sink_name not in [s.name for s in sinks]:
            raise TargetsError(f"areas: {area} names {sink_name!r}, which isn't a sink")
        if same(area) in names:
            raise TargetsError(f"areas: {area!r} is also the name of sink {names[same(area)]!r}")
        areas[area] = sink_name
    for sink in sinks:
        if sink.area and same(sink.area) in names:
            raise TargetsError(f"sink {sink.name!r}: its area {sink.area!r} is also the name of sink {names[same(sink.area)]!r}")
    default = text(data.get("default"), "default")
    assert default is not None
    if default not in [s.name for s in sinks]:
        raise TargetsError(f"default names {default!r}, which isn't a sink")
    quiet = None
    if data.get("quiet_hours") is not None:
        q = mapping(data.get("quiet_hours"), "quiet_hours")
        quiet_sink = text(q.get("sink"), "quiet_hours: sink")
        assert quiet_sink is not None
        if quiet_sink not in [s.name for s in sinks]:
            raise TargetsError(f"quiet_hours: sink names {quiet_sink!r}, which isn't a sink")
        quiet = Quiet(clock(q.get("start"), "quiet_hours: start"), clock(q.get("end"), "quiet_hours: end"), quiet_sink)
    return Targets(sinks, areas, default, tts, quiet)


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
        key = same(name)
        targets = self.targets
        for sink in targets.sinks:
            if key in [same(n) for n in (sink.name, *sink.aliases)]:
                return sink
        for area, sink_name in targets.areas.items():
            if same(area) == key:
                return targets.sink(sink_name)
        return next((s for s in targets.sinks if s.area and same(s.area) == key), None)

    def option(self, name: str) -> str | None:
        """The override option a spoken target means: Follow me, a sink's name (also for its aliases)
        or an area, spelled as options() lists it. A leading "the" is ignored if nothing matches with
        it ("the lounge"). None if it's none of these."""
        for spoken in dict.fromkeys([name, re.sub(r"^\s*the\s+", "", name, flags=re.IGNORECASE)]):
            key = same(spoken)
            for sink in self.targets.sinks:
                if key in [same(n) for n in (sink.name, *sink.aliases)]:
                    return sink.name
            found = next((option for option in self.options() if same(option) == key), None)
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
            spoken = next((s for s in targets.sinks if s.entity == satellite), None)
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
        spoken = next((s for s in targets.sinks if s.entity == satellite), None) if satellite else None
        quiet = targets.quiet is not None and targets.quiet.active(now)
        for sink in [spoken, targets.sink(targets.default)]:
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


Call = tuple[str, str, dict[str, object]]


def call(sink: Sink, message: str, tts: str, title: str = "Claude", chime: bool = True) -> Call:
    """The Home Assistant service to call to say `message` on `sink`: (domain, service, data).
    `title` is used only by notify sinks, and `chime` only by satellites."""
    engine = sink.tts or tts
    if sink.kind == "satellite":
        data: dict[str, object] = {"entity_id": sink.entity, "message": message}
        if not chime:
            data["preannounce"] = False
        return "assist_satellite", "announce", data
    if sink.kind == "media_player" and sink.announce:
        return "media_player", "play_media", {
            "entity_id": sink.entity, "announce": True, "media_content_type": "music",
            "media_content_id": f"media-source://tts/{engine}?message={quote(message)}"
        }
    if sink.kind == "media_player":
        return "tts", "speak", {"entity_id": engine, "media_player_entity_id": sink.entity, "message": message}
    service = sink.entity.split(".", 1)[1]
    if sink.kind == "phone":
        # The Android companion app reads tts_text aloud when the message is exactly "TTS"
        return "notify", service, {"message": "TTS", "data": {"tts_text": message}}
    return "notify", service, {"title": title, "message": message}