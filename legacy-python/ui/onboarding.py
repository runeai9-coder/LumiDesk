"""First-run onboarding wizard: GPU check → models → “say hello” test."""

from __future__ import annotations

import shutil
import subprocess
from typing import Callable, Dict, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from core.storage import open_path
from ui.overlay import ModelImportRunner, show_toast
from ui.workers import FunctionWorker

_EXPECTED = {
    "orchestrator": "Qwen2.5-7B-Instruct-Q4_K_M.gguf",
    "coder": "Qwen2.5-Coder-7B-Instruct-Q4_K_M.gguf",
    "backup": "Phi-3.5-mini-instruct-Q4_K_M.gguf",
}
_SLOT_TITLES = {"orchestrator": "Orchestrator", "coder": "Coder", "backup": "Backup"}


def detect_gpu(timeout_sec: float = 10.0) -> Dict:
    """Query NVIDIA GPUs via nvidia-smi (never raises)."""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return {
            "ok": False,
            "text": "nvidia-smi was not found on PATH. Ember can still run on CPU, "
            "but a 7B model will be slow. Install the NVIDIA driver, then reopen setup.",
            "gpus": [],
        }
    try:
        proc = subprocess.run(
            [
                exe,
                "--query-gpu=name,memory.total,memory.used,driver_version",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "text": f"GPU detection failed: {exc}", "gpus": []}
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        return {"ok": False, "text": f"nvidia-smi failed: {detail or 'unknown error'}", "gpus": []}
    gpus = []
    lines = []
    for line in proc.stdout.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 4:
            gpus.append(
                {"name": parts[0], "memory_total_mib": parts[1], "memory_used_mib": parts[2], "driver": parts[3]}
            )
            lines.append(f"{parts[0]} — {parts[1]} MiB total, {parts[2]} MiB used (driver {parts[3]})")
    text = "\n".join(lines) or "No NVIDIA GPU reported."
    if gpus:
        text += (
            "\n\nWater Flow expects an RTX 3050 6 GB: one 7B Q4 model at a time, "
            "4096 context by default. If VRAM looks smaller, Ember falls back to fewer GPU layers automatically."
        )
    return {"ok": bool(gpus), "text": text, "gpus": gpus}


class OnboardingWizard(QDialog):
    """Three-step first-run setup.  Marking complete is the host's job."""

    def __init__(
        self,
        manager,
        paths,
        config: dict,
        save_callback: Optional[Callable[[dict], None]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.manager = manager
        self.paths = paths
        self.config = config
        self._save_callback = save_callback
        self.setWindowTitle("Welcome to Water Flow 🍁")
        self.setMinimumSize(640, 520)
        self.setModal(True)

        self.import_runner = ModelImportRunner(self)
        self.import_runner.progress.connect(self._on_import_progress)
        self.import_runner.finished.connect(self._on_import_finished)
        self.import_runner.failed.connect(lambda msg: show_toast(f"Import failed: {msg}", "error"))

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 18, 22, 18)
        root.setSpacing(12)
        heading = QLabel("Meet Ember, your local desktop assistant", self)
        heading.setObjectName("Heading")
        root.addWidget(heading)
        sub = QLabel(
            "Three quick checks: your GPU, your models, and a hello. Everything runs "
            "locally with the embedded engine — no cloud, no telemetry.",
            self,
        )
        sub.setObjectName("Dim")
        sub.setWordWrap(True)
        root.addWidget(sub)

        self.steps_label = QLabel("Step 1 of 3 — GPU", self)
        self.steps_label.setObjectName("Dim")
        root.addWidget(self.steps_label)

        self.stack = QStackedWidget(self)
        self.stack.addWidget(self._gpu_page())
        self.stack.addWidget(self._models_page())
        self.stack.addWidget(self._test_page())
        root.addWidget(self.stack, 1)

        self.progress_bar = QProgressBar(self)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setVisible(False)
        root.addWidget(self.progress_bar)

        buttons = QHBoxLayout()
        self.back_btn = QPushButton("Back", self)
        self.back_btn.clicked.connect(self._back)
        buttons.addWidget(self.back_btn)
        buttons.addStretch(1)
        self.skip_btn = QPushButton("Skip setup", self)
        self.skip_btn.clicked.connect(self._finish)
        buttons.addWidget(self.skip_btn)
        self.next_btn = QPushButton("Continue", self)
        self.next_btn.setObjectName("Primary")
        self.next_btn.clicked.connect(self._next)
        buttons.addWidget(self.next_btn)
        root.addLayout(buttons)
        self._sync_buttons()
        self.run_gpu_detection()

    # ------------------------------------------------------------------ #
    # Pages
    # ------------------------------------------------------------------ #
    def _gpu_page(self) -> QWidget:
        page = QWidget(self)
        layout = QVBoxLayout(page)
        title = QLabel("1 · Your graphics card", page)
        title.setObjectName("Subheading")
        layout.addWidget(title)
        self.gpu_label = QLabel("Detecting your GPU with nvidia-smi…", page)
        self.gpu_label.setWordWrap(True)
        self.gpu_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.gpu_label)
        row = QHBoxLayout()
        retry = QPushButton("Detect again", page)
        retry.clicked.connect(self.run_gpu_detection)
        row.addWidget(retry)
        row.addStretch(1)
        layout.addLayout(row)
        hint = QLabel(
            "No NVIDIA card? You can continue — Ember will run on CPU with slower replies.",
            page,
        )
        hint.setObjectName("Dim")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        layout.addStretch(1)
        return page

    def _models_page(self) -> QWidget:
        page = QWidget(self)
        layout = QVBoxLayout(page)
        title = QLabel("2 · Your models", page)
        title.setObjectName("Subheading")
        layout.addWidget(title)
        self.models_label = QLabel("Scanning the models folder…", page)
        self.models_label.setWordWrap(True)
        self.models_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.models_label)
        row = QHBoxLayout()
        rescan = QPushButton("Rescan", page)
        rescan.clicked.connect(self.refresh_models)
        row.addWidget(rescan)
        import_btn = QPushButton("Import .gguf files…", page)
        import_btn.setObjectName("Primary")
        import_btn.clicked.connect(self._pick_import_files)
        row.addWidget(import_btn)
        folder_btn = QPushButton("Open models folder", page)
        folder_btn.clicked.connect(lambda: open_path(self._model_dir_text()))
        row.addWidget(folder_btn)
        row.addStretch(1)
        layout.addLayout(row)
        hint = QLabel(
            "Expected files:\n• Qwen2.5-7B-Instruct-Q4_K_M.gguf (Orchestrator)\n"
            "• Qwen2.5-Coder-7B-Instruct-Q4_K_M.gguf (Coder)\n"
            "• Phi-3.5-mini-instruct-Q4_K_M.gguf (Backup)\n"
            "You can add the rest later from the Models page.",
            page,
        )
        hint.setObjectName("Dim")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        layout.addStretch(1)
        return page

    def _test_page(self) -> QWidget:
        page = QWidget(self)
        layout = QVBoxLayout(page)
        title = QLabel("3 · Say hello", page)
        title.setObjectName("Subheading")
        layout.addWidget(title)
        desc = QLabel(
            "Load the Orchestrator and run Ember's built-in hello test. "
            "Loading a 7B model can take up to a minute the first time.",
            page,
        )
        desc.setWordWrap(True)
        layout.addWidget(desc)
        row = QHBoxLayout()
        self.load_btn = QPushButton("Load Orchestrator", page)
        self.load_btn.setObjectName("Primary")
        self.load_btn.clicked.connect(self._load_orchestrator)
        row.addWidget(self.load_btn)
        self.test_btn = QPushButton("Say hello", page)
        self.test_btn.clicked.connect(self._say_hello)
        row.addWidget(self.test_btn)
        row.addStretch(1)
        layout.addLayout(row)
        self.test_label = QLabel("Not tested yet.", page)
        self.test_label.setWordWrap(True)
        self.test_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.test_label)
        layout.addStretch(1)
        return page

    # ------------------------------------------------------------------ #
    # Navigation
    # ------------------------------------------------------------------ #
    def _sync_buttons(self) -> None:
        step = self.stack.currentIndex()
        names = ["GPU", "Models", "Say hello"]
        self.steps_label.setText(f"Step {step + 1} of 3 — {names[step]}")
        self.back_btn.setEnabled(step > 0)
        self.next_btn.setText("Finish" if step == 2 else "Continue")

    def _back(self) -> None:
        if self.stack.currentIndex() > 0:
            self.stack.setCurrentIndex(self.stack.currentIndex() - 1)
            self._sync_buttons()

    def _next(self) -> None:
        index = self.stack.currentIndex()
        if index == 0:
            self.stack.setCurrentIndex(1)
            self.refresh_models()
        elif index == 1:
            self.stack.setCurrentIndex(2)
            self._refresh_test_buttons()
        else:
            self._finish()
            return
        self._sync_buttons()

    def _finish(self) -> None:
        try:
            self.config.setdefault("app", {})["first_run_completed"] = True
            if self._save_callback is not None:
                self._save_callback(self.config)
        except Exception:  # noqa: BLE001
            pass
        self.accept()

    # ------------------------------------------------------------------ #
    # GPU step
    # ------------------------------------------------------------------ #
    def run_gpu_detection(self) -> None:
        self.gpu_label.setText("Detecting your GPU with nvidia-smi…")
        worker = FunctionWorker(detect_gpu, parent=self)
        worker.result_ready.connect(self._on_gpu_result)
        worker.failed.connect(lambda msg: self.gpu_label.setText(f"GPU detection failed: {msg}"))
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_gpu_result(self, result: object) -> None:
        data = result if isinstance(result, dict) else {}
        self.gpu_label.setText(str(data.get("text") or "No GPU information returned."))

    # ------------------------------------------------------------------ #
    # Models step
    # ------------------------------------------------------------------ #
    def _model_dir_text(self) -> str:
        try:
            return str(self.manager.get_status().get("model_dir_path") or "models")
        except Exception:  # noqa: BLE001
            return str(self.config.get("model_dir") or "models")

    def refresh_models(self) -> None:
        self.models_label.setText("Scanning the models folder…")
        worker = FunctionWorker(lambda: self.manager.scan(), parent=self)
        worker.result_ready.connect(self._on_models_scanned)
        worker.failed.connect(lambda msg: self.models_label.setText(f"Scan failed: {msg}"))
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_models_scanned(self, result: object) -> None:
        status = result if isinstance(result, dict) else {}
        # scan() returns the status payload in this codebase.
        slot_paths = status.get("slot_paths") or {}
        try:
            slot_paths = slot_paths or (self.manager.get_status().get("slot_paths") or {})
        except Exception:  # noqa: BLE001
            slot_paths = slot_paths or {}
        lines = []
        for slot, expected in _EXPECTED.items():
            assigned = slot_paths.get(slot)
            if assigned:
                lines.append(f"✓ {_SLOT_TITLES[slot]}: {assigned}")
            else:
                lines.append(f"○ {_SLOT_TITLES[slot]}: missing (expected {expected})")
        invalid = status.get("invalid_files") or []
        for item in invalid:
            if isinstance(item, dict):
                lines.append(f"⚠ Invalid file ignored: {item.get('name')} — {item.get('error')}")
        self.models_label.setText("\n".join(lines))
        self._refresh_test_buttons()

    def _pick_import_files(self) -> None:
        chosen, _ = QFileDialog.getOpenFileNames(
            self, "Import model files", "", "GGUF models (*.gguf);;All files (*.*)"
        )
        if not chosen:
            return
        ggufs = [p for p in chosen if p.lower().endswith(".gguf")]
        if not ggufs:
            show_toast("Only .gguf model files can be imported.", "warning")
            return
        self.progress_bar.setVisible(True)
        self.progress_bar.setRange(0, 0)
        self.import_runner.start(ggufs, self._model_dir_text())

    def _on_import_progress(self, payload: dict) -> None:
        percent = payload.get("percent")
        if isinstance(percent, (int, float)):
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(max(0, min(100, int(percent))))
        if payload.get("done") or payload.get("finished"):
            self.progress_bar.setVisible(False)

    def _on_import_finished(self, _results: list) -> None:
        self.progress_bar.setVisible(False)
        self.refresh_models()

    # ------------------------------------------------------------------ #
    # Test step
    # ------------------------------------------------------------------ #
    def _refresh_test_buttons(self) -> None:
        try:
            status = self.manager.get_status()
        except Exception:  # noqa: BLE001
            status = {}
        has_orchestrator = bool(status.get("has_orchestrator") or (status.get("slot_paths") or {}).get("orchestrator"))
        loaded = status.get("current_slot") is not None
        self.load_btn.setEnabled(has_orchestrator and not loaded)
        self.test_btn.setEnabled(loaded)
        if not has_orchestrator:
            self.load_btn.setText("Load Orchestrator (no file found yet)")
        else:
            self.load_btn.setText("Load Orchestrator")

    def _set_busy(self, busy: bool) -> None:
        self.progress_bar.setVisible(busy)
        if busy:
            self.progress_bar.setRange(0, 0)
        self.load_btn.setEnabled(not busy)
        self.test_btn.setEnabled(not busy)
        self.next_btn.setEnabled(not busy)

    def _load_orchestrator(self) -> None:
        self._set_busy(True)
        self.test_label.setText("Loading the Orchestrator model… (first load can take a minute)")
        worker = FunctionWorker(
            lambda on_progress=None: self.manager.load_slot("orchestrator", reason="onboarding", on_progress=on_progress),
            parent=self,
        )

        def on_progress(payload: dict) -> None:
            # FunctionWorker replaces the injectable progress kwarg by name;
            # this lambda signature keeps the call compatible either way.
            percent = payload.get("percent") if isinstance(payload, dict) else None
            if isinstance(percent, (int, float)):
                self.progress_bar.setRange(0, 100)
                self.progress_bar.setValue(max(0, min(100, int(percent))))

        worker.progress.connect(on_progress)
        worker.result_ready.connect(lambda ok: self._on_loaded(bool(ok)))
        worker.failed.connect(lambda msg: self._on_load_failed(msg))
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_loaded(self, ok: bool) -> None:
        self._set_busy(False)
        self.progress_bar.setVisible(False)
        if ok:
            rate = self.manager.active_gpu_layers
            extra = f" GPU layers: {rate}." if rate is not None else ""
            self.test_label.setText(f"Orchestrator loaded.{extra}\nNow press “Say hello”.")
        else:
            error = ""
            try:
                error = str(self.manager.get_status().get("last_error") or "")
            except Exception:  # noqa: BLE001
                error = ""
            self.test_label.setText(f"Load did not finish. {error}\nYou can skip for now and load it later from Models.")
        self._refresh_test_buttons()

    def _on_load_failed(self, message: str) -> None:
        self._set_busy(False)
        self.progress_bar.setVisible(False)
        self.test_label.setText(f"Load failed: {message}\nYou can skip for now and try again from the Models page.")
        self._refresh_test_buttons()

    def _say_hello(self) -> None:
        self._set_busy(True)
        self.test_label.setText("Running the hello test…")
        worker = FunctionWorker(lambda: self.manager.test_current_model(timeout_sec=120), parent=self)
        worker.result_ready.connect(self._on_hello_result)
        worker.failed.connect(lambda msg: self._on_hello_failed(msg))
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_hello_result(self, result: object) -> None:
        self._set_busy(False)
        self.progress_bar.setVisible(False)
        data = result if isinstance(result, dict) else {}
        if data.get("ok"):
            text = str(data.get("text") or "").strip() or "(model replied with no text)"
            rate = data.get("tokens_per_second")
            seconds = data.get("seconds")
            speed = ""
            if isinstance(rate, (int, float)) and rate:
                speed = f" · {float(rate):.1f} tok/s"
            elif isinstance(seconds, (int, float)) and seconds:
                speed = f" · {float(seconds):.1f}s"
            self.test_label.setText(f"Ember says: “{text[:300]}”{speed}\nYou're all set — press Finish.")
        else:
            self.test_label.setText(
                f"The test did not reply: {data.get('error') or 'unknown error'}\n"
                "You can finish setup, then revisit from the Models page."
            )
        self._refresh_test_buttons()

    def _on_hello_failed(self, message: str) -> None:
        self._set_busy(False)
        self.progress_bar.setVisible(False)
        self.test_label.setText(f"Hello test failed: {message}\nYou can finish setup and retry later from Models.")
        self._refresh_test_buttons()
