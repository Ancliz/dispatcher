"""Client: calls services and reads states over the REST API, and follows events over the websocket."""

import logging, re
from collections.abc import Awaitable, Callable
from typing import cast

import aiohttp

from dispatcher.homeassistant import HomeAssistantError, Json

log = logging.getLogger("dispatcher.homeassistant")


def websocket_url(url: str) -> str:
    base = url.rstrip("/")
    base = re.sub(r"^http", "ws", base, flags=re.IGNORECASE)
    return base if base.endswith("/api/websocket") else base + "/api/websocket"


def http_url(url: str) -> str:
    """The base URL for the REST API, from HA_URL in any form websocket_url() accepts."""
    base = re.sub(r"/api/websocket$", "", url.rstrip("/"))
    return re.sub(r"^ws", "http", base, flags=re.IGNORECASE)


async def authenticate(ws: aiohttp.ClientWebSocketResponse, token: str) -> None:
    hello: Json = await ws.receive_json()
    if hello.get("type") != "auth_required":
        raise HomeAssistantError(f"unexpected greeting {hello.get('type')!r}")
    await ws.send_json({"type": "auth", "access_token": token})
    auth: Json = await ws.receive_json()
    if auth.get("type") != "auth_ok":
        raise HomeAssistantError("the token was refused" if auth.get("type") == "auth_invalid"
                                 else f"unexpected answer to auth: {auth.get('type')!r}")


