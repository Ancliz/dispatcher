"""Listen longer: lets a voice command run past Home Assistant's 15 seconds.

Home Assistant stops listening 15 seconds after the microphone opens, even mid-sentence, and has no
setting for it: the limit is a default of VoiceCommandSegmenter's in assist_pipeline/vad.py. This changes
that default when Home Assistant starts, so it depends on Home Assistant's own code. If an update moves
it, this logs an error and changes nothing, and the limit is 15 seconds again. A command still ends at
the usual silence."""

import logging

import voluptuous as vol

from homeassistant.components.assist_pipeline.vad import VoiceCommandSegmenter
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

_LOGGER = logging.getLogger(__name__)

DOMAIN = "listen_longer"
CONFIG_SCHEMA = vol.Schema({
    DOMAIN: vol.Schema({vol.Optional("seconds", default=60): vol.All(vol.Coerce(float), vol.Range(min=15, max=300))})
}, extra=vol.ALLOW_EXTRA)


def lengthen(segmenter: type, seconds: float) -> bool:
    """Make `seconds` the default of `segmenter`'s timeout_seconds. Returns whether a new one has it; if
    not, its defaults are left as they were."""
    init = segmenter.__init__
    before = getattr(init, "__defaults__", None)
    if not before:
        return False
    try:
        # The defaults belong to the last arguments, in order
        names = init.__code__.co_varnames[:init.__code__.co_argcount][-len(before):]
        init.__defaults__ = tuple(seconds if n == "timeout_seconds" else d for n, d in zip(names, before, strict=True))
        if segmenter().timeout_seconds == seconds:
            return True
    except (AttributeError, TypeError, ValueError):
        pass
    init.__defaults__ = before
    return False


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    seconds = config[DOMAIN]["seconds"]
    if not lengthen(VoiceCommandSegmenter, seconds):
        _LOGGER.error("Home Assistant's listening limit isn't where it was, so it's left as it is")
        return False
    _LOGGER.info("Voice commands can now last %.0f seconds", seconds)
    return True