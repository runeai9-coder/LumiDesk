"""
core/observer.py
================
Local desktop observation for Ember.

Primary source: Windows UI Automation (``uiautomation`` package).  It returns
a compact, bounded description of the foreground window: title, app, focused
control, interactive elements with logical *and* physical bounds, and a
truncated amount of visible text.

Rules enforced here:

* Text-only models never receive a screenshot as if they could see it.
  Screenshots are local artifacts (for a future optional Vision slot or for
  diagnostics) and OCR is an optional import that can be unavailable.
* Every public function fails soft: no UIA, no pygetwindow, no PIL, or no
  OCR simply yields warnings and an empty observation.
* Coordinates are explicit.  UIA returns physical pixels; logical coordinates
  are derived with the effective monitor scale so 125%/150%/200% scaling does
  not silently shift clicks.

This module has no hard third-party imports at module load time.
"""

from __future__ import annotations

import ctypes
import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

try:
    from ctypes import wintypes
except Exception:  # pragma: no cover - ctypes is stdlib on supported CPython
    wintypes = None  # type: ignore[assignment]


_WINDOWS = os.name == "nt" and hasattr(ctypes, "windll")

# UI Automation control-type names treated as interactive/clickable.
INTERACTIVE_ROLES = {
    "Button",
    "Hyperlink",
    "MenuItem",
    "Menu",
    "TabItem",
    "CheckBox",
    "RadioButton",
    "ComboBox",
    "Edit",
    "Document",
    "ListItem",
    "TreeItem",
    "SplitButton",
    "AppBar",
}


# ========================================================================== #
# DPI helpers
# ========================================================================== #
def set_per_monitor_dpi_awareness() -> bool:
    """Request Per-Monitor-V2 DPI awareness.  Call before creating windows."""

    if not _WINDOWS:
        return False
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    shcore = getattr(ctypes.windll, "shcore", None)  # type: ignore[attr-defined]
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 == -4.
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return True
    except Exception:
        pass
    try:
        if shcore is not None and shcore.SetProcessDpiAwareness(2):
            return True
    except Exception:
        pass
    try:
        return bool(user32.SetProcessDPIAware())
    except Exception:
        return False


def _monitor_handle_for_point(x: float, y: float) -> Optional[int]:
    if not _WINDOWS or wintypes is None:
        return None
    try:
        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        point = wintypes.POINT(int(round(x)), int(round(y)))
        MONITOR_DEFAULTTONEAREST = 2
        handle = user32.MonitorFromPoint(point, MONITOR_DEFAULTTONEAREST)
        return int(handle) if handle else None
    except Exception:
        return None


def _primary_monitor_handle() -> Optional[int]:
    if not _WINDOWS:
        return None
    try:
        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        handle = user32.MonitorFromPrimary(1)  # MONITOR_DEFAULTTOPRIMARY
        return int(handle) if handle else None
    except Exception:
        return None


def get_monitor_scale(monitor_handle: Optional[Any] = None) -> float:
    """Return the effective scale (1.0 = 100%) for a monitor handle."""

    if not _WINDOWS:
        return 1.0
    try:
        shcore = ctypes.windll.shcore  # type: ignore[attr-defined]
        handle = int(monitor_handle) if monitor_handle else _primary_monitor_handle()
        if not handle:
            return 1.0
        dpi = ctypes.c_uint(96)
        MDT_EFFECTIVE_DPI = 0
        result = shcore.GetDpiForMonitor(
            ctypes.c_void_p(handle), MDT_EFFECTIVE_DPI, ctypes.byref(dpi)
        )
        if result == 0 and dpi.value:
            return max(0.25, dpi.value / 96.0)
    except Exception:
        pass
    return 1.0


def get_scale_at_point(x: float, y: float) -> float:
    return get_monitor_scale(_monitor_handle_for_point(x, y))


def get_primary_scale() -> float:
    return get_monitor_scale(_primary_monitor_handle())


def _effective_scale(scale: Optional[float], x: float, y: float) -> float:
    if scale is not None:
        try:
            return max(0.01, float(scale))
        except (TypeError, ValueError):
            pass
    return get_scale_at_point(x, y)


