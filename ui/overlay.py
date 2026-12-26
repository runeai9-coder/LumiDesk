"""
ui/overlay.py
=============
Overlay UI for Water Flow / Ember.

Components
----------
* ``CircularOverlay`` - 64 px frameless translucent glass orb at the top
  centre of the primary screen.  It does not take focus merely by showing,
  paints its own transparent background (no black/ghost box), supports
  click / double-click / right-click, and accepts ``.gguf`` drops.
* ``CommandBubble`` - glass text-command popup under the orb.
* ``StickyNote`` - draggable desktop sticky-note window.
* ``ModelsPanel`` - compact slot panel (the full Models page lives in
  ``ui/pages/models.py`` from Batch 5).
* ``ToastNotification`` / ``ConfirmationPopup`` - shared glass overlays.

Model-file drops are imported asynchronously with validation, free-space
checks, de-duplication, progress, and atomic copies (see
``core.storage.import_model_files``).  For compatibility with the v0.1 main
window wiring, ``CircularOverlay.files_dropped`` is emitted *after* the
async import finishes; new code should prefer ``model_import_finished``.
"""

from __future__ import annotations

import os
import random
import threading
from typing import Any, Callable, Dict, List, Optional

from PySide6.QtCore import (
    QEasingCurve, QObject, Property, QPropertyAnimation, QRect, QThread, QTimer,
    Qt, QUrl, Signal,
)
from PySide6.QtGui import (
    QColor, QDesktopServices, QDragEnterEvent, QDropEvent, QFont, QMouseEvent,
    QPainter, QPen, QRadialGradient, QRegion,
)
from PySide6.QtWidgets import (
    QApplication, QComboBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QMenu,
    QPushButton, QTextEdit, QVBoxLayout, QWidget,
)

try:
    from ..core.storage import import_model_files
    from .theme import (
        AMBER, LEAF, VIOLET, add_shadow, animate_fade, app_font, app_icon,
        apply_theme, build_stylesheet, make_ember_icon, role_color, state_color,
    )
except ImportError:  # pragma: no cover - package-relative fallback
    from core.storage import import_model_files  # type: ignore
    from ui.theme import (  # type: ignore
        AMBER, LEAF, VIOLET, add_shadow, animate_fade, app_font, app_icon,
        apply_theme, build_stylesheet, make_ember_icon, role_color, state_color,
    )


COLOR_IDLE = QColor("#6B5638")
COLOR_ORCH = QColor(AMBER)
COLOR_CODER = QColor(LEAF)
COLOR_BACKUP = QColor(VIOLET)
COLOR_VISION = QColor("#56CCF2")
COLOR_ERROR = QColor("#E35D5D")
COLOR_TEXT = QColor("#1C140A")
COLOR_LIGHT = QColor("#FFF6E8")

GLYPH_BY_STATE = {
    "IDLE": "🍁",
    "LOADING": "…",
    "SWITCHING": "…",
    "ORCHESTRATOR_ACTIVE": "E",
    "CODER_ACTIVE": "CODE",
    "BACKUP_ACTIVE": "BACK",
    "VISION_ACTIVE": "VIS",
    "ERROR": "!",
}
SHORT_LABEL = {
    "IDLE": "Idle",
    "LOADING": "Loading",
    "SWITCHING": "Switching",
    "ORCHESTRATOR_ACTIVE": "Orchestrator",
    "CODER_ACTIVE": "Coder",
    "BACKUP_ACTIVE": "Backup",
    "VISION_ACTIVE": "Vision",
    "ERROR": "Error",
}


