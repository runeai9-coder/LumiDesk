"""DPI coordinate conversion used by every mouse tool (125/150/200%)."""

from __future__ import annotations

import pytest

from core import observer


@pytest.mark.parametrize("scale", [1.25, 1.5, 2.0])
def test_screen_to_physical_exact(scale):
    assert observer.screen_to_physical(800, 600, scale=scale) == (int(800 * scale), int(600 * scale))
    assert observer.screen_to_physical(0, 0, scale=scale) == (0, 0)


@pytest.mark.parametrize("scale", [1.25, 1.5, 2.0])
def test_physical_roundtrip(scale):
    logical = observer.physical_to_screen(*observer.screen_to_physical(640, 480, scale=scale), scale=scale)
    assert logical == (640, 480)


def test_observe_is_fail_soft_without_windows_desktop():
    # On CI (Linux/macOS headless) observe() must return a structured,
    # warning-bearing dict instead of raising.
    result = observer.Observer({}).observe()
    assert result["untrusted_data"] is True
    assert "window_title" in result
    assert isinstance(result["elements"], list)
    assert isinstance(result["warnings"], list)


def test_vision_payload_never_contains_image_bytes():
    payload = observer.Observer({}).vision_payload({"screenshot_path": "shot.png", "window_title": "Example"})
    assert payload["screenshot_path"] == "shot.png"
    assert b"iVBOR" not in str(payload).encode()
