"""
ui/overlay.py
=============
All PySide6 UI for Water Flow / Ember:

  * CircularOverlay  - frameless, transparent, always-on-top circle (top-center).
                       Visual states: idle / listening / thinking / CODER / BACKUP
                       / speaking / error. Also a drag-and-drop target for .gguf.
  * CommandBubble   - text command popup toggled by hotkey / click. Esc x2 stops.
  * StickyNote      - desktop sticky note window (create_note target).
  * ModelsPanel     - 3 slot rows (path/size/status) + manual assign + rescan +
                       missing/duplicate warnings. Also a .gguf drop target.
  * copy_model_files(paths, model_dir, log_fn) - safe copy into ./models/.

Windows-only (uses PySide6). Diamond/leaf accent is drawn, no image assets needed.
"""

from __future__ import annotations

import os
import shutil
from typing import Callable, Dict, List, Optional

from PySide6.QtCore import (
    Property, QEasingCurve, QEvent, QPoint, QPropertyAnimation, QRect, QSize,
    Qt, QTimer, QUrl, Signal,
)
from PySide6.QtGui import (
    QColor, QDesktopServices, QDragEnterEvent, QDropEvent, QFont, QMouseEvent,
    QPainter, QPen, QRegion, QScreen,
)
from PySide6.QtWidgets import (
    QApplication, QComboBox, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMenu, QPushButton, QTextEdit, QVBoxLayout, QWidget,
)


# ----- state colors -----------------------------------------------------------
COLOR_IDLE = QColor("#5a4326")        # dim amber
COLOR_ORCH = QColor("#E8A33D")        # amber
COLOR_CODER = QColor("#7FB069")       # leaf green
COLOR_BACKUP = QColor("#7C8CF8")      # blue-violet
COLOR_ERROR = QColor("#E35D5D")       # red
COLOR_TEXT = QColor("#1c140a")
COLOR_LIGHT = QColor("#fff6e8")

GLYPH_BY_STATE = {
    "IDLE": "🍁",
    "LOADING": "…",
    "SWITCHING": "…",
    "ORCHESTRATOR_ACTIVE": "E",
    "CODER_ACTIVE": "CODE",
    "BACKUP_ACTIVE": "BACK",
    "ERROR": "ERR",
}
SHORT_LABEL = {
    "IDLE": "Idle",
    "LOADING": "Loading",
    "SWITCHING": "Switching",
    "ORCHESTRATOR_ACTIVE": "Orchestrator",
    "CODER_ACTIVE": "Coder",
    "BACKUP_ACTIVE": "Backup",
    "ERROR": "Error",
}


def copy_model_files(paths: List[str], model_dir: str,
                     log_fn: Callable[[str], None] = print) -> List[tuple]:
    """Copy .gguf files into model_dir without overwriting. Returns result tuples."""
    os.makedirs(model_dir, exist_ok=True)
    existing = {
        f.lower() for f in os.listdir(model_dir) if f.lower().endswith(".gguf")
    }
    results: List[tuple] = []
    for src in paths:
        if not os.path.isfile(src):
            continue
        if not src.lower().endswith(".gguf"):
            results.append((os.path.basename(src), False, "not a .gguf file"))
            continue
        name = os.path.basename(src)
        dest = os.path.join(model_dir, name)
        if name.lower() in existing and os.path.exists(dest):
            results.append((name, False, "already exists — kept original"))
            continue
        try:
            shutil.copy2(src, dest)
            existing.add(name.lower())
            results.append((name, True, "copied"))
            log_fn(f"Model copied: {name}")
        except Exception as exc:  # noqa: BLE001
            results.append((name, False, str(exc)))
            log_fn(f"Copy failed for {name}: {exc}")
    return results


