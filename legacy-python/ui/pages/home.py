"""Home page: chat transcript, quick chips, routing reason, composer."""

from __future__ import annotations

from typing import Dict, Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ui.theme import app_icon

_QUICK_CHIPS = [
    ("Say hello", "Say hello, Ember."),
    ("Note", "note to self: "),
    ("What's on my screen?", "Look at my screen and tell me what you see and what I should do next."),
    ("Code mode", "Ember, code mode. "),
    ("Second opinion", "Ember, second opinion: "),
    ("Blender script", "Write and run a Blender Python script that creates a spinning torus and renders one frame."),
]


def _card(parent: Optional[QWidget] = None) -> QFrame:
    frame = QFrame(parent)
    frame.setObjectName("Card")
    frame.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
    return frame


def _body_label(text: str, parent: Optional[QWidget] = None) -> QLabel:
    label = QLabel(text, parent)
    label.setWordWrap(True)
    label.setTextInteractionFlags(Qt.TextSelectableByMouse)
    label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
    return label


class HomePage(QWidget):
    """Chat home: streaming replies, tool cards, quick mode/state chips."""

    submitted = Signal(str)
    stop_requested = Signal()
    open_models_requested = Signal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._stream_label: Optional[QLabel] = None
        self._stream_text = ""
        self._models_banner: Optional[QFrame] = None

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 14, 18, 14)
        root.setSpacing(10)

        title_row = QHBoxLayout()
        title = QLabel("Home", self)
        title.setObjectName("Heading")
        title_row.addWidget(title)
        title_row.addStretch(1)
        self.status_label = QLabel("", self)
        self.status_label.setObjectName("Dim")
        title_row.addWidget(self.status_label)
        self.clear_btn = QPushButton("Clear chat", self)
        self.clear_btn.clicked.connect(self.clear_chat)
        title_row.addWidget(self.clear_btn)
        root.addLayout(title_row)

        self.routing_label = QLabel(
            "Routing: Ember picks a model per task — try “Ember, code mode” or “second opinion”.",
            self,
        )
        self.routing_label.setObjectName("Dim")
        self.routing_label.setWordWrap(True)
        root.addWidget(self.routing_label)

        self._models_banner = _card(self)
        banner_layout = QHBoxLayout(self._models_banner)
        banner_layout.addWidget(
            _body_label(
                "No model is loaded yet. Drop GGUF files into the models folder "
                "(or drag them onto the desktop orb) and open the Models page.",
                self._models_banner,
            )
        )
        open_btn = QPushButton("Open Models", self._models_banner)
        open_btn.setIcon(app_icon("models"))
        open_btn.setObjectName("Primary")
        open_btn.clicked.connect(lambda: self.open_models_requested.emit())
        banner_layout.addWidget(open_btn)
        root.addWidget(self._models_banner)

        # Transcript ---------------------------------------------------- #
        self.scroll = QScrollArea(self)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.transcript = QWidget(self.scroll)
        self.transcript_layout = QVBoxLayout(self.transcript)
        self.transcript_layout.setContentsMargins(2, 2, 2, 2)
        self.transcript_layout.setSpacing(8)
        self.transcript_layout.addStretch(1)
        self.scroll.setWidget(self.transcript)
        root.addWidget(self.scroll, 1)

        self._add_system_card(
            "Welcome to Water Flow 🍁 Ask Ember to do something on this PC, "
            "or press Ctrl+Alt+Space anywhere and type. Risky actions always "
            "ask you first — nothing runs without your approval."
        )

        # Quick chips --------------------------------------------------- #
        chip_row = QHBoxLayout()
        chip_row.setSpacing(6)
        for label, prompt in _QUICK_CHIPS:
            chip = QPushButton(label, self)
            chip.clicked.connect(lambda _checked=False, p=prompt: self._chip_clicked(p))
            chip_row.addWidget(chip)
        self.stop_chip = QPushButton("Stop", self)
        self.stop_chip.setObjectName("Danger")
        self.stop_chip.setIcon(app_icon("stop", color="#E35D5D"))
        self.stop_chip.clicked.connect(lambda: self.stop_requested.emit())
        self.stop_chip.setEnabled(False)
        chip_row.addWidget(self.stop_chip)
        chip_row.addStretch(1)
        root.addLayout(chip_row)

        # Composer ------------------------------------------------------ #
        composer = QHBoxLayout()
        self.input = QPlainTextEdit(self)
        self.input.setPlaceholderText(
            "Ask Ember…  (Enter sends, Shift+Enter adds a line)"
        )
        self.input.setMaximumHeight(84)
        composer.addWidget(self.input, 1)
        self.send_btn = QPushButton("Send", self)
        self.send_btn.setObjectName("Primary")
        self.send_btn.setIcon(app_icon("send", color="#1C140A"))
        self.send_btn.clicked.connect(self._send)
        composer.addWidget(self.send_btn)
        root.addLayout(composer)

    # ------------------------------------------------------------------ #
    # Composer behaviour
    # ------------------------------------------------------------------ #
    def _chip_clicked(self, prompt: str) -> None:
        text = prompt
        if text.endswith(" "):
            self.input.setPlainText(text)
            self.input.setFocus()
            self.input.moveCursor(self.input.textCursor().End)
            return
        self.submitted.emit(text)

    def _send(self) -> None:
        text = self.input.toPlainText().strip()
        if not text:
            return
        self.input.clear()
        self.submitted.emit(text)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) and not (
            event.modifiers() & Qt.ShiftModifier
        ):
            if self.input.hasFocus():
                self._send()
                event.accept()
                return
        super().keyPressEvent(event)

    def focus_input(self) -> None:
        self.input.setFocus()

    # ------------------------------------------------------------------ #
    # Transcript rendering (called by MainWindow from worker signals)
    # ------------------------------------------------------------------ #
    def _insert_card(self, frame: QFrame) -> None:
        self.transcript_layout.insertWidget(self.transcript_layout.count() - 1, frame)
        self._scroll_to_bottom()

    def _scroll_to_bottom(self) -> None:
        bar = self.scroll.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _add_system_card(self, text: str) -> None:
        frame = _card(self.transcript)
        layout = QVBoxLayout(frame)
        layout.addWidget(_body_label(text, frame))
        self._insert_card(frame)

    def append_user(self, text: str) -> None:
        frame = _card(self.transcript)
        frame.setStyleSheet("QFrame#Card { border-color: #E8A33D; }")
        layout = QVBoxLayout(frame)
        head = QLabel("You", frame)
        head.setObjectName("Subheading")
        layout.addWidget(head)
        layout.addWidget(_body_label(text, frame))
        self._insert_card(frame)

    def begin_assistant(self) -> None:
        frame = _card(self.transcript)
        layout = QVBoxLayout(frame)
        head = QLabel("Ember", frame)
        head.setObjectName("Subheading")
        layout.addWidget(head)
        self._stream_label = _body_label("…", frame)
        layout.addWidget(self._stream_label)
        self._stream_text = ""
        self._insert_card(frame)

    def append_stream(self, text: str) -> None:
        if self._stream_label is None:
            self.begin_assistant()
        if not text:
            return
        self._stream_text += text
        shown = self._stream_text if len(self._stream_text) <= 6000 else self._stream_text[-6000:]
        assert self._stream_label is not None
        self._stream_label.setText(shown)
        self._scroll_to_bottom()

    def finish_assistant(self, text: str) -> None:
        final_text = (text or "").strip() or self._stream_text.strip() or "(Ember returned no text.)"
        if self._stream_label is None:
            self.begin_assistant()
        assert self._stream_label is not None
        self._stream_label.setText(final_text)
        self._stream_label = None
        self._stream_text = ""
        self._scroll_to_bottom()

    def add_tool_card(self, title: str, body: str = "", kind: str = "info") -> None:
        frame = _card(self.transcript)
        if kind == "error":
            frame.setStyleSheet("QFrame#Card { border-color: #E35D5D; }")
        elif kind == "tool":
            frame.setStyleSheet("QFrame#Card { border-color: #7FB069; }")
        layout = QVBoxLayout(frame)
        head = QLabel(title, frame)
        head.setObjectName("Subheading")
        layout.addWidget(head)
        if body:
            label = _body_label(body, frame)
            label.setObjectName("Dim")
            layout.addWidget(label)
        self._insert_card(frame)

    def show_routing(self, decision: Optional[Dict]) -> None:
        if not decision:
            return
        slot = str(decision.get("slot") or "?")
        reason = str(decision.get("reason") or "")
        score = decision.get("coding_score")
        extra = ""
        if decision.get("explicit_override"):
            extra = " · explicit override"
        elif score:
            extra = f" · coding score {score}/{decision.get('threshold', 2)}"
        self.routing_label.setText(f"Routing → {slot.upper()}: {reason}{extra}")
        self.status_label.setText(slot.upper())

    # ------------------------------------------------------------------ #
    # State helpers
    # ------------------------------------------------------------------ #
    def set_busy(self, busy: bool, label: str = "") -> None:
        self.clear_btn.setEnabled(not busy)
        self.send_btn.setEnabled(not busy)
        self.stop_chip.setEnabled(busy)
        if busy:
            self.status_label.setText(label or "Working…")
        elif not self.status_label.text().startswith(("ORCHESTRATOR", "CODER", "BACKUP", "VISION")):
            self.status_label.setText("")

    def set_has_model(self, has_model: bool) -> None:
        if self._models_banner is not None:
            self._models_banner.setVisible(not has_model)

    def clear_chat(self) -> None:
        # Remove every card except the trailing stretch.
        while self.transcript_layout.count() > 1:
            item = self.transcript_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._stream_label = None
        self._stream_text = ""
        self._add_system_card(
            "New chat. Ask Ember to do something on this PC — risky actions "
            "will ask for your approval first."
        )