# ========================================================================== #
# Asynchronous model import
# ========================================================================== #
class ModelImportWorker(QThread):
    progress = Signal(dict)
    import_finished = Signal(list)
    import_failed = Signal(str)

    def __init__(
        self,
        paths: List[str],
        model_dir: str,
        minimum_bytes: int = 1024 * 1024,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self._paths = list(paths)
        self._model_dir = model_dir
        self._minimum_bytes = int(minimum_bytes)
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def run(self) -> None:  # noqa: D401
        try:
            results = import_model_files(
                self._paths,
                self._model_dir,
                minimum_bytes=self._minimum_bytes,
                progress_callback=lambda payload: self.progress.emit(dict(payload)),
                cancel_event=self._cancel_event,
            )
            self.import_finished.emit(results)
        except Exception as exc:  # noqa: BLE001
            self.import_failed.emit(str(exc))


class ModelImportRunner(QObject):
    """Serializes model imports and queues drops that arrive while busy."""

    progress = Signal(dict)
    finished = Signal(list)
    failed = Signal(str)

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._worker: Optional[ModelImportWorker] = None
        self._pending: List[str] = []
        self._model_dir = "models"
        self._minimum_bytes = 1024 * 1024

    @property
    def is_running(self) -> bool:
        return self._worker is not None and self._worker.isRunning()

    def start(
        self,
        paths: List[str],
        model_dir: str,
        minimum_bytes: int = 1024 * 1024,
    ) -> bool:
        clean = [str(p) for p in paths if str(p).strip()]
        if not clean:
            return False
        self._model_dir = model_dir
        self._minimum_bytes = int(minimum_bytes)
        if self.is_running:
            self._pending.extend(clean)
            self.progress.emit(
                {"phase": "queued", "message": f"Queued {len(clean)} model file(s) for import."}
            )
            return False
        self._begin(clean)
        return True

    def _begin(self, paths: List[str]) -> None:
        worker = ModelImportWorker(
            paths, self._model_dir, self._minimum_bytes, parent=self
        )
        self._worker = worker
        worker.progress.connect(self.progress.emit)
        worker.import_finished.connect(self._on_finished)
        worker.import_failed.connect(self._on_failed)
        worker.start()

    def _on_finished(self, results: list) -> None:
        self._worker = None
        self.finished.emit(results)
        if self._pending:
            pending, self._pending = self._pending, []
            self._begin(pending)

    def _on_failed(self, message: str) -> None:
        self._worker = None
        self.failed.emit(message)
        if self._pending:
            pending, self._pending = self._pending, []
            self._begin(pending)

    def cancel(self) -> None:
        if self._worker is not None:
            self._worker.cancel()


def copy_model_files(
    paths: List[str],
    model_dir: str,
    log_fn: Callable[[str], None] = print,
    minimum_bytes: int = 1024 * 1024,
) -> List[tuple]:
    """Synchronous compatibility wrapper around ``storage.import_model_files``.

    New code should use :class:`ModelImportRunner` so the GUI never blocks.
    Returns ``(name, ok, message)`` tuples as in v0.1.
    """

    results = import_model_files(paths, model_dir, minimum_bytes=minimum_bytes)
    tuples: List[tuple] = []
    for result in results:
        ok = bool(result.get("ok"))
        message = str(result.get("reason") or ("copied" if ok else "skipped"))
        tuples.append((str(result.get("name") or ""), ok, message))
        log_fn(f"Model import {result.get('name')}: {message}")
    return tuples


# ========================================================================== #
# Toast + confirmation popups
# ========================================================================== #
class ToastNotification(QWidget):
    def __init__(self, text: str, kind: str = "info", parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.close)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)

        frame = QFrame(self)
        frame.setObjectName("GlassPanel")
        frame.setStyleSheet(build_stylesheet("dark"))
        layout = QHBoxLayout(frame)
        layout.setContentsMargins(12, 10, 12, 10)
        icon_name = {"success": "check", "error": "warning", "info": "info"}.get(kind, "info")
        icon_label = QLabel()
        icon_label.setPixmap(app_icon(icon_name, 20).pixmap(20, 20))
        label = QLabel(str(text))
        label.setWordWrap(True)
        layout.addWidget(icon_label)
        layout.addWidget(label, 1)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(frame)
        self.resize(360, 64)
        self._position_bottom_right()

    def _position_bottom_right(self) -> None:
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        geometry = screen.availableGeometry()
        self.move(
            geometry.x() + geometry.width() - self.width() - 18,
            geometry.y() + geometry.height() - self.height() - 18,
        )

    def show_toast(self, duration_ms: int = 3600) -> None:
        self.show()
        self.raise_()
        animate_fade(self, 180)
        self._timer.start(max(800, int(duration_ms)))


def show_toast(text: str, kind: str = "info", duration_ms: int = 3600) -> ToastNotification:
    toast = ToastNotification(text, kind)
    toast.show_toast(duration_ms)
    return toast