# ==============================================================================
# Circular overlay
# ==============================================================================
class CircularOverlay(QWidget):
    command_toggled = Signal()
    files_dropped = Signal(list)
    stop_requested = Signal()
    models_requested = Signal()
    rescan_requested = Signal()
    quit_requested = Signal()

    def __init__(self, radius: int = 34, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._radius = radius
        self._color = COLOR_IDLE
        self._glyph = "🍁"
        self._angle = 0
        self._spinning = False
        self._pulse = 1.0
        self._state_name = "IDLE"

        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        d = radius * 2
        self.resize(d, d)
        self._position_top_center()
        self.setMask(QRegion(QRect(0, 0, d, d), QRegion.Ellipse))
        self.setAcceptDrops(True)
        self.setToolTip("Ember — click to command • drag .gguf to install")

        # pulse animation
        self._anim = QPropertyAnimation(self, b"pulse")
        self._anim.setDuration(1300)
        self._anim.setStartValue(0.72)
        self._anim.setEndValue(1.0)
        self._anim.setLoopCount(-1)
        self._anim.setEasingCurve(QEasingCurve.InOutSine)
        self._anim.start()

        # spinner timer
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(40)

    # ---- Qt property for pulse ----
    def _get_pulse(self) -> float:
        return self._pulse

    def _set_pulse(self, v: float) -> None:
        self._pulse = v
        self.update()

    pulse = Property(float, _get_pulse, _set_pulse)

    # ---- layout ----
    def _position_top_center(self) -> None:
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        x = geo.x() + geo.width() // 2 - self._radius
        y = geo.y() + 12
        self.move(x, y)

    def _tick(self) -> None:
        if self._spinning:
            self._angle = (self._angle + 12) % 360
            self.update()

    # ---- state API ----
    def set_state(self, state_name: str, status: Optional[dict] = None) -> None:
        self._state_name = state_name
        self._glyph = GLYPH_BY_STATE.get(state_name, "🍁")
        if state_name in ("LOADING", "SWITCHING"):
            self._color = COLOR_ORCH
            self._spinning = True
        elif state_name == "ORCHESTRATOR_ACTIVE":
            self._color = COLOR_ORCH
            self._spinning = False
        elif state_name == "CODER_ACTIVE":
            self._color = COLOR_CODER
            self._spinning = False
        elif state_name == "BACKUP_ACTIVE":
            self._color = COLOR_BACKUP
            self._spinning = False
        elif state_name == "ERROR":
            self._color = COLOR_ERROR
            self._spinning = False
        else:  # IDLE
            self._color = COLOR_IDLE
            self._spinning = False

        tip = SHORT_LABEL.get(state_name, state_name)
        if status:
            off = status.get("offload_mode")
            slot = status.get("current_slot")
            if off:
                tip += f" • {off} offload"
            if slot:
                tip += f" • {slot}"
            if status.get("last_error"):
                tip += f" • {status['last_error']}"
        self.setToolTip(tip)
        self.update()

    def set_agent_state(self, label: str) -> None:
        """Agent-level feedback: THINKING / ACTING / IDLE."""
        if label in ("THINKING", "ACTING", "RECOVERING"):
            self._spinning = True
        elif label.startswith("IDLE"):
            self._spinning = False
        self.update()

    def show_listening(self, on: bool) -> None:
        self._spinning = on
        self.update()

    # ---- painting ----
    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        cx = self.width() // 2
        cy = self.height() // 2
        r = int((self._radius - 4) * self._pulse)

        # body
        p.setBrush(self._color)
        p.setPen(Qt.NoPen)
        p.drawEllipse(cx - r, cy - r, r * 2, r * 2)

        # spinner ring
        if self._spinning:
            p.setPen(QPen(COLOR_LIGHT, 3))
            p.drawArc(cx - r + 4, cy - r + 4, (r - 4) * 2, (r - 4) * 2,
                      int(self._angle) * 16, 90 * 16)

        # inner ring
        p.setPen(QPen(COLOR_LIGHT, 2, Qt.SolidLine))
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(cx - r + 6, cy - r + 6, (r - 6) * 2, (r - 6) * 2)

        # glyph / label
        p.setPen(COLOR_TEXT if self._state_name != "ERROR" else COLOR_LIGHT)
        font = QFont("Segoe UI", 11, QFont.Bold)
        p.setFont(font)
        p.drawText(self.rect(), Qt.AlignCenter, self._glyph)

    # ---- interaction ----
    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self.command_toggled.emit()

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        if event.mimeData().hasUrls() and any(
            u.toLocalFile().lower().endswith(".gguf")
            for u in event.mimeData().urls()
        ):
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        paths = [u.toLocalFile() for u in event.mimeData().urls()]
        self.files_dropped.emit(paths)
        event.acceptProposedAction()

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        """Right-click menu on the circle (Models / Rescan / Stop / Quit)."""
        menu = QMenu(self)
        menu.addAction("Command input (Ctrl+PageUp)", self.command_toggled.emit)
        menu.addAction("Models…", self.models_requested.emit)
        menu.addAction("Rescan ./models/", self.rescan_requested.emit)
        menu.addSeparator()
        menu.addAction("Stop task + hide", self.stop_requested.emit)
        menu.addAction("Quit Water Flow", self.quit_requested.emit)
        menu.exec(event.globalPos())


# ==============================================================================
# Command bubble
# ==============================================================================
class CommandBubble(QWidget):
    submitted = Signal(str)

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._esc_count = 0
        self._esc_timer = QTimer(self)
        self._esc_timer.setSingleShot(True)
        self._esc_timer.timeout.connect(lambda: setattr(self, "_esc_count", 0))

        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.resize(420, 150)

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)

        self.input = QLineEdit()
        self.input.setPlaceholderText("Tell Ember what to do… (voice coming soon)")
        self.input.returnPressed.connect(self._send)
        self.input.setStyleSheet(
            "QLineEdit{background:rgba(28,20,10,0.92);color:#fff6e8;"
            "border:1px solid #E8A33D;border-radius:10px;padding:8px 10px;font-size:13px;}"
        )
        root.addWidget(self.input)

        self.output = QTextEdit()
        self.output.setReadOnly(True)
        self.output.setMaximumHeight(70)
        self.output.setStyleSheet(
            "QTextEdit{background:rgba(28,20,10,0.85);color:#ffe9c7;"
            "border:1px solid #5a4326;border-radius:10px;padding:6px;font-size:12px;}"
        )
        root.addWidget(self.output)

        row = QHBoxLayout()
        self.send_btn = QPushButton("Send")
        self.send_btn.clicked.connect(self._send)
        self.voice_btn = QPushButton("🎤 Voice (soon)")
        self.voice_btn.setEnabled(False)
        row.addWidget(self.send_btn)
        row.addWidget(self.voice_btn)
        row.addStretch(1)
        root.addLayout(row)

        self._position_under_overlay()

    def _position_under_overlay(self) -> None:
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        x = geo.x() + geo.width() // 2 - self.width() // 2
        y = geo.y() + 12 + 70
        self.move(x, y)

    def showEvent(self, event) -> None:  # noqa: N802
        self.input.setFocus()
        self.input.clear()
        super().showEvent(event)

    def set_reply(self, text: str) -> None:
        self.output.setPlainText(text)

    def _send(self) -> None:
        text = self.input.text().strip()
        if text:
            self.submitted.emit(text)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key_Escape:
            self._esc_count += 1
            self._esc_timer.start(600)
            if self._esc_count >= 2:
                self._esc_count = 0
                # Stop active task + hide (parent overlay handles)
                if hasattr(self, "on_stop"):
                    self.on_stop()
                self.hide()
            else:
                self.hide()
        else:
            super().keyPressEvent(event)