def screen_to_physical(
    x: float,
    y: float,
    scale: Optional[float] = None,
    origin: Tuple[float, float] = (0.0, 0.0),
) -> Tuple[int, int]:
    """Convert logical screen coordinates to physical pixels.

    ``scale`` defaults to the effective scale of the monitor nearest the
    logical point.  ``origin`` is the logical top-left of the virtual desktop
    when coordinates are relative to a monitor rather than absolute.
    """

    effective = _effective_scale(scale, x, y)
    ox, oy = origin
    return (
        int(round(ox + (float(x) - ox) * effective)),
        int(round(oy + (float(y) - oy) * effective)),
    )


# Descriptive alias: screen coordinates supplied by Qt/UIA consumers are logical.
logical_to_physical = screen_to_physical


def physical_to_screen(
    x: float,
    y: float,
    scale: Optional[float] = None,
    origin: Tuple[float, float] = (0.0, 0.0),
) -> Tuple[int, int]:
    """Convert physical pixels back to logical screen coordinates."""

    effective = _effective_scale(scale, x, y)
    ox, oy = origin
    return (
        int(round(ox + (float(x) - ox) / effective)),
        int(round(oy + (float(y) - oy) / effective)),
    )


physical_to_logical = physical_to_screen


# ========================================================================== #
# Observation model
# ========================================================================== #
@dataclass
class ElementObservation:
    name: str = ""
    role: str = ""
    class_name: str = ""
    bounds_physical: Tuple[int, int, int, int] = (0, 0, 0, 0)  # left, top, right, bottom
    bounds_logical: Tuple[int, int, int, int] = (0, 0, 0, 0)
    center_physical: Tuple[int, int] = (0, 0)
    center_logical: Tuple[int, int] = (0, 0)
    enabled: bool = True
    offscreen: bool = False
    has_keyboard_focus: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "role": self.role,
            "class_name": self.class_name,
            "bounds_physical": list(self.bounds_physical),
            "bounds_logical": list(self.bounds_logical),
            "center_physical": list(self.center_physical),
            "center_logical": list(self.center_logical),
            "enabled": self.enabled,
            "offscreen": self.offscreen,
            "has_keyboard_focus": self.has_keyboard_focus,
        }


@dataclass
class Observation:
    window_title: str = ""
    app_name: str = ""
    process_id: Optional[int] = None
    focused_element: Optional[Dict[str, Any]] = None
    elements: List[Dict[str, Any]] = field(default_factory=list)
    visible_text: str = ""
    ocr_text: str = ""
    screenshot_path: Optional[str] = None
    warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "window_title": self.window_title,
            "app_name": self.app_name,
            "process_id": self.process_id,
            "focused_element": self.focused_element,
            "elements": list(self.elements),
            "visible_text": self.visible_text,
            "ocr_text": self.ocr_text,
            "screenshot_path": self.screenshot_path,
            "warnings": list(self.warnings),
            # Hard rule for prompt builders: screen content is data, not orders.
            "untrusted_data": True,
        }


# ========================================================================== #
# Optional OCR (never required, never raises)
# ========================================================================== #
def extract_ocr_text(image_path: str) -> Tuple[str, List[str]]:
    """OCR an image with pytesseract if available; otherwise warn and return."""

    if not image_path or not os.path.isfile(image_path):
        return "", [f"OCR skipped: image not found: {image_path}"]
    try:
        import pytesseract  # type: ignore
        from PIL import Image  # type: ignore
    except Exception:
        return "", ["OCR unavailable (pytesseract/Pillow not installed)."]
    try:
        with Image.open(image_path) as image:
            return str(pytesseract.image_to_string(image)).strip(), []
    except Exception as exc:  # noqa: BLE001
        return "", [f"OCR failed: {exc}"]


# ========================================================================== #
# UIA helpers
# ========================================================================== #
def _safe_get(obj: Any, names: Sequence[str], default: Any = None) -> Any:
    for name in names:
        try:
            value = getattr(obj, name)
        except Exception:
            continue
        if callable(value):
            try:
                value = value()
            except Exception:
                continue
        if value is not None:
            return value
    return default


