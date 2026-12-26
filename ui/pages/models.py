"""Models page: role cards, manual assignment, load/test, async import."""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from core.storage import open_path
from ui.overlay import ModelImportRunner, show_toast
from ui.theme import app_icon

_SLOTS = ("orchestrator", "coder", "backup", "vision")
_SLOT_TITLES = {
    "orchestrator": "Orchestrator · General",
    "coder": "Coder · Programming & Blender",
    "backup": "Backup · Second opinion & recovery",
    "vision": "Vision · Optional (disabled by default)",
}
_EXPECTED = {
    "orchestrator": "Qwen2.5-7B-Instruct-Q4_K_M.gguf",
    "coder": "Qwen2.5-Coder-7B-Instruct-Q4_K_M.gguf",
    "backup": "Phi-3.5-mini-instruct-Q4_K_M.gguf",
    "vision": "a vision GGUF such as llava-… (optional)",
}
_VRAM_BYTES = 6 * 1024 ** 3


def _fit_label(record: Optional[Dict]) -> str:
    if not record:
        return "No file assigned."
    size = int(record.get("size") or 0)
    human = str(record.get("size_human") or "")
    if size <= 0:
        return human
    if size <= _VRAM_BYTES:
        return f"{human} — fits 6 GB VRAM (may partially offload)."
    return f"{human} — larger than 6 GB VRAM; Ember will offload fewer layers."


