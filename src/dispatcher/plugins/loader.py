"""Plugins: loads the modules named in DISPATCH_PLUGINS, and starts and stops them. One that fails is
logged and left out, never stopping the service."""

import importlib, logging
from collections.abc import Callable, Sequence
from typing import Any

from dispatcher.tools import Tool
from dispatcher.jobs.kinds import Kind
from dispatcher.plugins import PluginError
from dispatcher.plugins.context import Action, Claim, Context, Plugin
from dispatcher.voice.commands import Reply
from dispatcher.voice.replies import PLUGIN_FAILED

log = logging.getLogger("dispatcher")


def guarded(plugin: str, name: str, action: Action) -> Action:
    """The action, apologising instead of failing the request when it raises. What was asked isn't logged."""
    async def run(body: dict[str, Any]) -> Reply:
        try:
            return await action(body)
        except Exception as err:
            log.error("plugin %s's voice action %s failed: %s: %s", plugin, name, type(err).__name__, err,
                      extra={"event": "plugin_action_failed", "plugin": plugin, "action": name, "reason": str(err)})
            return PLUGIN_FAILED
    return run


def guarded_claim(plugin: str, claim: Claim) -> Claim:
    """The claim, leaving the question to the core instead of failing it when it raises."""
    async def run(body: dict[str, Any]) -> Reply | None:
        try:
            return await claim(body)
        except Exception as err:
            log.error("plugin %s's claim failed, so the question goes on as usual: %s: %s", plugin,
                      type(err).__name__, err,
                      extra={"event": "plugin_claim_failed", "plugin": plugin, "reason": str(err)})
            return None
    return run


class Plugins:
    """The plugins that loaded, by name. `load` adds each one's kinds, actions and tools to the dicts given."""

    def __init__(self) -> None:
        self.loaded: dict[str, Plugin | None] = {}
        self.started: list[str] = []

    def load(self, names: Sequence[str], context: Callable[[str], Context],
             kinds: dict[str, Kind], actions: dict[str, Action], tools: dict[str, Tool],
             claims: list[Claim] | None = None) -> None:
        for name in names:
            if name in self.loaded:
                continue
            try:
                module = importlib.import_module(name)
                setup = getattr(module, "setup", None)
                if not callable(setup):
                    raise PluginError("it has no setup(ctx) function")
                ctx = context(name)
                plugin = setup(ctx)
                if plugin is not None and not isinstance(plugin, Plugin):
                    raise PluginError(f"setup returned a {type(plugin).__name__}, not a Plugin or None")
            except Exception as err:  # anything at all: a broken plugin is left out, not fatal
                log.error("plugin %s didn't load, so it's left out: %s: %s", name, type(err).__name__, err,
                          extra={"event": "plugin_failed", "plugin": name, "reason": str(err)})
                continue
            kinds.update(ctx.kinds)
            actions.update({action: guarded(name, action, run) for action, run in ctx.actions.items()})
            tools.update(ctx.tools)
            if claims is not None:
                claims.extend(guarded_claim(name, claim) for claim in ctx.claims)
            self.loaded[name] = plugin
            log.info("loaded plugin %s, with %d kind(s) of job, %d voice action(s) and %d tool(s)", name, len(ctx.kinds),
                     len(ctx.actions), len(ctx.tools),
                     extra={"event": "plugin_loaded", "plugin": name, "kinds": sorted(ctx.kinds), "actions": sorted(ctx.actions),
                            "tools": sorted(ctx.tools)})

    async def start(self) -> None:
        for name, plugin in self.loaded.items():
            if plugin is None:
                continue
            try:
                await plugin.start()
            except Exception as err:
                log.error("plugin %s didn't start: %s: %s", name, type(err).__name__, err,
                          extra={"event": "plugin_start_failed", "plugin": name, "reason": str(err)})
                continue
            self.started.append(name)

    async def stop(self) -> None:
        for name in reversed(self.started):
            plugin = self.loaded[name]
            assert plugin is not None
            try:
                await plugin.stop()
            except Exception as err:
                log.error("plugin %s didn't stop cleanly: %s: %s", name, type(err).__name__, err,
                          extra={"event": "plugin_stop_failed", "plugin": name, "reason": str(err)})
        self.started.clear()