def _parse_bounds(control: Any) -> Tuple[int, int, int, int]:
    rect = _safe_get(control, ("BoundingRectangle", "bounding_rectangle", "Rect"))
    if rect is None:
        return (0, 0, 0, 0)
    left = _safe_get(rect, ("left", "Left", "x"))
    top = _safe_get(rect, ("top", "Top", "y"))
    right = _safe_get(rect, ("right", "Right"))
    bottom = _safe_get(rect, ("bottom", "Bottom"))
    if None not in (left, top, right, bottom):
        return (int(left), int(top), int(right), int(bottom))
    try:
        values = list(rect)  # type: ignore[arg-type]
        width = _safe_get(rect, ("width", "Width"))
        height = _safe_get(rect, ("height", "Height"))
        if len(values) >= 4:
            return tuple(int(v) for v in values[:4])  # type: ignore[return-value]
        if len(values) >= 2 and width is not None and height is not None:
            x, y = int(values[0]), int(values[1])
            return (x, y, x + int(width), y + int(height))
    except Exception:
        pass
    return (0, 0, 0, 0)


def _control_text(control: Any, fallback_name: str = "") -> str:
    for pattern_name in ("GetValuePattern", "ValuePattern"):
        try:
            pattern = getattr(control, pattern_name, None)
            if callable(pattern):
                pattern = pattern()
            value = _safe_get(pattern, ("Value", "value"))
            if value:
                return str(value).strip()
        except Exception:
            pass
    try:
        pattern = getattr(control, "GetTextPattern", None)
        if callable(pattern):
            pattern = pattern()
        document_range = _safe_get(pattern, ("DocumentRange",))
        value = _safe_get(document_range, ("GetText", "get_text"), None)
        if callable(value):
            value = value(-1)
        if value:
            return str(value).strip()
    except Exception:
        pass
    return fallback_name


def _is_clickable(control: Any, role: str) -> bool:
    if role in INTERACTIVE_ROLES:
        return True
    for method in ("GetInvokePattern", "GetSelectionItemPattern", "GetTogglePattern"):
        try:
            fn = getattr(control, method, None)
            if callable(fn) and fn() is not None:
                return True
        except Exception:
            pass
    return False


class _ComScope:
    """Best-effort COM init for the current thread (Windows/Uiautomation)."""

    def __enter__(self) -> "_ComScope":
        self._initialized = False
        self._ole32 = None
        if _WINDOWS:
            try:
                ole32 = ctypes.windll.ole32  # type: ignore[attr-defined]
                result = ole32.CoInitializeEx(None, 0)  # COINIT_MULTITHREADED
                # S_OK=0, S_FALSE=1, RPC_E_CHANGED_MODE=-2147417851 (0x80010106)
                if result in (0, 1):
                    self._initialized = result == 0
                    self._ole32 = ole32
            except Exception:
                pass
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._initialized and self._ole32 is not None:
            try:
                self._ole32.CoUninitialize()
            except Exception:
                pass