class ModelsPage(QWidget):
    """Model role cards with badges, assignment, load/test and import."""

    load_requested = Signal(str)
    unload_requested = Signal()
    test_requested = Signal(str)
    rescan_requested = Signal()
    assign_requested = Signal(str, str)
    vision_toggled = Signal(bool)
    import_finished = Signal(list)

    def __init__(self, manager, paths, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.manager = manager
        self.paths = paths
        self.import_runner = ModelImportRunner(self)
        self.import_runner.progress.connect(self._on_import_progress)
        self.import_runner.finished.connect(self._on_import_finished)
        self.import_runner.failed.connect(lambda msg: show_toast(f"Import failed: {msg}", "error"))
        self.setAcceptDrops(True)
        self._cards: Dict[str, Dict] = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 14, 18, 14)
        root.setSpacing(10)
        header = QHBoxLayout()
        title = QLabel("Models", self)
        title.setObjectName("Heading")
        header.addWidget(title)
        header.addStretch(1)
        self.import_btn = QPushButton("Import .gguf…", self)
        self.import_btn.setIcon(app_icon("download"))
        self.import_btn.clicked.connect(self._pick_import_files)
        header.addWidget(self.import_btn)
        self.rescan_btn = QPushButton("Rescan", self)
        self.rescan_btn.setIcon(app_icon("refresh"))
        self.rescan_btn.clicked.connect(lambda: self.rescan_requested.emit())
        header.addWidget(self.rescan_btn)
        self.folder_btn = QPushButton("Open models folder", self)
        self.folder_btn.setIcon(app_icon("folder"))
        self.folder_btn.clicked.connect(lambda: open_path(self._model_dir_text()))
        header.addWidget(self.folder_btn)
        root.addLayout(header)

        hint = QLabel(
            "Only one 7B model lives in VRAM at a time — loading another safely "
            "unloads the first. Drag .gguf files onto this page (or the desktop orb) to import. "
            "Non-GGUF files are never loaded.",
            self,
        )
        hint.setObjectName("Dim")
        hint.setWordWrap(True)
        root.addWidget(hint)

        self.progress_bar = QProgressBar(self)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(False)
        root.addWidget(self.progress_bar)
        self.progress_label = QLabel("", self)
        self.progress_label.setObjectName("Dim")
        self.progress_label.setWordWrap(True)
        root.addWidget(self.progress_label)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        body = QWidget(scroll)
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(2, 2, 2, 2)
        body_layout.setSpacing(10)
        for slot in _SLOTS:
            body_layout.addWidget(self._make_card(slot))
        self.warnings_label = QLabel("", body)
        self.warnings_label.setObjectName("Dim")
        self.warnings_label.setWordWrap(True)
        body_layout.addWidget(self.warnings_label)
        body_layout.addStretch(1)
        scroll.setWidget(body)
        root.addWidget(scroll, 1)

        self.refresh()

    # ------------------------------------------------------------------ #
    def _model_dir_text(self) -> str:
        try:
            status = self.manager.get_status()
            return str(status.get("model_dir_path") or Path.cwd() / "models")
        except Exception:  # noqa: BLE001
            value = str(self.manager.config.get("model_dir") or "models")
            path = Path(value)
            return str(path if path.is_absolute() else Path.cwd() / path)

    def _make_card(self, slot: str) -> QFrame:
        card = QFrame()
        card.setObjectName("Card")
        card.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        layout = QVBoxLayout(card)

        top = QHBoxLayout()
        name = QLabel(_SLOT_TITLES[slot], card)
        name.setObjectName("Subheading")
        top.addWidget(name)
        badge = QLabel("—", card)
        badge.setObjectName("Dim")
        top.addWidget(badge)
        top.addStretch(1)
        layout.addLayout(top)

        expected = QLabel(f"Expected: {_EXPECTED[slot]}", card)
        expected.setObjectName("Dim")
        expected.setWordWrap(True)
        layout.addWidget(expected)

        path_label = QLabel("", card)
        path_label.setWordWrap(True)
        path_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(path_label)

        fit_label = QLabel("", card)
        fit_label.setObjectName("Dim")
        layout.addWidget(fit_label)

        assign_row = QHBoxLayout()
        assign_row.addWidget(QLabel("File", card))
        combo = QComboBox(card)
        combo.currentTextChanged.connect(
            lambda text, s=slot: self._combo_changed(s, text)
        )
        assign_row.addWidget(combo, 1)
        layout.addLayout(assign_row)

        button_row = QHBoxLayout()
        load_btn = QPushButton("Load", card)
        load_btn.setObjectName("Primary")
        load_btn.clicked.connect(lambda _c=False, s=slot: self.load_requested.emit(s))
        button_row.addWidget(load_btn)
        test_btn = QPushButton("Test speed", card)
        test_btn.clicked.connect(lambda _c=False, s=slot: self.test_requested.emit(s))
        button_row.addWidget(test_btn)
        unload_btn = QPushButton("Unload", card)
        unload_btn.clicked.connect(lambda: self.unload_requested.emit())
        button_row.addWidget(unload_btn)
        button_row.addStretch(1)
        extra: Optional[QWidget] = None
        if slot == "vision":
            check = QCheckBox("Enable vision slot", card)
            check.toggled.connect(lambda on: self.vision_toggled.emit(bool(on)))
            button_row.addWidget(check)
            extra = check
        layout.addLayout(button_row)

        result_label = QLabel("", card)
        result_label.setObjectName("Dim")
        result_label.setWordWrap(True)
        layout.addWidget(result_label)

        self._cards[slot] = {
            "badge": badge,
            "path": path_label,
            "fit": fit_label,
            "combo": combo,
            "load": load_btn,
            "test": test_btn,
            "result": result_label,
            "vision_check": extra,
        }
        return card

    # ------------------------------------------------------------------ #
    def refresh(self, status: Optional[Dict] = None) -> None:
        try:
            status = status or self.manager.get_status()
        except Exception:  # noqa: BLE001
            status = {}
        slot_paths: Dict[str, str] = dict(status.get("slot_paths") or {})
        discovered: List[Dict] = list(status.get("discovered") or [])
        current_slot = status.get("current_slot")
        by_name = {str(r.get("name") or ""): r for r in discovered}
        valid_names = [str(r.get("name")) for r in discovered if r.get("valid")]

        for slot in _SLOTS:
            widgets = self._cards[slot]
            assigned = str(slot_paths.get(slot) or "")
            assigned_name = Path(assigned).name if assigned else ""
            record = by_name.get(assigned_name)
            enabled = True
            try:
                enabled = bool(self.manager.slot_enabled(slot))
            except Exception:  # noqa: BLE001
                enabled = slot != "vision"

            if slot == "vision" and not enabled:
                badge = "DISABLED"
            elif not assigned:
                badge = "MISSING"
            elif record is not None and not record.get("valid"):
                badge = "INVALID"
            elif current_slot == slot:
                badge = "▶ AWAKE"
            else:
                badge = "SLEEPING"
            widgets["badge"].setText(badge)
            widgets["path"].setText(assigned or f"No {_SLOT_TITLES[slot].split('·')[0].strip()} model assigned yet.")
            widgets["fit"].setText(_fit_label(record if record and record.get("valid") else None))

            combo: QComboBox = widgets["combo"]
            combo.blockSignals(True)
            combo.clear()
            combo.addItem("(auto — none assigned)", "")
            for name in valid_names:
                combo.addItem(name, name)
            # Restore current selection (by data, falling back to text).
            index = combo.findData(assigned_name) if assigned_name else 0
            if index < 0:
                index = combo.findText(assigned_name)
            combo.setCurrentIndex(index if index >= 0 else 0)
            combo.setEnabled(bool(valid_names))
            combo.blockSignals(False)

            widgets["load"].setEnabled(bool(assigned) and enabled)
            widgets["test"].setEnabled(bool(assigned) and enabled)
            if widgets["vision_check"] is not None:
                widgets["vision_check"].blockSignals(True)
                widgets["vision_check"].setChecked(enabled)
                widgets["vision_check"].blockSignals(False)

        warnings: List[str] = []
        for dup in status.get("duplicates") or []:
            if isinstance(dup, dict):
                warnings.append(
                    f"Duplicate: kept “{dup.get('kept')}”, ignored {', '.join(str(x) for x in dup.get('duplicates', []))}."
                )
        for invalid in status.get("invalid_files") or []:
            if isinstance(invalid, dict):
                warnings.append(f"Invalid (not loaded): {invalid.get('name')} — {invalid.get('error')}")
        for name in status.get("unassigned") or []:
            warnings.append(f"Found but unassigned: {name}")
        for warning in status.get("warnings") or []:
            warnings.append(str(warning))
        if status.get("last_error"):
            warnings.append(f"Last error: {status.get('last_error')}")
        self.warnings_label.setText("\n".join(warnings))

    def set_test_result(self, slot: str, text: str) -> None:
        widgets = self._cards.get(slot)
        if widgets is not None:
            widgets["result"].setText(text)

    def set_load_progress(self, payload: Dict) -> None:
        if not payload:
            return
        percent = payload.get("percent")
        label = str(payload.get("label") or payload.get("message") or payload.get("stage") or "")
        if payload.get("slot"):
            label = f"[{payload.get('slot')}] {label}".strip()
        if isinstance(percent, (int, float)):
            self.progress_bar.setVisible(True)
            self.progress_bar.setValue(max(0, min(100, int(percent))))
        elif payload.get("done") or payload.get("finished"):
            self.progress_bar.setVisible(False)
            self.progress_bar.setValue(0)
        if label:
            self.progress_label.setText(label)

    # ------------------------------------------------------------------ #
    def _combo_changed(self, slot: str, text: str) -> None:
        combo = self._cards[slot]["combo"]
        data = combo.currentData()
        chosen = str(data or "")
        if not chosen or text.startswith("(auto"):
            chosen = ""
        try:
            current = str((self.manager.get_status().get("slot_paths") or {}).get(slot) or "")
        except Exception:  # noqa: BLE001
            current = ""
        current_name = Path(current).name if current else ""
        if chosen == current_name:
            return
        self.assign_requested.emit(slot, chosen)

    def _pick_import_files(self) -> None:
        chosen, _ = QFileDialog.getOpenFileNames(
            self, "Import model files", "", "GGUF models (*.gguf);;All files (*.*)"
        )
        if chosen:
            self.start_import([str(p) for p in chosen])

    def start_import(self, paths: List[str]) -> bool:
        ggufs = [p for p in paths if p.lower().endswith(".gguf")]
        if not ggufs:
            show_toast("Only .gguf model files can be imported.", "warning")
            return False
        return self.import_runner.start(ggufs, self._model_dir_text())

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:  # noqa: N802
        paths = [url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()]
        if paths:
            self.start_import(paths)
            event.acceptProposedAction()

    def _on_import_progress(self, payload: Dict) -> None:
        self.set_load_progress(payload)
        if not self.progress_bar.isVisible():
            self.progress_bar.setVisible(True)
            self.progress_bar.setRange(0, 0)  # busy/indeterminate until percent arrives
        if payload.get("done") or payload.get("finished"):
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setVisible(False)

    def _on_import_finished(self, results: list) -> None:
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setVisible(False)
        self.import_finished.emit(list(results or []))
        self.refresh()
