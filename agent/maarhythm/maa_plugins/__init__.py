"""Custom MaaFramework AgentServer recognitions and actions for MaaRhythm."""

from maarhythm.maa_plugins import auxiliary_plugins, daily_plugins, rhythm_plugins, story_plugins
from maarhythm.maa_plugins.runtime import (
    REGISTERED_ACTIONS,
    REGISTERED_RECOGNITIONS,
)

__all__ = [
    "REGISTERED_ACTIONS",
    "REGISTERED_RECOGNITIONS",
    "auxiliary_plugins",
    "daily_plugins",
    "rhythm_plugins",
    "story_plugins",
]