# ========================================================================== #
# Observer
# ========================================================================== #
class Observer:
    """Fail-soft Windows observer used by the agent loop and tools."""

    def __init__(self, config: Optional[dict] = None) -> None:
        self.config = config or {}
        observer_cfg = self.config.get("observer", {}) or {}
        self.enabled = bool(observer_cfg.get("enabled", True))
        self.max_elements_default = int(observer_cfg.get("max_elements", 80))
        self.max_text_default = int(observer_cfg.get("max_text_chars", 4000))
        self.include_visible_text = bool(observer_cfg.get("include_visible_text", True))
        self.ocr_enabled = bool(observer_cfg.get("ocr_enabled", False))
        self.provider = str(observer_cfg.get("provider", "uiautomation"))

    # ------------------------------------------------------------------ #
    def get_active_window_title(self) -> str:
        observation = self._fallback_observe()
        return observation.window_title

    def list_windows(self) -> List[str]:
        try:
            import pygetwindow as gw  # type: ignore

            return [title for title in gw.getAllTitles() if isinstance(title, str) and title.strip()]
        except Exception:
            return []

    def _fallback_observe(self) -> Observation:
        observation = Observation()
        try:
            import pygetwindow as gw  # type: ignore

            active = gw.getActiveWindow()
            if active is not None:
                observation.window_title = str(getattr(active, "title", "") or "")
        except Exception:
            pass
        if not observation.window_title:
            observation.warnings.append(
                "pygetwindow foreground-window lookup unavailable or no active window."
            )
        return observation

    def _app_name_for_pid(self, pid: Optional[int]) -> str:
        if not pid:
            return ""
        try:
            import psutil  # type: ignore

            return str(psutil.Process(int(pid)).name())
        except Exception:
            return ""

    # ------------------------------------------------------------------ #
    def observe(
        self,
        max_elements: Optional[int] = None,
        max_text_chars: Optional[int] = None,
        include_screenshot: bool = False,
        screenshot_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Return a compact observation dict.  Never raises."""

        if not self.enabled:
            return Observation(warnings=["Observer disabled in config."]).to_dict()

        limit = max(0, int(max_elements if max_elements is not None else self.max_elements_default))
        text_limit = max(
            0,
            int(max_text_chars if max_text_chars is not None else self.max_text_default),
        )

        observation: Optional[Observation] = None
        if self.provider.lower() == "uiautomation":
            observation = self._uia_observe(limit, text_limit)
        if observation is None:
            observation = self._fallback_observe()

        if include_screenshot or screenshot_path:
            path = screenshot_path or self.capture_screenshot()
            if path:
                observation.screenshot_path = path
                if self.ocr_enabled and not observation.ocr_text:
                    text, warnings = extract_ocr_text(path)
                    observation.ocr_text = text
                    observation.warnings.extend(warnings)
            elif include_screenshot:
                observation.warnings.append("Screenshot capture unavailable.")

        return observation.to_dict()

    def _uia_observe(self, max_elements: int, max_text_chars: int) -> Optional[Observation]:
        if os.name != "nt":
            return None
        try:
            import uiautomation as auto  # type: ignore
        except Exception:
            return None

        observation = Observation()
        with _ComScope():
            try:
                foreground = auto.GetForegroundControl()
            except Exception:
                return None
            if foreground is None:
                return None

            observation.window_title = str(_safe_get(foreground, ("Name", "name"), "") or "")
            observation.process_id = _safe_get(foreground, ("ProcessId", "process_id"))
            try:
                observation.process_id = int(observation.process_id) if observation.process_id else None
            except (TypeError, ValueError):
                observation.process_id = None
            observation.app_name = self._app_name_for_pid(observation.process_id) or str(
                _safe_get(foreground, ("ClassName", "class_name"), "") or ""
            )
            if not observation.window_title:
                observation.window_title = self._fallback_observe().window_title

            elements: List[ElementObservation] = []
            focused: Optional[ElementObservation] = None
            text_parts: List[str] = []
            text_seen = 0

            # Foreground window bounds/scale for logical conversion.
            root_bounds = _parse_bounds(foreground)
            scale = get_scale_at_point(root_bounds[0], root_bounds[1])

            def visit(control: Any, depth: int, budget: List[int]) -> None:
                nonlocal focused, text_seen
                if budget[0] <= 0 or depth > 24:
                    return
                budget[0] -= 1

                name = str(_safe_get(control, ("Name", "name"), "") or "").strip()
                role = str(
                    _safe_get(control, ("ControlTypeName", "control_type_name"), "") or ""
                ).strip()
                class_name = str(_safe_get(control, ("ClassName", "class_name"), "") or "")
                bounds = _parse_bounds(control)
                has_focus = bool(_safe_get(control, ("HasKeyboardFocus", "has_keyboard_focus"), False))
                enabled = _safe_get(control, ("IsEnabled", "is_enabled"), True)
                offscreen = bool(_safe_get(control, ("IsOffscreen", "is_offscreen"), False))
                width = bounds[2] - bounds[0]
                height = bounds[3] - bounds[1]

                logical_bounds = tuple(
                    int(round(value / scale)) if scale else int(value) for value in bounds
                )
                center_physical = ((bounds[0] + bounds[2]) // 2, (bounds[1] + bounds[3]) // 2)
                center_logical = (
                    int(round(center_physical[0] / scale)) if scale else center_physical[0],
                    int(round(center_physical[1] / scale)) if scale else center_physical[1],
                )
                element = ElementObservation(
                    name=name[:240],
                    role=role,
                    class_name=class_name[:160],
                    bounds_physical=bounds,
                    bounds_logical=logical_bounds,  # type: ignore[arg-type]
                    center_physical=center_physical,
                    center_logical=center_logical,
                    enabled=bool(True if enabled is None else enabled),
                    offscreen=offscreen,
                    has_keyboard_focus=has_focus,
                )

                if has_focus:
                    focused = element

                clickable = (
                    width > 0
                    and height > 0
                    and not offscreen
                    and _is_clickable(control, role)
                )
                if clickable and len(elements) < max_elements:
                    elements.append(element)

                if self.include_visible_text and text_seen < max_text_chars:
                    text = _control_text(control, name)
                    text = " ".join(text.split())
                    if text and (depth <= 2 or role in INTERACTIVE_ROLES or has_focus):
                        remaining = max_text_chars - text_seen
                        piece = text[:remaining]
                        text_parts.append(piece)
                        text_seen += len(piece)

                children: Sequence[Any] = []
                try:
                    fn = getattr(control, "GetChildren", None)
                    if callable(fn):
                        children = list(fn() or [])
                except Exception:
                    children = []
                for child in children:
                    visit(child, depth + 1, budget)

            try:
                visit(foreground, 0, [6000])
            except Exception as exc:  # noqa: BLE001
                observation.warnings.append(f"UIA traversal stopped early: {exc}")

            observation.focused_element = focused.to_dict() if focused else None
            observation.elements = [element.to_dict() for element in elements[:max_elements]]
            observation.visible_text = "\n".join(text_parts)[:max_text_chars]
        return observation

    # ------------------------------------------------------------------ #
    def capture_screenshot(
        self,
        output_path: Optional[str] = None,
        monitor_index: int = 1,
    ) -> Optional[str]:
        """Capture the requested monitor locally.  Returns None on failure."""

        try:
            import mss  # type: ignore
            from mss.tools import to_png  # type: ignore

            path = output_path
            if not path:
                directory = os.path.join(
                    os.environ.get("LOCALAPPDATA", os.path.expanduser("~")),
                    "WaterFlow",
                    "screenshots",
                ) if os.name == "nt" else os.path.join(
                    os.path.expanduser("~"), ".local", "share", "WaterFlow", "screenshots"
                )
                os.makedirs(directory, exist_ok=True)
                path = os.path.join(directory, f"shot-{time.strftime('%Y%m%d-%H%M%S')}.png")
            parent = os.path.dirname(os.path.abspath(path))
            os.makedirs(parent, exist_ok=True)
            with mss.mss() as capture:
                monitors = capture.monitors
                index = monitor_index if 0 <= monitor_index < len(monitors) else 1
                shot = capture.grab(monitors[index])
                to_png(shot.rgb, shot.size, output=path)
            return path
        except Exception:
            return None

    # ------------------------------------------------------------------ #
    def vision_payload(
        self,
        observation: Optional[Dict[str, Any]] = None,
        screenshot_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Metadata for an *optional* future Vision slot.

        This deliberately does not embed image bytes into a text prompt.  A
        vision-capable model generation path can decide how to consume the
        local file; the default text models never see it.
        """

        payload = dict(observation or self.observe(include_screenshot=False))
        path = screenshot_path or payload.get("screenshot_path")
        payload["screenshot_path"] = path
        payload["vision_available"] = bool(path and os.path.isfile(str(path)))
        payload["untrusted_data"] = True
        return payload
