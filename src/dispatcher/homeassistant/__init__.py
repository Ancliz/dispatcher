"""Home Assistant's API, and the home's names read through it.

    client.py   Client: calls services and reads states over the REST API, and follows events over
                the websocket
    names.py    the names of the home's areas, floors, devices, entities, people and places, so the
                gateway can replace them
"""

from dataclasses import dataclass

# A JSON object, as Home Assistant sends it
Json = dict[str, object]


@dataclass(frozen=True)
class HAAccess:
    """Where Home Assistant is and the token for it, from HA_URL and HA_TOKEN. False unless both are set."""
    url: str = ""
    token: str = ""

    def __bool__(self) -> bool:
        return bool(self.url and self.token)


class HomeAssistantError(Exception):
    pass