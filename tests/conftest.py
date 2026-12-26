"""Shared pytest fixtures for Water Flow.

UI tests run headless: ``QT_QPA_PLATFORM=offscreen`` is set before any
PySide6 import so the suite works on CI runners without a display.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402


@pytest.fixture(scope="session")
def repo_config() -> dict:
    return json.loads((ROOT / "config.json").read_text(encoding="utf-8"))


@pytest.fixture()
def fake_gguf(tmp_path: Path):
    """Factory writing fake-but-header-valid GGUF files."""

    def _write(name: str, size: int = 4096) -> Path:
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("wb") as handle:
            handle.write(b"GGUF")
            handle.write(b"\x00" * max(0, size - 4))
        return target

    return _write
