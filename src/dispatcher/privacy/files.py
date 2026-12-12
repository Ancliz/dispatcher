"""The gateway's private files, in data/private. All three hold real names, so they never leave the
machine:

    terms.yaml         the term list: names to replace by type, architecture terms, and words to leave alone
    learned.json       names learned from Home Assistant, added to the term list's
    placeholders.json  each placeholder handed out, and the name it stands for
"""

import json, os, re
from dataclasses import dataclass, field
from datetime import datetime
from typing import cast

import yaml

from dispatcher.privacy import PrivacyGatewayError, same
from dispatcher.privacy.patterns import PLACEHOLDER

SECTIONS = ("identifiers", "architecture", "ignore")
TYPE_NAME = re.compile(r"[a-z][a-z0-9_]*")


@dataclass(frozen=True)
class Terms:
    identifiers: dict[str, list[str]] = field(default_factory=lambda: {})
    architecture: list[str] = field(default_factory=lambda: [])
    ignore: frozenset[str] = frozenset()
    learned: int = 0  # how many of the identifiers came from Home Assistant


def mapping(value: object, message: str) -> dict[object, object]:
    if not isinstance(value, dict):
        raise PrivacyGatewayError(message)
    return cast("dict[object, object]", value)


def strings(value: object, where: str) -> list[str]:
    if value is None:
        return []
    items = cast("list[object]", value) if isinstance(value, list) else None
    if items is None or not all(isinstance(v, str) for v in items):
        raise PrivacyGatewayError(f"{where} must be a list of strings")
    return [v.strip() for v in cast("list[str]", items) if v.strip()]


def by_type(raw: dict[object, object], where: str) -> dict[str, list[str]]:
    """Lists of names by identifier type, each checked. `where` starts any error."""
    found: dict[str, list[str]] = {}
    for kind, names in raw.items():
        if not isinstance(kind, str) or not TYPE_NAME.fullmatch(kind):
            raise PrivacyGatewayError(f"{where}identifier type {kind!r} must be lowercase letters, digits and _")
        found[kind] = strings(names, f"{where}identifiers.{kind}")
    return found


def read_json(path: str) -> object:
    """A JSON file's content. FileNotFoundError is passed on; any other problem is a PrivacyGatewayError."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        raise
    except (OSError, ValueError) as err:
        raise PrivacyGatewayError(f"cannot read {path}: {err}") from None


def write_json(path: str, data: object) -> None:
    """Write through a temporary file, so neither a crash nor a reader ever sees half of it."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp = path + ".tmp"
    with open(temp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(temp, path)


def read_terms(path: str) -> Terms:
    try:
        with open(path, encoding="utf-8") as f:
            loaded: object = yaml.safe_load(f) or {}
    except FileNotFoundError:
        raise PrivacyGatewayError(f"{path} doesn't exist; copy config/terms.example.yaml there and fill it in") from None
    except (OSError, yaml.YAMLError) as err:
        raise PrivacyGatewayError(f"cannot read {path}: {err}") from None
    data = mapping(loaded, f"{path} must be a mapping with {', '.join(SECTIONS)}")
    unknown = [str(k) for k in data if k not in SECTIONS]
    if unknown:
        raise PrivacyGatewayError(f"{path} has unknown sections: {', '.join(sorted(unknown))}")
    raw = mapping(data.get("identifiers") or {}, "identifiers must map each type (host, person, room...) to a list of names")
    return Terms(by_type(raw, ""), strings(data.get("architecture"), "architecture"),
                 frozenset(same(t) for t in strings(data.get("ignore"), "ignore")))


def read_learned(path: str) -> dict[str, list[str]]:
    """The names learned from Home Assistant, or none if nothing was learned yet."""
    try:
        loaded = read_json(path)
    except FileNotFoundError:
        return {}
    data = mapping(loaded, f"{path} must be a mapping with 'identifiers'")
    return by_type(mapping(data.get("identifiers"), f"{path} must have an 'identifiers' mapping"), f"{path}: ")


def save_learned(path: str, identifiers: dict[str, list[str]]) -> None:
    """Save the names learned from Home Assistant, and when. Raises OSError."""
    write_json(path, {"learned": datetime.now().astimezone().isoformat(timespec="seconds"), "identifiers": identifiers})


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


def read_placeholders(path: str) -> dict[str, str]:
    """Each placeholder handed out so far, with its brackets, and the name it stands for."""
    try:
        loaded = read_json(path)
    except FileNotFoundError:
        return {}
    placeholders: dict[str, str] = {}
    for key, value in mapping(loaded, f"{path} must map placeholders like HOST-1 to names").items():
        if not isinstance(key, str) or not isinstance(value, str) or not PLACEHOLDER.fullmatch(f"<{key}>"):
            raise PrivacyGatewayError(f"{path} must map placeholders like HOST-1 to names")
        placeholders[f"<{key}>"] = value
    return placeholders


def save_placeholders(path: str, placeholders: dict[str, str]) -> None:
    try:
        write_json(path, {p[1:-1]: v for p, v in placeholders.items()})
    except OSError as err:
        raise PrivacyGatewayError(f"cannot save {path}: {err}") from None