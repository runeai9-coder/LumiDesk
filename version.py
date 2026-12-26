"""Water Flow version metadata.

This module is intentionally dependency-free so it can be imported by the UI,
the model host process, packaging scripts, and tests without side effects.
"""

APP_NAME = "Water Flow"
APP_ID = "WaterFlow"
AI_NAME = "Ember"
__version__ = "0.2.0"
VERSION = __version__
RELEASE_CHANNEL = "development"


def version_tuple() -> tuple[int, int, int]:
    """Return the numeric semantic-version tuple for ``__version__``."""

    parts: list[int] = []
    for component in __version__.split("."):
        digits = "".join(character for character in component if character.isdigit())
        parts.append(int(digits) if digits else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])  # type: ignore[return-value]


def display_version() -> str:
    """Return the user-facing version string."""

    return f"{APP_NAME} {__version__} ({RELEASE_CHANNEL})"
