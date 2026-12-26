"""Settings page: hotkeys, inference, theme, safety, paths, logs, reset."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QDoubleSpinBox,
    QVBoxLayout,
    QWidget,
)

from core.storage import open_path


def _group(title: str, parent: QWidget) -> tuple[QGroupBox, QFormLayout]:
    box = QGroupBox(title, parent)
    layout = QFormLayout(box)
    layout.setLabelAlignment(layout.labelAlignment())
    return box, layout


class SettingsPage(QWidget):
    """Edits the live config dict; Save persists atomically via the host."""

    settings_applied = Signal()
    reset_first_run_requested = Signal()
    clear_data_requested = Signal()

    def __init__(self, config: dict, paths, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.config = config
        self.paths = paths

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 14, 18, 14)
        root.setSpacing(10)
        header = QHBoxLayout()
        title = QLabel("Settings", self)
        title.setObjectName("Heading")
        header.addWidget(title)
        header.addStretch(1)
        self.save_btn = QPushButton("Save settings", self)
        self.save_btn.setObjectName("Primary")
        self.save_btn.clicked.connect(self._save)
        header.addWidget(self.save_btn)
        root.addLayout(header)
        hint = QLabel(
            "Changes apply immediately on Save and are stored in your AppData config. "
            "The model never auto-approves risky actions — that lock cannot be turned off.",
            self,
        )
        hint.setObjectName("Dim")
        hint.setWordWrap(True)
        root.addWidget(hint)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        body = QWidget(scroll)
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(2, 2, 2, 2)
        body_layout.setSpacing(12)

        # General / startup -------------------------------------------- #
        box, form = _group("General", body)
        self.startup_check = QCheckBox("Start Water Flow with Windows", box)
        form.addRow("", self.startup_check)
        self.animations_check = QCheckBox("Enable window animations", box)
        form.addRow("", self.animations_check)
        self.theme_combo = QComboBox(box)
        self.theme_combo.addItems(["dark", "light", "amber"])
        form.addRow("Theme", self.theme_combo)
        body_layout.addWidget(box)

        # Hotkeys ------------------------------------------------------- #
        box, form = _group("Hotkeys", body)
        self.hotkey_edit = QLineEdit(box)
        self.hotkey_edit.setPlaceholderText("ctrl+alt+space")
        form.addRow("Toggle orb / command", self.hotkey_edit)
        self.palette_edit = QLineEdit(box)
        self.palette_edit.setPlaceholderText("ctrl+k")
        form.addRow("Command palette", self.palette_edit)
        note = QLabel("Esc pressed twice quickly (or once while a task runs) stops Ember. Tray Stop always works.", box)
        note.setObjectName("Dim")
        note.setWordWrap(True)
        form.addRow("", note)
        body_layout.addWidget(box)

        # Inference ----------------------------------------------------- #
        box, form = _group("Inference (RTX 3050 6 GB)", body)
        self.n_ctx_spin = QSpinBox(box)
        self.n_ctx_spin.setRange(512, 8192)
        self.n_ctx_spin.setSingleStep(512)
        form.addRow("Context size (n_ctx)", self.n_ctx_spin)
        self.n_ctx_warn = QLabel("", box)
        self.n_ctx_warn.setObjectName("Dim")
        self.n_ctx_warn.setWordWrap(True)
        form.addRow("", self.n_ctx_warn)
        self.n_ctx_spin.valueChanged.connect(self._update_ctx_warning)
        self.gpu_layers_spin = QSpinBox(box)
        self.gpu_layers_spin.setRange(-1, 999)
        self.gpu_layers_spin.setSpecialValueText("Auto (-1)")
        form.addRow("GPU layers (-1 = all)", self.gpu_layers_spin)
        self.fallback_edit = QLineEdit(box)
        self.fallback_edit.setPlaceholderText("32, 24, 16, 0")
        form.addRow("OOM fallback layers", self.fallback_edit)
        self.threads_spin = QSpinBox(box)
        self.threads_spin.setRange(1, 64)
        form.addRow("CPU threads", self.threads_spin)
        self.temp_spin = QDoubleSpinBox(box)
        self.temp_spin.setRange(0.0, 2.0)
        self.temp_spin.setSingleStep(0.05)
        form.addRow("Temperature", self.temp_spin)
        self.max_tokens_spin = QSpinBox(box)
        self.max_tokens_spin.setRange(64, 8192)
        self.max_tokens_spin.setSingleStep(64)
        form.addRow("Max tokens per reply", self.max_tokens_spin)
        self.flash_check = QCheckBox("Flash attention (faster, less VRAM)", box)
        form.addRow("", self.flash_check)
        body_layout.addWidget(box)

        # Safety -------------------------------------------------------- #
        box, form = _group("Safety", body)
        self.confirm_check = QCheckBox("Ask before risky actions (delete, overwrite, send, purchase…)", box)
        form.addRow("", self.confirm_check)
        self.audit_check = QCheckBox("Record every tool action in the audit log", box)
        form.addRow("", self.audit_check)
        locked = QCheckBox("Never auto-approve", box)
        locked.setChecked(True)
        locked.setEnabled(False)
        form.addRow("", locked)
        self.denylist_edit = QPlainTextEdit(box)
        self.denylist_edit.setMaximumHeight(110)
        form.addRow("Extra blocked shell patterns (one per line)", self.denylist_edit)
        body_layout.addWidget(box)

        # Agent / observer ---------------------------------------------- #
        box, form = _group("Agent & screen awareness", body)
        self.max_steps_spin = QSpinBox(box)
        self.max_steps_spin.setRange(1, 15)
        form.addRow("Max agent steps (1–15)", self.max_steps_spin)
        self.observer_check = QCheckBox("Let Ember see the focused window (UI Automation tree)", box)
        form.addRow("", self.observer_check)
        self.ocr_check = QCheckBox("Optional OCR fallback (needs Tesseract installed)", box)
        form.addRow("", self.ocr_check)
        body_layout.addWidget(box)

        # Paths --------------------------------------------------------- #
        box, form = _group("Paths", body)
        self.model_dir_edit = QLineEdit(box)
        form.addRow("Models folder", self.model_dir_edit)
        self.blender_edit = QLineEdit(box)
        self.blender_edit.setPlaceholderText("Auto-detected if blank")
        blender_row = QHBoxLayout()
        blender_row.addWidget(self.blender_edit, 1)
        browse_btn = QPushButton("Browse…", box)
        browse_btn.clicked.connect(self._browse_blender)
        blender_row.addWidget(browse_btn)
        form.addRow("Blender executable", blender_row)
        data_label = QLabel(f"Data folder: {paths.root}", box)
        data_label.setObjectName("Dim")
        data_label.setWordWrap(True)
        form.addRow("", data_label)
        open_row = QHBoxLayout()
        for label, target in (
            ("Open data folder", str(paths.root)),
            ("Open models folder", str(Path(paths.root).parent) and self._models_dir_text()),
            ("Open logs folder", str(paths.logs_dir)),
            ("Open backups folder", str(paths.backups_dir)),
        ):
            btn = QPushButton(label, box)
            btn.clicked.connect(lambda _c=False, t=target: open_path(t))
            open_row.addWidget(btn)
        form.addRow("", open_row)
        body_layout.addWidget(box)

        # Logs ---------------------------------------------------------- #
        box, form = _group("Logs", body)
        self.log_view = QPlainTextEdit(box)
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumHeight(170)
        form.addRow("waterflow.log (tail)", self.log_view)
        log_row = QHBoxLayout()
        refresh_btn = QPushButton("Refresh log tail", box)
        refresh_btn.clicked.connect(self.refresh_log_tail)
        log_row.addWidget(refresh_btn)
        crash_btn = QPushButton("Open crash reports", box)
        crash_btn.clicked.connect(lambda: open_path(str(paths.crash_dir)))
        log_row.addWidget(crash_btn)
        log_row.addStretch(1)
        form.addRow("", log_row)
        body_layout.addWidget(box)

        # Danger zone --------------------------------------------------- #
        box, form = _group("Reset & data", body)
        reset_row = QHBoxLayout()
        self.reset_btn = QPushButton("Run first-run setup again", box)
        self.reset_btn.clicked.connect(self._confirm_reset)
        reset_row.addWidget(self.reset_btn)
        self.clear_btn = QPushButton("Clear history and audit log", box)
        self.clear_btn.setObjectName("Danger")
        self.clear_btn.clicked.connect(self._confirm_clear)
        reset_row.addWidget(self.clear_btn)
        reset_row.addStretch(1)
        form.addRow("", reset_row)
        body_layout.addWidget(box)

        body_layout.addStretch(1)
        scroll.setWidget(body)
        root.addWidget(scroll, 1)

        self.reload_from_config()
        self.refresh_log_tail()

    # ------------------------------------------------------------------ #
    def _models_dir_text(self) -> str:
        value = str((self.config.get("model_dir") or "models"))
        path = Path(value)
        if not path.is_absolute():
            # Relative to the repo/app folder the manager resolves against CWD.
            path = Path.cwd() / path
        return str(path)

    def _browse_blender(self) -> None:
        chosen, _ = QFileDialog.getOpenFileName(
            self, "Choose blender.exe", "", "Blender (blender.exe);;All files (*.*)"
        )
        if chosen:
            self.blender_edit.setText(chosen)

    def _update_ctx_warning(self, value: int) -> None:
        if value > 4096:
            self.n_ctx_warn.setText(
                "⚠ Above 4096 increases VRAM use and can OOM on a 6 GB RTX 3050. "
                "Ember will fall back to fewer GPU layers if needed."
            )
        else:
            self.n_ctx_warn.setText("4096 is the recommended maximum for comfort on 6 GB VRAM.")

    def reload_from_config(self) -> None:
        cfg = self.config
        self.startup_check.setChecked(bool((cfg.get("updates") or {}).get("start_with_windows")))
        self.animations_check.setChecked(bool((cfg.get("ui") or {}).get("animations_enabled", True)))
        theme = str((cfg.get("ui") or {}).get("theme") or "dark")
        index = self.theme_combo.findText(theme)
        self.theme_combo.setCurrentIndex(index if index >= 0 else 0)
        hotkey = cfg.get("hotkey") or {}
        self.hotkey_edit.setText(str(hotkey.get("toggle_command") or "ctrl+alt+space"))
        self.palette_edit.setText(str(hotkey.get("command_palette") or "ctrl+k"))
        inference = cfg.get("inference") or {}
        self.n_ctx_spin.setValue(int(inference.get("n_ctx", 4096)))
        self._update_ctx_warning(self.n_ctx_spin.value())
        self.gpu_layers_spin.setValue(int(inference.get("n_gpu_layers", -1)))
        fallback = inference.get("fallback_gpu_layers") or [32, 24, 16, 0]
        self.fallback_edit.setText(", ".join(str(int(x)) for x in fallback))
        self.threads_spin.setValue(int(inference.get("n_threads", 6)))
        self.temp_spin.setValue(float(inference.get("temperature", 0.7)))
        self.max_tokens_spin.setValue(int(inference.get("max_tokens", 1024)))
        self.flash_check.setChecked(bool(inference.get("flash_attn", True)))
        safety = cfg.get("safety") or {}
        self.confirm_check.setChecked(bool(safety.get("confirm_risky_actions", True)))
        self.audit_check.setChecked(bool(safety.get("audit_enabled", True)))
        self.denylist_edit.setPlainText("\n".join(str(p) for p in (safety.get("denylist_patterns") or [])))
        self.max_steps_spin.setValue(int((cfg.get("agent") or {}).get("max_steps", 15)))
        observer = cfg.get("observer") or {}
        self.observer_check.setChecked(bool(observer.get("enabled", True)))
        self.ocr_check.setChecked(bool(observer.get("ocr_enabled", False)))
        self.model_dir_edit.setText(str(cfg.get("model_dir") or "models"))
        self.blender_edit.setText(str((cfg.get("tools") or {}).get("blender_path") or ""))

    def refresh_log_tail(self) -> None:
        try:
            log_path = self.paths.log_path
            if log_path.exists():
                text = log_path.read_text(encoding="utf-8", errors="replace")
                lines = text.splitlines()[-200:]
                self.log_view.setPlainText("\n".join(lines) if lines else "(log is empty)")
            else:
                self.log_view.setPlainText("(no log file yet)")
        except Exception as exc:  # noqa: BLE001
            self.log_view.setPlainText(f"Could not read log: {exc}")

    # ------------------------------------------------------------------ #
    def _save(self) -> None:
        cfg = self.config
        cfg.setdefault("updates", {})["start_with_windows"] = self.startup_check.isChecked()
        ui = cfg.setdefault("ui", {})
        ui["animations_enabled"] = self.animations_check.isChecked()
        ui["theme"] = self.theme_combo.currentText()
        hotkey = cfg.setdefault("hotkey", {})
        hotkey["toggle_command"] = self.hotkey_edit.text().strip().lower() or "ctrl+alt+space"
        hotkey["command_palette"] = self.palette_edit.text().strip().lower() or "ctrl+k"
        inference = cfg.setdefault("inference", {})
        inference["n_ctx"] = int(self.n_ctx_spin.value())
        inference["n_gpu_layers"] = int(self.gpu_layers_spin.value())
        fallback_values = []
        for chunk in self.fallback_edit.text().replace(";", ",").split(","):
            chunk = chunk.strip()
            if chunk:
                try:
                    fallback_values.append(int(chunk))
                except ValueError:
                    continue
        inference["fallback_gpu_layers"] = fallback_values or [32, 24, 16, 0]
        inference["n_threads"] = int(self.threads_spin.value())
        inference["temperature"] = float(self.temp_spin.value())
        inference["max_tokens"] = int(self.max_tokens_spin.value())
        inference["flash_attn"] = bool(self.flash_check.isChecked())
        safety = cfg.setdefault("safety", {})
        safety["confirm_risky_actions"] = bool(self.confirm_check.isChecked())
        safety["audit_enabled"] = bool(self.audit_check.isChecked())
        safety["never_auto_approve"] = True
        safety["denylist_patterns"] = [
            line.strip().lower()
            for line in self.denylist_edit.toPlainText().splitlines()
            if line.strip()
        ]
        cfg.setdefault("agent", {})["max_steps"] = int(self.max_steps_spin.value())
        observer = cfg.setdefault("observer", {})
        observer["enabled"] = bool(self.observer_check.isChecked())
        observer["ocr_enabled"] = bool(self.ocr_check.isChecked())
        cfg["model_dir"] = self.model_dir_edit.text().strip() or "models"
        cfg.setdefault("tools", {})["blender_path"] = self.blender_edit.text().strip()
        self.settings_applied.emit()

    def _confirm_reset(self) -> None:
        answer = QMessageBox.question(
            self,
            "Run setup again?",
            "Water Flow will re-run the 3-step first-run setup (GPU check, models, say-hello test). "
            "Your config, notes and history are kept.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer == QMessageBox.Yes:
            self.reset_first_run_requested.emit()

    def _confirm_clear(self) -> None:
        answer = QMessageBox.question(
            self,
            "Clear history and audit?",
            "Delete all saved chat sessions and the full tool audit log? "
            "Notes are kept.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer == QMessageBox.Yes:
            self.clear_data_requested.emit()
