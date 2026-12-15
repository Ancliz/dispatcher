"""The tools that turn conversation mode on and off, for when it's asked for in words the fixed sentences
don't match. Without them the local model said it had started a conversation, and nothing listened."""

from collections.abc import Awaitable, Callable
from typing import Any

from dispatcher.homeassistant import HomeAssistantError
from dispatcher.tools import Tool, ToolError


def talking(switch: Callable[[bool], Awaitable[None]]) -> list[Tool]:
    """`switch(on)` turns conversation mode on or off, or raises HomeAssistantError, as
    house.House.switch_talk does."""

    async def switched(on: bool) -> None:
        try:
            await switch(on)
        except HomeAssistantError as err:
            raise ToolError(f"conversation mode couldn't be turned {'on' if on else 'off'}: {err}") from None

    async def start(given: dict[str, Any]) -> str:
        await switched(True)
        return ("Conversation mode is on: after each reply the satellite listens again by itself, without the wake "
                "word, until the user ends the conversation or says nothing for a few minutes.")

    async def end(given: dict[str, Any]) -> str:
        await switched(False)
        return "Conversation mode is off: the user needs the wake word again."

    return [
        Tool("start_conversation", "Keep listening after every reply, so the user can talk without the wake word. For "
             "when they ask to start, stay in or go back to a conversation, or say you stopped listening.", start),
        Tool("end_conversation", "Stop listening after every reply, when the user asks to end the conversation.", end)
    ]