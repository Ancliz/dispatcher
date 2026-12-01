"""Learns the home's names from Home Assistant, so the gateway can replace them.

Reads the area, floor, device and entity registries, the states (for friendly names, people and
zones) and the config (for the home's name) over Home Assistant's websocket API. The names are kept
in learned.json beside terms.yaml; terms.yaml itself is never changed.
"""

import json, logging, os, re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import cast

import aiohttp

from gateway import same

log = logging.getLogger("dispatcher.ha")

# Names shorter than this, once case and separators are ignored, match too much to be useful
MIN_LENGTH = 3

Json = dict[str, object]


class HomeAssistantError(Exception):
    pass


@dataclass
class Snapshot:
    """What Home Assistant returned, as plain JSON."""
    areas: list[Json] = field(default_factory=lambda: [])
    floors: list[Json] = field(default_factory=lambda: [])
    devices: list[Json] = field(default_factory=lambda: [])
    entities: list[Json] = field(default_factory=lambda: [])
    states: list[Json] = field(default_factory=lambda: [])
    config: Json = field(default_factory=lambda: {})


def websocket_url(url: str) -> str:
    base = url.rstrip("/")
    base = re.sub(r"^http", "ws", base, flags=re.IGNORECASE)
    return base if base.endswith("/api/websocket") else base + "/api/websocket"


def objects(value: object) -> list[Json]:
    if not isinstance(value, list):
        raise HomeAssistantError("expected a list from Home Assistant")
    return [cast(Json, v) for v in cast(list[object], value) if isinstance(v, dict)]


async def fetch(url: str, token: str, timeout: float = 30) -> Snapshot:
    """Read everything names come from. Raises HomeAssistantError if any of it can't be read."""
    commands = {"areas": "config/area_registry/list", "floors": "config/floor_registry/list",
                "devices": "config/device_registry/list", "entities": "config/entity_registry/list",
                "states": "get_states", "config": "get_config"}
    results: dict[str, object] = {}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
            # The registries of a large home can be several megabytes
            async with session.ws_connect(websocket_url(url), max_msg_size=64 * 1024 * 1024) as ws:
                hello: Json = await ws.receive_json()
                if hello.get("type") != "auth_required":
                    raise HomeAssistantError(f"unexpected greeting {hello.get('type')!r}")
                await ws.send_json({"type": "auth", "access_token": token})
                auth: Json = await ws.receive_json()
                if auth.get("type") != "auth_ok":
                    raise HomeAssistantError("the token was refused" if auth.get("type") == "auth_invalid"
                                             else f"unexpected answer to auth: {auth.get('type')!r}")
                ids = {n: name for n, name in enumerate(commands, start=1)}
                for n, name in ids.items():
                    await ws.send_json({"id": n, "type": commands[name]})
                while len(results) < len(ids):
                    message: Json = await ws.receive_json()
                    n = message.get("id")
                    if message.get("type") != "result" or not isinstance(n, int) or n not in ids:
                        continue
                    name = ids[n]
                    if not message.get("success"):
                        error = cast(Json, message.get("error") or {})
                        # Floors are new in Home Assistant 2024.4; older versions don't have them
                        if name == "floors" and error.get("code") == "unknown_command":
                            results[name] = []
                            continue
                        raise HomeAssistantError(f"{commands[name]} failed: {error.get('message', 'no reason given')}")
                    results[name] = message.get("result")
    except (aiohttp.ClientError, TimeoutError, ValueError, TypeError) as err:
        raise HomeAssistantError(f"cannot read from Home Assistant: {type(err).__name__}: {err}") from None
    config = results["config"]
    return Snapshot(objects(results["areas"]), objects(results["floors"]), objects(results["devices"]),
                    objects(results["entities"]), objects(results["states"]),
                    cast(Json, config) if isinstance(config, dict) else {})


def texts(*values: object) -> Iterable[str]:
    """The non-empty strings among values, and among any lists in them."""
    for value in values:
        if isinstance(value, str):
            if value.strip():
                yield value.strip()
        elif isinstance(value, list):
            yield from texts(*cast(list[object], value))


def useful(name: str) -> bool:
    """Long enough to be worth replacing, and more than a number."""
    key = same(name)
    return len(key) >= MIN_LENGTH and not re.fullmatch(r"[\d.,:]+", key)


def names(snapshot: Snapshot) -> dict[str, list[str]]:
    """The names to replace, by placeholder type. Each type is sorted and has no two spellings of one name."""
    found: dict[str, list[str]] = {"room": [], "floor": [], "device": [], "entity": [], "person": [], "place": []}
    for area in snapshot.areas:
        found["room"] += texts(area.get("name"), area.get("aliases"))
    for floor in snapshot.floors:
        found["floor"] += texts(floor.get("name"), floor.get("aliases"))
    for device in snapshot.devices:
        found["device"] += texts(device.get("name_by_user"), device.get("name"))
    for entity in snapshot.entities:
        # Names set by the user, and the id, which often carries a name: light.robin_lamp
        found["entity"] += texts(entity.get("name"), entity.get("aliases"), entity.get("entity_id"))
    for state in snapshot.states:
        entity_id = state.get("entity_id")
        attributes = cast(Json, state.get("attributes") or {})
        name = attributes.get("friendly_name")
        if not isinstance(entity_id, str):
            continue
        domain = entity_id.split(".", 1)[0]
        kind = {"person": "person", "zone": "place"}.get(domain, "entity")
        found[kind] += texts(name)
        if kind == "entity":
            found[kind] += texts(entity_id)
    found["place"] += texts(snapshot.config.get("location_name"))
    result: dict[str, list[str]] = {}
    for kind, values in found.items():
        unique: dict[str, str] = {}
        for value in values:
            if useful(value):
                unique.setdefault(same(value), value)
        result[kind] = sorted(unique.values(), key=str.casefold)
    return result


def save_learned(path: str, identifiers: dict[str, list[str]]) -> None:
    """Write atomically, so the gateway never reads a half-written file."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp = path + ".tmp"
    with open(temp, "w", encoding="utf-8") as f:
        json.dump({"learned": datetime.now().astimezone().isoformat(timespec="seconds"),
                   "identifiers": identifiers}, f, indent=2, ensure_ascii=False)
    os.replace(temp, path)


def changes(old: dict[str, list[str]], new: dict[str, list[str]]) -> tuple[int, int]:
    """How many names were added and removed, across all types."""
    def flat(found: dict[str, list[str]]) -> set[tuple[str, str]]:
        return {(kind, same(name)) for kind, names in found.items() for name in names}
    return len(flat(new) - flat(old)), len(flat(old) - flat(new))


def union(old: dict[str, list[str]], new: dict[str, list[str]]) -> dict[str, list[str]]:
    """Old and new names together. Names are never dropped: Home Assistant can briefly report less
    than it has (while starting, say), and a forgotten name would then leak. Keeping a stale one
    only means replacing a little more than needed."""
    result: dict[str, list[str]] = {}
    for kind in sorted(set(old) | set(new)):
        unique: dict[str, str] = {}
        for name in new.get(kind, []) + old.get(kind, []):
            unique.setdefault(same(name), name)
        result[kind] = sorted(unique.values(), key=str.casefold)
    return result


def single_words(found: dict[str, list[str]]) -> list[str]:
    """Names of one word, apart from entity ids: the likeliest to be generic ("Kitchen", "Lamp"), so
    worth a look for the ignore list."""
    return sorted({name for names in found.values() for name in names
                   if not re.search(r"[-_\s.]", name)}, key=str.casefold)