# ==============================================================================
# Sticky note
# ==============================================================================
class StickyNote(QWidget):
    def __init__(self, text: str, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._drag_pos = None
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.resize(220, 150)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)

        bar = QHBoxLayout()
        title = QLabel("🍁 Ember note")
        title.setStyleSheet("color:#3a2a12;font-weight:bold;font-size:12px;")
        close = QPushButton("×")
        close.setFixedSize(20, 20)
        close.clicked.connect(self.close)
        bar.addWidget(title)
        bar.addStretch(1)
        bar.addWidget(close)
        root.addLayout(bar)

        body = QTextEdit()
        body.setPlainText(text)
        body.setReadOnly(True)
        body.setStyleSheet(
            "QTextEdit{background:rgba(255,243,205,0.96);color:#3a2a12;"
            "border-radius:8px;padding:6px;font-size:12px;}"
        )
        root.addWidget(body)

        screen = QApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            import random
            self.move(
                geo.x() + random.randint(40, max(60, geo.width() - 260)),
                geo.y() + random.randint(120, 260),
            )

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.pos()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._drag_pos is not None and event.buttons() & Qt.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_pos)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        self._drag_pos = None
        super().mouseReleaseEvent(event)


# ==============================================================================
# Models panel
# ==============================================================================
class ModelsPanel(QWidget):
    rescan_requested = Signal()
    assign_requested = Signal(str, str)  # slot, path

    def __init__(self, manager, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.manager = manager
        self.setWindowTitle("Ember — Models")
        self.setWindowFlags(Qt.Window | Qt.WindowStaysOnTopHint)
        self.resize(560, 420)
        self.setStyleSheet(
            "QWidget{background:#1c140a;color:#fff6e8;font-family:'Segoe UI';}"
            "QLabel{font-size:12px;} QComboBox,QPushButton{background:#2c2012;"
            "border:1px solid #5a4326;border-radius:6px;padding:4px 8px;}"
            "QPushButton:hover{background:#3a2a16;}"
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)

        title = QLabel("Model Slots")
        title.setStyleSheet("font-size:16px;font-weight:bold;color:#E8A33D;")
        root.addWidget(title)

        self.warn = QLabel("")
        self.warn.setStyleSheet("color:#E35D5D;font-size:11px;")
        self.warn.setWordWrap(True)
        root.addWidget(self.warn)

        self.slot_widgets: Dict[str, dict] = {}
        for slot in ("orchestrator", "coder", "backup"):
            box = QFrame()
            box.setFrameShape(QFrame.StyledPanel)
            box.setStyleSheet("QFrame{border:1px solid #5a4326;border-radius:8px;padding:6px;}")
            v = QVBoxLayout(box)
            name = QLabel(slot.capitalize())
            name.setStyleSheet("font-weight:bold;color:#7FB069;")
            status = QLabel("status: —")
            path = QLabel("path: —")
            size = QLabel("size: —")
            combo = QComboBox()
            combo.addItem("(auto / none)")
            combo.currentTextChanged.connect(
                lambda txt, s=slot: self._on_combo(s, txt)
            )
            v.addWidget(name)
            v.addWidget(status)
            v.addWidget(path)
            v.addWidget(size)
            v.addWidget(combo)
            root.addWidget(box)
            self.slot_widgets[slot] = {
                "status": status, "path": path, "size": size, "combo": combo,
            }

        row = QHBoxLayout()
        self.rescan_btn = QPushButton("Rescan ./models/")
        self.rescan_btn.clicked.connect(self.rescan_requested.emit)
        self.open_folder = QPushButton("Open models folder")
        self.open_folder.clicked.connect(self._open_folder)
        row.addWidget(self.rescan_btn)
        row.addWidget(self.open_folder)
        row.addStretch(1)
        root.addLayout(row)

        self.refresh()

    # drag-drop of .gguf directly onto the panel
    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        if event.mimeData().hasUrls() and any(
            u.toLocalFile().lower().endswith(".gguf")
            for u in event.mimeData().urls()
        ):
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        paths = [u.toLocalFile() for u in event.mimeData().urls()]
        copy_model_files(paths, self.manager.config.get("model_dir", "models"))
        self.rescan_requested.emit()
        event.acceptProposedAction()

    def _open_folder(self) -> None:
        folder = self.manager.config.get("model_dir", "models")
        os.makedirs(folder, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.abspath(folder)))

    def _on_combo(self, slot: str, text: str) -> None:
        if text in ("(auto / none)", ""):
            return
        # find path by name
        for d in self.manager.discovered:
            if d["name"] == text:
                self.assign_requested.emit(slot, d["path"])
                return

    def refresh(self) -> None:
        st = self.manager.get_status()
        # warnings (duplicates / missing)
        warns = []
        for dup in st.get("duplicates", []):
            warns.append(
                f"Duplicate ignored: kept '{dup['kept']}'; ignored "
                f"{', '.join(dup['ignored'])}"
            )
        for w in st.get("warnings", []):
            warns.append(w)
        for slot in ("orchestrator", "coder", "backup"):
            if not st["slot_paths"].get(slot):
                warns.append(f"Missing model for slot: {slot}")
        self.warn.setText("\n".join(warns) if warns else "All slots resolved.")

        # populate combos from discovered files + unassigned
        choices = list(self.manager.discovered)
        choices += list(self.manager.unassigned)
        names = sorted({c["name"] for c in choices})
        for slot in ("orchestrator", "coder", "backup"):
            w = self.slot_widgets[slot]
            combo = w["combo"]
            combo.blockSignals(True)
            combo.clear()
            combo.addItem("(auto / none)")
            for n in names:
                combo.addItem(n)
            combo.blockSignals(False)

            path = st["slot_paths"].get(slot, "")
            if path:
                w["status"].setText(
                    "status: "
                    + ("LOADED" if st["current_slot"] == slot else "sleeping")
                )
                w["status"].setStyleSheet(
                    "color:" + ("#7FB069" if st["current_slot"] == slot else "#E8A33D")
                    + ";"
                )
                w["path"].setText(f"path: {path}")
                size_h = next(
                    (c.get("size_human", "") for c in self.manager.discovered
                     if c["path"] == path), ""
                )
                w["size"].setText(f"size: {size_h or '?'}")
                # select matching combo entry
                idx = combo.findText(os.path.basename(path))
                if idx >= 0:
                    combo.setCurrentIndex(idx)
            else:
                w["status"].setText("status: empty")
                w["status"].setStyleSheet("color:#E35D5D;")
                w["path"].setText("path: —")
                w["size"].setText("size: —")
