"""Logging helpers for Water Flow.

The rotating-file configuration itself lives in :mod:`core.storage`
(``configure_logging``) next to the other AppData path logic; this module
re-exports it and adds the small ``get_logger`` convenience used across
the core packages.  Log files live in ``%APPDATA%/WaterFlow/logs/``.
"""

from __future__ import annotations

import logging
from typing import Optional

from core.storage import StoragePaths, configure_logging

__all__ = ["configure_logging", "get_logger", "waterflow_logger"]


def get_logger(name: str = "waterflow") -> logging.Logger:
    """Return the ``waterflow`` logger (or a child of it)."""
    if name == "waterflow" or not name:
        return logging.getLogger("waterflow")
    return logging.getLogger(f"waterflow.{name}")


def waterflow_logger(paths: Optional[StoragePaths] = None, level: str = "INFO") -> logging.Logger:
    """Configure (once) and return the application logger."""
    return configure_logging(paths, level=level)
