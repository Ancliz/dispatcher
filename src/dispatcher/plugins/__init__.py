"""Plugins: optional parts of the service, each a Python module named in DISPATCH_PLUGINS. The core
knows nothing about any of them; without DISPATCH_PLUGINS the service is exactly what it is without
this package.

    context.py   Context: what a plugin is given, and how it adds job kinds, voice actions and
                 tools; Plugin
    loader.py    Plugins: loads the modules named, and starts and stops them

A plugin is a module with a `setup(ctx)` function. It adds what it brings through `ctx`, and returns
a Plugin to be started and stopped with the service, or None if it has nothing to run. A plugin that
fails to import, set up or start is logged and left out, and the service runs without it.
"""


class PluginError(Exception):
    """A plugin can't be loaded as it is: it has no setup, or asked for a name that's already taken."""