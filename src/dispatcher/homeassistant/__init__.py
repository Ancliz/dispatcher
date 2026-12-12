"""Home Assistant's API, and the home's names read through it.

    client.py   Client: calls services and reads states over the REST API, and follows events over
                the websocket
    names.py    the names of the home's areas, floors, devices, entities, people and places, so the
                gateway can replace them
"""

# A JSON object, as Home Assistant sends it
Json = dict[str, object]


class HomeAssistantError(Exception):
    pass