class ConfirmationPopup(QWidget):
    """Non-modal glass confirmation card for risky actions."""

    decision = Signal(bool)

    def __init__(self, text: str, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._decided = False
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.resize(480, 210)

        frame = QFrame(self)
        frame.setObjectName("GlassPanel")
        frame.setStyleSheet(build_stylesheet("dark"))
        add_shadow(frame, 32, (0, 10), 130)
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(18, 16, 18, 16)

        title = QLabel("Confirm Ember action")
        title.setObjectName("Subheading")
        body = QLabel(str(text))
        body.setWordWrap(True)
        body.setTextInteractionFlags(Qt.TextSelectableByMouse)
        buttons = QHBoxLayout()
        deny = QPushButton("Deny")
        deny.setObjectName("Danger")
        approve = QPushButton("Approve")
        approve.setObjectName("Primary")
        buttons.addStretch(1)
        buttons.addWidget(deny)
        buttons.addWidget(approve)
        layout.addWidget(title)
        layout.addWidget(body, 1)
        layout.addLayout(buttons)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(frame)

        deny.clicked.connect(lambda: self._finish(False))
        approve.clicked.connect(lambda: self._finish(True))
        self._position_center_top()

    def _position_center_top(self) -> None:
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        geometry = screen.availableGeometry()
        self.move(
            geometry.x() + max(0, (geometry.width() - self.width()) // 2),
            geometry.y() + 84,
        )

    def _finish(self, approved: bool) -> None:
        if self._decided:
            return
        self._decided = True
        self.decision.emit(bool(approved))
        self.close()

    def show_confirmation(self) -> "ConfirmationPopup":
        self.show()
        self.raise_()
        self.activateWindow()
        animate_fade(self, 180)
        return self


# Backwards-friendly alias.
SafetyConfirmationPopup = ConfirmationPopup


# ========================================================================== #
# Circular overlay orb
# ========================================================================== #
class CircularOverlay(QWidget):
    command_toggled = Signal()
    files_dropped = Signal(list)
    stop_requested = Signal()
    models_requested = Signal()
    rescan_requested = Signal()
    quit_requested = Signal()
    open_main_requested = Signal()
    model_import_progress = Signal(dict)
    model_import_finished = Signal(list)
    model_import_failed = Signal(str)

    def __init__(
        self,
        radius: int = 32,
        parent: Optional[QWidget] = None,
        model_dir: str = "models",
        minimum_gguf_bytes: int = 1024 * 1024,
    ) -> None:
        super().__init__(parent)
        self._radius = max(20, int(radius))
        self.model_dir = model_dir
        self.minimum_gguf_bytes = int(minimum_gguf_bytes)
        self._color = COLOR_IDLE
        self._glyph = "🍁"
        self._angle = 0
        self._pulse = 1.0
        self._state_name = "IDLE"
        self._mode = "idle"  # idle | listening | thinking | working | speaking | error
        self._awaiting_double_click = False

        flags = Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
        no_focus = getattr(Qt, "WindowDoesNotAcceptFocus", 0)
        if no_focus:
            flags |= no_focus  # type: ignore[operator]
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.NoFocus)
        diameter = self._radius * 2
        self.resize(diameter, diameter)
        self._position_top_center()
        self.setMask(QRegion(QRect(0, 0, diameter, diameter), QRegion.Ellipse))
        self.setAcceptDrops(True)
        self.setToolTip("Ember — click for commands • double-click to open • drop .gguf to import")

        self._anim = QPropertyAnimation(self, b"pulse")
        self._anim.setDuration(1300)
        self._anim.setStartValue(0.82)
        self._anim.setEndValue(1.0)
        self._anim.setLoopCount(-1)
        self._anim.setEasingCurve(QEasingCurve.InOutSine)
        self._anim.start()

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(40)

        self._click_timer = QTimer(self)
        self._click_timer.setSingleShot(True)
        self._click_timer.setInterval(260)
        self._click_timer.timeout.connect(self._emit_deferred_click)

        self._importer = ModelImportRunner(self)
        self._importer.progress.connect(self._on_import_progress)
        self._importer.finished.connect(self._on_import_finished)
        self._importer.failed.connect(self._on_import_failed)
        self._toast: Optional[ToastNotification] = None

        app = QApplication.instance()
        if app is not None:
            for signal_name in ("screenAdded", "screenRemoved", "primaryScreenChanged"):
                signal = getattr(app, signal_name, None)
                if signal is not None:
                    try:
                        signal.connect(self._position_top_center)
                    except Exception:
                        pass

    # Qt property used by the pulse animation.
    def _get_pulse(self) -> float:
        return self._pulse

    def _set_pulse(self, value: float) -> None:
        self._pulse = float(value)
        self.update()

    pulse = Property(float, _get_pulse, _set_pulse)

    # ------------------------------------------------------------------ #
    def _position_top_center(self) -> None:
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        geometry = screen.availableGeometry()
        x = geometry.x() + max(0, (geometry.width() - self.width()) // 2)
        y = geometry.y() + 12
        self.move(x, y)

    def _tick(self) -> None:
        if self._is_spinning():
            self._angle = (self._angle + 12) % 360
            self.update()

    def _is_spinning(self) -> bool:
        return self._state_name in ("LOADING", "SWITCHING") or self._mode in (
            "thinking",
            "working",
        )

    # ------------------------------------------------------------------ #
    # State API
    # ------------------------------------------------------------------ #
    def set_state(self, state_name: str, status: Optional[dict] = None) -> None:
        self._state_name = str(state_name or "IDLE").upper()
        self._glyph = GLYPH_BY_STATE.get(self._state_name, "🍁")
        self._color = state_color(self._state_name)

        details: List[str] = []
        if status:
            slot = status.get("current_slot")
            loaded = status.get("loaded_path") or (
                (status.get("slot_paths") or {}).get(slot) if slot else None
            )
            if slot:
                details.append(str(slot))
            if loaded:
                details.append(os.path.basename(str(loaded)))
            if status.get("offload_mode"):
                details.append(f"{status['offload_mode']} offload")
            if status.get("task_running"):
                details.append("working")
            if status.get("last_error"):
                details.append(str(status["last_error"]))
        label = SHORT_LABEL.get(self._state_name, self._state_name)
        self.setToolTip("Ember — " + label + ((" • " + " • ".join(details)) if details else ""))
        self.update()

    def set_agent_state(self, label: str) -> None:
        text = str(label or "").upper()
        if text.startswith(("THINKING", "ACTING", "WORKING", "RECOVERING")):
            self._mode = "thinking" if "THINK" in text else "working"
        elif text.startswith("LISTEN"):
            self._mode = "listening"
        elif text.startswith("SPEAK"):
            self._mode = "speaking"
        elif text.startswith("ERROR"):
            self._mode = "error"
        elif text.startswith("IDLE") or text.startswith("STOPPED"):
            self._mode = "idle"
        self.update()

    def show_listening(self, on: bool) -> None:
        self._mode = "listening" if on else "idle"
        self.update()

    def set_task_active(self, active: bool) -> None:
        self._mode = "working" if active else "idle"
        self.update()

    # ------------------------------------------------------------------ #
    # Painting (explicit transparent clear: no ghost/black backing box)
    # ------------------------------------------------------------------ #
    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setCompositionMode(QPainter.CompositionMode_Source)
        painter.fillRect(self.rect(), Qt.transparent)
        painter.setCompositionMode(QPainter.CompositionMode_SourceOver)

        cx = self.width() // 2
        cy = self.height() // 2
        radius = max(8, int((self._radius - 5) * self._pulse))

        # Soft outer glow.
        glow_radius = radius + 5
        glow = QRadialGradient(cx, cy, glow_radius)
        glow_color = QColor(self._color)
        glow_color.setAlpha(70 if self._mode != "idle" else 34)
        glow.setColorAt(0.72, glow_color)
        glow.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.setBrush(glow)
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(cx - glow_radius, cy - glow_radius, glow_radius * 2, glow_radius * 2)

        # Glass body.
        body_gradient = QRadialGradient(cx - radius // 3, cy - radius // 3, radius * 1.4)
        light = self._color.lighter(122)
        body_gradient.setColorAt(0.0, light)
        body_gradient.setColorAt(0.55, self._color)
        body_gradient.setColorAt(1.0, self._color.darker(118))
        painter.setBrush(body_gradient)
        painter.drawEllipse(cx - radius, cy - radius, radius * 2, radius * 2)

        # Listening/speaking pulse ring.
        if self._mode in ("listening", "speaking"):
            ring_color = QColor(COLOR_LIGHT)
            ring_color.setAlpha(190)
            painter.setPen(QPen(ring_color, 2))
            painter.setBrush(Qt.NoBrush)
            inset = int(3 + (1.0 - self._pulse) * 5)
            painter.drawEllipse(cx - radius + inset, cy - radius + inset, (radius - inset) * 2, (radius - inset) * 2)

        # Thinking/working spinner.
        if self._is_spinning():
            painter.setPen(QPen(COLOR_LIGHT, 3))
            painter.drawArc(
                cx - radius + 4,
                cy - radius + 4,
                (radius - 4) * 2,
                (radius - 4) * 2,
                int(self._angle) * 16,
                100 * 16,
            )

        # Inner hairline.
        painter.setPen(QPen(QColor(255, 246, 232, 165), 1))
        painter.setBrush(Qt.NoBrush)
        painter.drawEllipse(cx - radius + 6, cy - radius + 6, (radius - 6) * 2, (radius - 6) * 2)

        painter.setPen(COLOR_TEXT if self._state_name != "ERROR" else COLOR_LIGHT)
        font_size = 12 if len(self._glyph) <= 2 else 9
        painter.setFont(app_font(font_size, bold=True))
        painter.drawText(self.rect(), Qt.AlignCenter, self._glyph)

    # ------------------------------------------------------------------ #
    # Interaction
    # ------------------------------------------------------------------ #
    def _emit_deferred_click(self) -> None:
        if not self._awaiting_double_click:
            self.command_toggled.emit()
        self._awaiting_double_click = False

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            if self._click_timer.isActive():
                self._click_timer.stop()
                self._awaiting_double_click = True
            else:
                self._awaiting_double_click = False
                self._click_timer.start()
        event.accept()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._click_timer.stop()
            self._awaiting_double_click = True
            self.open_main_requested.emit()
        event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        event.accept()

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        menu = QMenu(self)
        menu.addAction(app_icon("home", 18), "Open Water Flow", self.open_main_requested.emit)
        menu.addAction("Command input", self.command_toggled.emit)
        menu.addAction(app_icon("models", 18), "Models…", self.models_requested.emit)
        menu.addAction(app_icon("refresh", 18), "Rescan ./models/", self.rescan_requested.emit)
        menu.addSeparator()
        menu.addAction(app_icon("stop", 18), "Stop Ember", self.stop_requested.emit)
        menu.addAction(app_icon("close", 18), "Quit Water Flow", self.quit_requested.emit)
        menu.exec(event.globalPos())

    # ------------------------------------------------------------------ #
    # Drag-and-drop async import
    # ------------------------------------------------------------------ #
    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        if event.mimeData().hasUrls() and any(
            url.toLocalFile().lower().endswith(".gguf") for url in event.mimeData().urls()
        ):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        paths = [url.toLocalFile() for url in event.mimeData().urls() if url.toLocalFile()]
        if paths:
            self._start_model_import(paths)
        event.acceptProposedAction()

    def start_model_import(self, paths: List[str]) -> bool:
        return self._start_model_import(paths)

    def _start_model_import(self, paths: List[str]) -> bool:
        started = self._importer.start(paths, self.model_dir, self.minimum_gguf_bytes)
        if started:
            self._toast = show_toast("Importing model file(s)…", "info", 2200)
        return started

    def _on_import_progress(self, payload: dict) -> None:
        self.model_import_progress.emit(dict(payload))

    def _on_import_finished(self, results: list) -> None:
        self.model_import_finished.emit(results)
        copied = [r for r in results if isinstance(r, dict) and r.get("action") == "copy" and r.get("ok")]
        skipped = [r for r in results if isinstance(r, dict) and not r.get("ok")]
        if copied:
            self._toast = show_toast(
                f"Imported {len(copied)} model(s): " + ", ".join(str(r.get("name")) for r in copied),
                "success",
            )
        elif skipped:
            first = str(skipped[0].get("reason") or "Model import skipped.")
            self._toast = show_toast(f"Model import skipped: {first}", "error")
        # Compatibility: v0.1 main rescans/opens the panel from files_dropped.
        self.files_dropped.emit([str(r.get("source")) for r in results if isinstance(r, dict)])

    def _on_import_failed(self, message: str) -> None:
        self.model_import_failed.emit(message)
        self._toast = show_toast(f"Model import failed: {message}", "error")


# ========================================================================== #
# Command bubble
# ========================================================================== #
class CommandBubble(QWidget):
    submitted = Signal(str)
    stop_requested = Signal()

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._esc_count = 0
        self.task_active = False
        self.on_stop: Optional[Callable[[], None]] = None  # v0.1 compatibility hook
        self._esc_timer = QTimer(self)
        self._esc_timer.setSingleShot(True)
        self._esc_timer.timeout.connect(lambda: setattr(self, "_esc_count", 0))

        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.resize(460, 176)

        frame = QFrame(self)
        frame.setObjectName("GlassPanel")
        frame.setStyleSheet(build_stylesheet("dark"))
        add_shadow(frame, 30, (0, 10), 120)
        root = QVBoxLayout(frame)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(9)

        self.input = QLineEdit()
        self.input.setPlaceholderText("Tell Ember what to do…")
        self.input.returnPressed.connect(self._send)
        root.addWidget(self.input)

        self.output = QTextEdit()
        self.output.setReadOnly(True)
        self.output.setMaximumHeight(76)
        self.output.setPlaceholderText("Ember replies and tool results appear here.")
        root.addWidget(self.output)

        row = QHBoxLayout()
        self.send_btn = QPushButton(app_icon("send", 17), "Send")
        self.send_btn.setObjectName("Primary")
        self.send_btn.clicked.connect(self._send)
        self.stop_btn = QPushButton(app_icon("stop", 17), "Stop")
        self.stop_btn.clicked.connect(self._request_stop)
        self.voice_btn = QPushButton(app_icon("mic", 17), "Voice")
        self.voice_btn.setEnabled(False)
        self.voice_btn.setToolTip("Voice input coming soon")
        row.addWidget(self.send_btn)
        row.addWidget(self.stop_btn)
        row.addWidget(self.voice_btn)
        row.addStretch(1)
        root.addLayout(row)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(frame)
        self._position_under_overlay()

    def _position_under_overlay(self) -> None:
        parent = self.parentWidget()
        screen = QApplication.primaryScreen()
        if parent is not None and parent.isVisible():
            geometry = parent.geometry()
            x = geometry.center().x() - self.width() // 2
            y = geometry.bottom() + 10
        elif screen is not None:
            available = screen.availableGeometry()
            x = available.x() + max(0, (available.width() - self.width()) // 2)
            y = available.y() + 88
        else:
            return
        if screen is not None:
            available = screen.availableGeometry()
            x = max(available.x() + 8, min(x, available.x() + available.width() - self.width() - 8))
            y = max(available.y() + 8, min(y, available.y() + available.height() - self.height() - 8))
        self.move(x, y)

    def showEvent(self, event) -> None:  # noqa: N802
        self._position_under_overlay()
        self.input.setFocus()
        self.input.clear()
        animate_fade(self, 160)
        super().showEvent(event)

    def set_reply(self, text: str) -> None:
        self.output.setPlainText(str(text))

    def append_reply(self, text: str) -> None:
        self.output.append(str(text))

    def set_task_active(self, active: bool) -> None:
        self.task_active = bool(active)
        self.stop_btn.setEnabled(bool(active))

    def _send(self) -> None:
        text = self.input.text().strip()
        if text:
            self.submitted.emit(text)

    def _request_stop(self) -> None:
        self.stop_requested.emit()
        if callable(self.on_stop):
            try:
                self.on_stop()
                return
            except Exception:
                pass
        self.hide()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key_Escape:
            self._esc_count += 1
            self._esc_timer.start(800)
            if self.task_active or self._esc_count >= 2:
                self._esc_count = 0
                self._request_stop()
            else:
                self.hide()
            event.accept()
            return
        super().keyPressEvent(event)


# ========================================================================== #
# Sticky note window
# ========================================================================== #
class StickyNote(QWidget):
    def __init__(self, text: str, parent: Optional[QWidget] = None, color: str = "amber"):
        super().__init__(parent)
        self._drag_pos = None
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.resize(240, 160)

        frame = QFrame(self)
        frame.setObjectName("GlassPanel")
        frame.setStyleSheet(build_stylesheet("dark"))
        add_shadow(frame, 24, (0, 8), 100)
        root = QVBoxLayout(frame)
        root.setContentsMargins(12, 10, 12, 12)

        bar = QHBoxLayout()
        title = QLabel("🍁 Ember note")
        title.setObjectName("Subheading")
        close = QPushButton(app_icon("close", 16), "")
        close.setFixedSize(26, 26)
        close.setToolTip("Close note")
        close.clicked.connect(self.close)
        bar.addWidget(title)
        bar.addStretch(1)
        bar.addWidget(close)
        root.addLayout(bar)

        body = QTextEdit()
        body.setPlainText(str(text))
        body.setReadOnly(True)
        root.addWidget(body)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(frame)
        self._position_random_visible()

    def _position_random_visible(self) -> None:
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        geometry = screen.availableGeometry()
        max_x = max(geometry.x() + 12, geometry.x() + geometry.width() - self.width() - 12)
        max_y = max(geometry.y() + 110, geometry.y() + geometry.height() - self.height() - 12)
        self.move(
            random.randint(geometry.x() + 12, max_x),
            random.randint(min(max_y, geometry.y() + 110), max_y),
        )

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.pos()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._drag_pos is not None and event.buttons() & Qt.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_pos)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        self._drag_pos = None
        super().mouseReleaseEvent(event)


# ========================================================================== #
# Compact models panel (full page arrives in Batch 5)
# ========================================================================== #
class ModelsPanel(QWidget):
    rescan_requested = Signal()
    assign_requested = Signal(str, str)
    model_import_finished = Signal(list)

    def __init__(self, manager, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.manager = manager
        self.setWindowTitle("Ember — Models")
        self.setWindowFlags(Qt.Window | Qt.WindowStaysOnTopHint)
        self.resize(580, 520)
        apply_theme(self, "dark")
        self.setAcceptDrops(True)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        title = QLabel("Model slots")
        title.setObjectName("Heading")
        hint = QLabel("Drop .gguf files anywhere on this panel to import them. Assignments are saved to your user config.")
        hint.setObjectName("Dim")
        hint.setWordWrap(True)
        self.warn = QLabel("")
        self.warn.setStyleSheet("color:#FF9B9B;")
        self.warn.setWordWrap(True)
        root.addWidget(title)
        root.addWidget(hint)
        root.addWidget(self.warn)

        self.slot_widgets: Dict[str, dict] = {}
        for slot in ("orchestrator", "coder", "backup", "vision"):
            box = QFrame()
            box.setObjectName("Card")
            layout = QVBoxLayout(box)
            heading = QHBoxLayout()
            name = QLabel(slot.capitalize())
            name.setObjectName("Subheading")
            name.setStyleSheet(f"color:{role_color(slot).name()};")
            badge = QLabel("—")
            heading.addWidget(name)
            heading.addStretch(1)
            heading.addWidget(badge)
            layout.addLayout(heading)

            status = QLabel("status: —")
            path_label = QLabel("path: —")
            path_label.setWordWrap(True)
            size_label = QLabel("size: —")
            combo = QComboBox()
            combo.addItem("(auto / none)")
            combo.currentTextChanged.connect(lambda text, s=slot: self._on_combo(s, text))
            layout.addWidget(status)
            layout.addWidget(path_label)
            layout.addWidget(size_label)
            layout.addWidget(combo)
            root.addWidget(box)
            self.slot_widgets[slot] = {
                "status": status,
                "path": path_label,
                "size": size_label,
                "combo": combo,
                "badge": badge,
            }

        actions = QHBoxLayout()
        self.rescan_btn = QPushButton(app_icon("refresh", 17), "Rescan ./models/")
        self.rescan_btn.clicked.connect(self.rescan_requested.emit)
        self.open_folder_btn = QPushButton(app_icon("folder", 17), "Open models folder")
        self.open_folder_btn.clicked.connect(self._open_folder)
        actions.addWidget(self.rescan_btn)
        actions.addWidget(self.open_folder_btn)
        actions.addStretch(1)
        root.addLayout(actions)

        self._importer = ModelImportRunner(self)
        self._importer.finished.connect(self._on_import_finished)
        self._importer.failed.connect(lambda msg: self.warn.setText(f"Model import failed: {msg}"))
        self.refresh()

    # ------------------------------------------------------------------ #
    def _manager_status(self) -> dict:
        try:
            return self.manager.get_status()
        except Exception:
            return {"slot_paths": {}, "current_slot": None, "warnings": [], "duplicates": [], "invalid_files": []}

    def _minimum_bytes(self) -> int:
        try:
            return int((self.manager.config.get("models", {}) or {}).get("minimum_gguf_bytes", 1024 * 1024))
        except Exception:
            return 1024 * 1024

    def _model_dir(self) -> str:
        status = self._manager_status()
        return str(status.get("model_dir_path") or self.manager.config.get("model_dir", "models"))

    # ------------------------------------------------------------------ #
    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        if event.mimeData().hasUrls() and any(
            url.toLocalFile().lower().endswith(".gguf") for url in event.mimeData().urls()
        ):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        paths = [url.toLocalFile() for url in event.mimeData().urls() if url.toLocalFile()]
        if paths:
            self._importer.start(paths, self._model_dir(), self._minimum_bytes())
            self.warn.setText("Importing model file(s) in the background…")
        event.acceptProposedAction()

    def _on_import_finished(self, results: list) -> None:
        self.model_import_finished.emit(results)
        copied = [r for r in results if isinstance(r, dict) and r.get("ok")]
        if copied:
            self.warn.setText(
                "Imported: " + ", ".join(str(r.get("name")) for r in copied) + ". Rescanning…"
            )
        self.refresh()
        self.rescan_requested.emit()

    def _open_folder(self) -> None:
        folder = self._model_dir()
        os.makedirs(folder, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.abspath(folder)))

    def _on_combo(self, slot: str, text: str) -> None:
        if text in ("(auto / none)", ""):
            return
        for record in getattr(self.manager, "discovered", []) or []:
            if record.get("name") == text:
                self.assign_requested.emit(slot, str(record.get("path", "")))
                return
        for record in getattr(self.manager, "unassigned", []) or []:
            if record.get("name") == text:
                self.assign_requested.emit(slot, str(record.get("path", "")))
                return

    # ------------------------------------------------------------------ #
    def refresh(self) -> None:
        status = self._manager_status()
        slot_paths = status.get("slot_paths") or {}
        warnings: List[str] = []
        for duplicate in status.get("duplicates", []) or []:
            warnings.append(
                f"Duplicate ignored: kept '{duplicate.get('kept')}'; ignored "
                f"{', '.join(duplicate.get('ignored') or [])}."
            )
        for invalid in status.get("invalid_files", []) or []:
            warnings.append(f"Invalid GGUF ignored: {invalid.get('name')} — {invalid.get('error')}")
        warnings.extend(str(w) for w in (status.get("warnings") or []))
        for slot in ("orchestrator", "coder", "backup"):
            if not slot_paths.get(slot):
                warnings.append(f"Missing model for slot: {slot}")
        if slot_paths.get("vision") and not status.get("vision_enabled", False):
            warnings.append("Vision model assigned but disabled in Settings.")
        self.warn.setText("\n".join(warnings) if warnings else "All primary slots resolved.")

        choices: List[dict] = []
        choices.extend(getattr(self.manager, "discovered", []) or [])
        choices.extend(getattr(self.manager, "unassigned", []) or [])
        names = sorted({str(c.get("name")) for c in choices if c.get("name")})

        for slot, widgets in self.slot_widgets.items():
            combo: QComboBox = widgets["combo"]
            combo.blockSignals(True)
            combo.clear()
            combo.addItem("(auto / none)")
            for name in names:
                combo.addItem(name)
            combo.blockSignals(False)

            path = str(slot_paths.get(slot, "") or "")
            loaded = status.get("current_slot") == slot
            if slot == "vision" and not status.get("vision_enabled", False) and path:
                badge = "Disabled"
            elif loaded:
                badge = "Awake"
            elif path:
                badge = "Sleeping"
            else:
                badge = "Missing"
            widgets["badge"].setText(badge)
            widgets["status"].setText(
                "status: " + ("LOADED" if loaded else "sleeping" if path else "empty")
            )
            widgets["path"].setText(f"path: {path or '—'}")
            size_text = "—"
            if path:
                for record in choices:
                    if record.get("path") == path:
                        size_text = str(record.get("size_human") or "—")
                        break
                else:
                    try:
                        size_bytes = os.path.getsize(path)
                        size_text = f"{size_bytes / (1024 * 1024):.1f} MB"
                    except OSError:
                        pass
            widgets["size"].setText(f"size: {size_text}")
            if path:
                index = combo.findText(os.path.basename(path))
                if index >= 0:
                    combo.setCurrentIndex(index)