class Client:
    """Make it inside the event loop; close() it when done."""

    def __init__(self, url: str, token: str, timeout: float = 120):
        self.base = http_url(url)
        self.url = url
        self.token = token
        # A satellite's announce call returns only when it has finished speaking, so this is generous
        self.session = aiohttp.ClientSession(headers={"Authorization": f"Bearer {token}"},
                                             timeout=aiohttp.ClientTimeout(total=timeout))

    async def close(self) -> None:
        await self.session.close()

    async def call(self, domain: str, service: str, data: Json) -> None:
        """Call a service. Raises HomeAssistantError if Home Assistant refuses it or can't be reached."""
        try:
            async with self.session.post(f"{self.base}/api/services/{domain}/{service}", json=data) as response:
                if response.status >= 400:
                    detail = (await response.text())[:200].strip()
                    raise HomeAssistantError(f"{domain}.{service} failed with HTTP {response.status}"
                                             + (f": {detail}" if detail else ""))
        except (aiohttp.ClientError, TimeoutError) as err:
            raise HomeAssistantError(f"cannot call {domain}.{service}: {type(err).__name__}: {err}") from None

    async def ask(self, satellite: str, question: str, answers: dict[str, list[str]]) -> str | None:
        """Have a satellite say `question` and listen for the answer (assist_satellite.ask_question).
        `answers` are the sentences for each answer's id. Returns the id of the one heard, or None if
        what was heard matched none, or nothing was. Raises HomeAssistantError as call() does."""
        data = {"entity_id": satellite, "question": question, "preannounce": False,
                "answers": [{"id": key, "sentences": sentences} for key, sentences in answers.items()]}
        try:
            async with self.session.post(f"{self.base}/api/services/assist_satellite/ask_question?return_response",
                                         json=data) as response:
                if response.status >= 400:
                    detail = (await response.text())[:200].strip()
                    raise HomeAssistantError("assist_satellite.ask_question failed with HTTP "
                                             f"{response.status}" + (f": {detail}" if detail else ""))
                body: object = await response.json()
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise HomeAssistantError(f"cannot call assist_satellite.ask_question: {type(err).__name__}: {err}") from None
        reply = cast(Json, body).get("service_response") if isinstance(body, dict) else None
        if isinstance(reply, dict) and satellite in reply:
            reply = cast(Json, reply)[satellite]  # as an entity service answers
        heard = cast(Json, reply).get("id") if isinstance(reply, dict) else None
        return heard if isinstance(heard, str) and heard in answers else None

    async def state(self, entity_id: str) -> str | None:
        """An entity's state, or None if it doesn't exist."""
        try:
            async with self.session.get(f"{self.base}/api/states/{entity_id}",
                                        timeout=aiohttp.ClientTimeout(total=10)) as response:
                if response.status == 404:
                    return None
                if response.status >= 400:
                    raise HomeAssistantError(f"reading {entity_id} failed with HTTP {response.status}")
                body: object = await response.json()
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise HomeAssistantError(f"cannot read {entity_id}: {type(err).__name__}: {err}") from None
        value = cast(Json, body).get("state") if isinstance(body, dict) else None
        return value if isinstance(value, str) else None

    async def watch(self, on_ready: Callable[[], Awaitable[None]], on_wake: Callable[[str], None],
                    watched: frozenset[str] = frozenset(), on_change: Callable[[str, str], None] | None = None) -> None:
        """Follow Home Assistant until the connection drops, then raise HomeAssistantError.

        `on_ready` is awaited once Home Assistant has finished starting (straight away if it already
        has), so services called from it exist. `on_wake` gets the entity id of each satellite that
        starts processing a command: any command, not only those for the dispatcher. `on_change` gets
        the entity id and new state of each entity in `watched`, and each satellite, whose state changes."""
        try:
            # The heartbeat notices a connection that died without closing
            async with self.session.ws_connect(websocket_url(self.url), heartbeat=30,
                                               max_msg_size=16 * 1024 * 1024) as ws:
                await authenticate(ws, self.token)
                await ws.send_json({"id": 1, "type": "subscribe_events", "event_type": "state_changed"})
                await ws.send_json({"id": 2, "type": "subscribe_events", "event_type": "homeassistant_started"})
                await ws.send_json({"id": 3, "type": "get_config"})
                async for message in ws:
                    if message.type != aiohttp.WSMsgType.TEXT:
                        break
                    data: object = message.json()
                    # Home Assistant may send several messages as one JSON list
                    for item in cast("list[object]", data) if isinstance(data, list) else [data]:
                        if isinstance(item, dict):
                            await self.handle(cast(Json, item), on_ready, on_wake, watched, on_change)
        except HomeAssistantError:
            raise
        except (aiohttp.ClientError, TimeoutError, ValueError, TypeError) as err:
            raise HomeAssistantError(f"lost Home Assistant: {type(err).__name__}: {err}") from None
        raise HomeAssistantError("Home Assistant closed the connection")

    async def handle(self, message: Json, on_ready: Callable[[], Awaitable[None]], on_wake: Callable[[str], None],
                     watched: frozenset[str], on_change: Callable[[str, str], None] | None) -> None:
        n, kind = message.get("id"), message.get("type")
        if kind == "result" and not message.get("success"):
            error = cast(Json, message.get("error") or {})
            raise HomeAssistantError(f"subscribing failed: {error.get('message', 'no reason given')}")
        if kind == "result" and n == 3:
            config = cast(Json, message.get("result") or {})
            if config.get("state") == "RUNNING":
                await on_ready()
            else:
                log.info("Home Assistant is still starting", extra={"event": "ha_starting"})
        elif kind == "event" and n == 2:
            await on_ready()
        elif kind == "event" and n == 1:
            event = cast(Json, message.get("event") or {})
            data = cast(Json, event.get("data") or {})
            entity_id = data.get("entity_id")
            if not isinstance(entity_id, str):
                return
            new, old = cast(Json, data.get("new_state") or {}), cast(Json, data.get("old_state") or {})
            state = new.get("state")
            satellite = entity_id.startswith("assist_satellite.")
            if isinstance(state, str) and state != old.get("state") and on_change and (entity_id in watched or satellite):
                on_change(entity_id, state)
            if satellite and state == "processing" and old.get("state") != "processing":
                on_wake(entity_id)