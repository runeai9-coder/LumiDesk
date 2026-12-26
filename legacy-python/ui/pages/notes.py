"""Notes page: searchable card grid + editor, backed by SQLite storage."""

from __future__ import annotations

from typing import Dict, List, Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

_COLORS = ["amber", "leaf", "violet", "teal", "red"]
_COLOR_HEX = {
    "amber": "#E8A33D",
    "leaf": "#7FB069",
    "violet": "#8B93F8",
    "teal": "#56CCF2",
    "red": "#E35D5D",
}


class NotesPage(QWidget):
    """Grid of note cards with an editor pane.  Persists via ``Storage``."""

    notes_changed = Signal()
    sticky_requested = Signal(str)

    def __init__(self, storage, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.storage = storage
        self._notes: List[Dict] = []
        self._current_id: Optional[str] = None

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 14, 18, 14)
        root.setSpacing(10)

        header = QHBoxLayout()
        title = QLabel("Notes", self)
        title.setObjectName("Heading")
        header.addWidget(title)
        header.addStretch(1)
        self.search_edit = QLineEdit(self)
        self.search_edit.setPlaceholderText("Search notes…")
        self.search_edit.setMaximumWidth(260)
        self.search_edit.textChanged.connect(lambda _t: self._rebuild_cards())
        header.addWidget(self.search_edit)
        self.new_btn = QPushButton("New note", self)
        self.new_btn.setObjectName("Primary")
        self.new_btn.clicked.connect(self.new_note)
        header.addWidget(self.new_btn)
        root.addLayout(header)

        splitter = QSplitter(Qt.Horizontal, self)

        # Card grid ----------------------------------------------------- #
        self.scroll = QScrollArea(splitter)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.grid_host = QWidget(self.scroll)
        self.grid = QGridLayout(self.grid_host)
        self.grid.setContentsMargins(4, 4, 4, 4)
        self.grid.setSpacing(10)
        self.scroll.setWidget(self.grid_host)
        splitter.addWidget(self.scroll)

        # Editor -------------------------------------------------------- #
        editor = QFrame(splitter)
        editor.setObjectName("Card")
        editor_layout = QVBoxLayout(editor)
        editor_title = QLabel("Editor", editor)
        editor_title.setObjectName("Subheading")
        editor_layout.addWidget(editor_title)
        self.editor = QPlainTextEdit(editor)
        self.editor.setPlaceholderText("Write a note…  Tip: ask Ember “note to self: …” from Home.")
        editor_layout.addWidget(self.editor, 1)

        option_row = QHBoxLayout()
        option_row.addWidget(QLabel("Colour", editor))
        self.color_combo = QComboBox(editor)
        self.color_combo.addItems(_COLORS)
        option_row.addWidget(self.color_combo)
        self.pin_check = QCheckBox("Pin", editor)
        option_row.addWidget(self.pin_check)
        option_row.addStretch(1)
        editor_layout.addLayout(option_row)

        self.updated_label = QLabel("", editor)
        self.updated_label.setObjectName("Dim")
        editor_layout.addWidget(self.updated_label)

        button_row = QHBoxLayout()
        self.save_btn = QPushButton("Save", editor)
        self.save_btn.setObjectName("Primary")
        self.save_btn.clicked.connect(self.save_current)
        button_row.addWidget(self.save_btn)
        self.sticky_btn = QPushButton("Show as sticky", editor)
        self.sticky_btn.clicked.connect(self._show_sticky)
        button_row.addWidget(self.sticky_btn)
        self.delete_btn = QPushButton("Delete", editor)
        self.delete_btn.setObjectName("Danger")
        self.delete_btn.clicked.connect(self.delete_current)
        button_row.addWidget(self.delete_btn)
        button_row.addStretch(1)
        editor_layout.addLayout(button_row)
        splitter.addWidget(editor)
        splitter.setSizes([620, 420])
        root.addWidget(splitter, 1)

        self.refresh()

    # ------------------------------------------------------------------ #
    # Data
    # ------------------------------------------------------------------ #
    def refresh(self) -> None:
        try:
            self._notes = list(self.storage.list_notes())
        except Exception:  # noqa: BLE001 - storage may be unavailable in tests
            self._notes = []
        self._rebuild_cards()
        if self._current_id is None and self._notes:
            self._load_note(self._notes[0])

    def _filtered(self) -> List[Dict]:
        query = self.search_edit.text().strip().lower()
        if not query:
            return self._notes
        return [n for n in self._notes if query in str(n.get("text", "")).lower()]

    def _rebuild_cards(self) -> None:
        while self.grid.count():
            item = self.grid.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        notes = self._filtered()
        if not notes:
            empty = QLabel("No notes yet. Create one, or ask Ember: “note to self: …”.", self.grid_host)
            empty.setObjectName("Dim")
            empty.setWordWrap(True)
            self.grid.addWidget(empty, 0, 0)
            return
        columns = 2
        for index, note in enumerate(notes):
            card = self._make_card(note)
            self.grid.addWidget(card, index // columns, index % columns)
        for col in range(columns):
            self.grid.setColumnStretch(col, 1)

    def _make_card(self, note: Dict) -> QFrame:
        card = QFrame(self.grid_host)
        card.setObjectName("Card")
        card.setCursor(Qt.PointingHandCursor)
        card.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        colour = _COLOR_HEX.get(str(note.get("color") or "amber"), "#E8A33D")
        card.setStyleSheet(f"QFrame#Card {{ border-left: 6px solid {colour}; }}")
        layout = QVBoxLayout(card)
        text = str(note.get("text") or "")
        preview = text if len(text) <= 220 else text[:220] + "…"
        body = QLabel(preview, card)
        body.setWordWrap(True)
        layout.addWidget(body)
        meta = QLabel(
            f"{'📌 ' if note.get('pinned') else ''}{str(note.get('updated_at') or '')[:16].replace('T', ' ')}",
            card,
        )
        meta.setObjectName("Dim")
        layout.addWidget(meta)
        note_id = str(note.get("id") or "")
        card.mousePressEvent = lambda _event, nid=note_id: self._select(nid)  # type: ignore[assignment]
        return card

    # ------------------------------------------------------------------ #
    # Editor actions
    # ------------------------------------------------------------------ #
    def _select(self, note_id: str) -> None:
        for note in self._notes:
            if str(note.get("id")) == note_id:
                self._load_note(note)
                return

    def _load_note(self, note: Dict) -> None:
        self._current_id = str(note.get("id") or "") or None
        self.editor.setPlainText(str(note.get("text") or ""))
        colour = str(note.get("color") or "amber")
        index = self.color_combo.findText(colour)
        self.color_combo.setCurrentIndex(index if index >= 0 else 0)
        self.pin_check.setChecked(bool(note.get("pinned")))
        self.updated_label.setText(
            f"Updated {str(note.get('updated_at') or '')[:16].replace('T', ' ')}"
        )

    def new_note(self) -> None:
        self._current_id = None
        self.editor.clear()
        self.editor.setFocus()
        self.pin_check.setChecked(False)
        self.color_combo.setCurrentIndex(0)
        self.updated_label.setText("New note — press Save to keep it.")

    def save_current(self) -> None:
        text = self.editor.toPlainText().strip()
        if not text:
            return
        colour = self.color_combo.currentText() or "amber"
        pinned = self.pin_check.isChecked()
        try:
            if self._current_id:
                updated = self.storage.update_note(
                    self._current_id, text=text, color=colour, pinned=pinned
                )
            else:
                updated = self.storage.create_note(text, color=colour, pinned=pinned)
        except Exception:  # noqa: BLE001
            return
        if updated:
            self._current_id = str(updated.get("id") or self._current_id)
        self.refresh()
        self.notes_changed.emit()

    def delete_current(self) -> None:
        if not self._current_id:
            self.new_note()
            return
        try:
            self.storage.delete_note(self._current_id)
        except Exception:  # noqa: BLE001
            pass
        self._current_id = None
        self.editor.clear()
        self.refresh()
        self.notes_changed.emit()

    def _show_sticky(self) -> None:
        text = self.editor.toPlainText().strip()
        if text:
            self.sticky_requested.emit(text)
