"""Water Flow main window: frameless shell, sidebar pages, status bar.

The window owns the agent/tool wiring so the desktop orb, tray, and
hotkeys (``main.py``) can drive Ember through the same public methods:
``submit_command``, ``stop_task``, ``show_page`` and ``refresh_status``.
All blocking work (agent runs, model loads/tests, scans, GPU polls) runs
on ``FunctionWorker`` threads; only results and progress reach the GUI.
"""

from __future__ import annotations

import copy
import shutil
import subprocess
import threading
from typing import Callable, Dict, List, Optional, Tuple

from PySide6.QtCore import (
    QEvent,
    QObject,
    QPoint,
    QSettings,
    Qt,
    QThread,
    QTimer,
    Signal,
    Slot,
)
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QButtonGroup,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from core.agent_loop import AgentLoop
from core.observer import Observer
from core.storage import save_user_config
from core.tools import ToolBox
from ui.onboarding import OnboardingWizard
from ui.overlay import ConfirmationPopup, StickyNote, show_toast
from ui.pages import HistoryPage, HomePage, ModelsPage, NotesPage, SettingsPage, SkillsPage
from ui.theme import animate_fade, app_icon, build_stylesheet, make_ember_icon
from ui.workers import FunctionWorker, SignalRelay
from version import __version__

_PAGES = [
    ("home", "Home", "home"),
    ("models", "Models", "models"),
    ("notes", "Notes", "notes"),
    ("history", "History", "history"),
    ("skills", "Skills", "skills"),
    ("settings", "Settings", "settings"),
]


def _system_usage() -> Dict[str, str]:
    """VRAM + RAM usage strings (runs on a worker thread; never raises)."""
    result: Dict[str, str] = {"vram": "VRAM —", "ram": "RAM —"}
    exe = shutil.which("nvidia-smi")
    if exe:
        try:
            proc = subprocess.run(
                [exe, "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"],
                capture_output=True,
                text=True,
                timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            first = (proc.stdout or "").strip().splitlines()
            if proc.returncode == 0 and first:
                used, total = [p.strip() for p in first[0].split(",")[:2]]
                result["vram"] = f"VRAM {int(used) / 1024:.1f}/{int(total) / 1024:.1f} GB"
        except Exception:  # noqa: BLE001
            pass
    try:
        import psutil  # optional dependency

        memory = psutil.virtual_memory()
        result["ram"] = f"RAM {memory.percent:.0f}%"
    except Exception:  # noqa: BLE001
        result["ram"] = "RAM —"
    return result


class ConfirmationBridge(QObject):
    """Lets a worker thread ask the GUI to approve a risky tool action.

    The agent/tool worker calls :meth:`confirm`, which blocks that worker
    (not the GUI) until the user clicks Approve/Deny on the non-modal
    popup — or until the configured timeout, Stop, or window close, all of
    which safely deny.  Nothing is ever auto-approved.
    """

    requested = Signal(str)

    def __init__(self, parent: Optional[QObject] = None, timeout_sec: float = 300.0) -> None:
        super().__init__(parent)
        self._timeout = max(5.0, float(timeout_sec))
        self._event: Optional[threading.Event] = None
        self._result = False
        self._popup: Optional[ConfirmationPopup] = None
        self.requested.connect(self._on_requested)

    def set_timeout(self, timeout_sec: float) -> None:
        self._timeout = max(5.0, float(timeout_sec))

    def confirm(self, text: str) -> bool:
        if QThread.currentThread() is self.thread():
            # Never block the GUI thread waiting for itself.
            return False
        self._event = threading.Event()
        self._result = False
        self.requested.emit(str(text))
        finished = self._event.wait(self._timeout)
        self._event = None
        return bool(finished and self._result)

    def cancel_pending(self) -> None:
        self._finish(False)

    @Slot(str)
    def _on_requested(self, text: str) -> None:
        popup = ConfirmationPopup(text)
        self._popup = popup
        popup.decision.connect(lambda approved: self._finish(bool(approved)))
        popup.installEventFilter(self)
        popup.show_confirmation()

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if watched is self._popup and event.type() == QEvent.Close:
            self._finish(False)
        return super().eventFilter(watched, event)

    def _finish(self, approved: bool) -> None:
        popup = self._popup
        self._popup = None
        if popup is not None:
            try:
                popup.decision.disconnect()
            except Exception:  # noqa: BLE001
                pass
        self._result = bool(approved)
        if self._event is not None:
            self._event.set()
        if popup is not None:
            popup.close()
            popup.deleteLater()


class _CommandPalette(QDialog):
    def __init__(self, actions: List[Tuple[str, Callable[[], None]]], parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Command palette")
        self.setMinimumWidth(520)
        self._actions = actions
        layout = QVBoxLayout(self)
        self.edit = QLineEdit(self)
        self.edit.setPlaceholderText("Type a command — e.g. “load coder”, “second opinion”, “stop”…")
        self.edit.textChanged.connect(self._refilter)
        layout.addWidget(self.edit)
        self.list = QListWidget(self)
        self.list.itemActivated.connect(self._run_current)
        layout.addWidget(self.list)
        self._refilter("")
        self.edit.setFocus()

    def _refilter(self, text: str) -> None:
        query = (text or "").strip().lower()
        self.list.clear()
        for title, callback in self._actions:
            if not query or query in title.lower():
                item = QListWidgetItem(title)
                item.setData(Qt.UserRole, callback)
                self.list.addItem(item)
        if self.list.count():
            self.list.setCurrentRow(0)

    def _run_current(self, item: QListWidgetItem) -> None:
        callback = item.data(Qt.UserRole)
        self.accept()
        if callable(callback):
            callback()


class _DragHandle(QLabel):
    """Frameless-window drag strip in the status bar."""

    def __init__(self, window: QWidget, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._window = window
        self._offset: Optional[QPoint] = None
        self.setMinimumWidth(30)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._offset = event.globalPosition().toPoint() - self._window.pos()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._offset is not None and event.buttons() & Qt.LeftButton:
            self._window.move(event.globalPosition().toPoint() - self._offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        self._offset = None
        super().mouseReleaseEvent(event)


class MainWindow(QMainWindow):
    """Frameless 1180×760 shell: 220px sidebar + status bar + pages."""

    hotkey_changed = Signal(str, str)
    startup_changed = Signal(bool)
    theme_changed = Signal(str)
    task_state_changed = Signal(bool)
    agent_finished = Signal(dict)

    def __init__(
        self,
        manager,
        router,
        storage,
        paths,
        config: dict,
        *,
        parent: Optional[QWidget] = None,
        show_onboarding: bool = True,
    ) -> None:
        super().__init__(parent)
        self.manager = manager
        self.router = router
        self.storage = storage
        self.paths = paths
        self.config = config
        self._relay = SignalRelay(self)
        self._agent_worker: Optional[FunctionWorker] = None
        self._op_worker: Optional[FunctionWorker] = None
        self._poll_worker: Optional[FunctionWorker] = None
        self._session_id: Optional[str] = None
        self._stickies: List[StickyNote] = []
        self._onboarding: Optional[OnboardingWizard] = None
        self._vram_text = "VRAM —"
        self._ram_text = "RAM —"
        self._settings = QSettings("WaterFlow", "WaterFlow")
        self._drag_offset: Optional[QPoint] = None

        # --- core wiring (callbacks marshalled to the GUI thread) ---- #
        self.manager.on_progress = self._relay.progress.emit
        self.manager.on_log = self._relay.log.emit
        self.manager.on_state_change = (
            lambda state, _status: self._relay.state.emit(str(getattr(state, "value", state)))
        )
        try:
            self.router.on_decision = self._relay.decision.emit
        except Exception:  # noqa: BLE001
            pass
        self._bridge = ConfirmationBridge(self, self._confirmation_timeout())
        try:
            self.observer = Observer(self.manager.config)
        except TypeError:
            self.observer = Observer()  # type: ignore[call-arg]
        self.tools = ToolBox(
            confirm=self._bridge.confirm,
            on_create_note=lambda text: self.storage.create_note(text),
            config=self.manager.config,
            observer=self.observer,
            audit_callback=self._record_audit,
            backup_dir=str(self.paths.backups_dir) if hasattr(self.paths, "backups_dir") else None,
        )
        self.agent = AgentLoop(
            self.manager,
            self.router,
            self.tools,
            config=self.manager.config,
            on_step=self._relay.step.emit,
            on_state=self._relay.state.emit,
            on_token=self._relay.token.emit,
            observer=self.observer,
        )

        # --- window chrome -------------------------------------------- #
        self.setWindowTitle("Water Flow 🍁")
        self.setWindowIcon(make_ember_icon(64))
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Window)
        self.resize(1180, 760)
        self._restore_geometry()

        central = QWidget(self)
        central_layout = QHBoxLayout(central)
        central_layout.setContentsMargins(0, 0, 0, 0)
        central_layout.setSpacing(0)
        self.setCentralWidget(central)

        # Sidebar -------------------------------------------------------- #
        sidebar = QFrame(central)
        sidebar.setObjectName("GlassPanel")
        sidebar.setFixedWidth(220)
        side_layout = QVBoxLayout(sidebar)
        side_layout.setContentsMargins(14, 16, 14, 16)
        side_layout.setSpacing(8)
        logo_row = QHBoxLayout()
        logo = QLabel(sidebar)
        logo.setPixmap(make_ember_icon(48).pixmap(44, 44))
        logo_row.addWidget(logo)
        title_col = QVBoxLayout()
        app_title = QLabel("Water Flow 🍁", sidebar)
        app_title.setObjectName("Subheading")
        title_col.addWidget(app_title)
        subtitle = QLabel(f"Ember · v{__version__}", sidebar)
        subtitle.setObjectName("Dim")
        title_col.addWidget(subtitle)
        logo_row.addLayout(title_col)
        logo_row.addStretch(1)
        side_layout.addLayout(logo_row)
        side_layout.addSpacing(10)

        self.stack = QStackedWidget(sidebar)
        central_layout.addWidget(sidebar)

        right = QWidget(central)
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(0)

        # Pages (built before the status bar so callbacks can reference) #
        self.home_page = HomePage(right)
        self.models_page = ModelsPage(self.manager, self.paths, right)
        self.notes_page = NotesPage(self.storage, right)
        self.history_page = HistoryPage(self.storage, right)
        self.skills_page = SkillsPage(self.config, self._persist_config, right)
        self.settings_page = SettingsPage(self.config, self.paths, right)
        self.pages: Dict[str, QWidget] = {
            "home": self.home_page,
            "models": self.models_page,
            "notes": self.notes_page,
            "history": self.history_page,
            "skills": self.skills_page,
            "settings": self.settings_page,
        }
        for _key, page in self.pages.items():
            self.stack.addWidget(page)

        self._nav_group = QButtonGroup(sidebar)
        self._nav_group.setExclusive(True)
        self._nav_buttons: Dict[str, QPushButton] = {}
        for key, label, icon in _PAGES:
            button = QPushButton(label, sidebar)
            button.setIcon(app_icon(icon))
            button.setCheckable(True)
            button.clicked.connect(lambda _c=False, k=key: self.show_page(k))
            self._nav_group.addButton(button)
            self._nav_buttons[key] = button
            side_layout.addWidget(button)
        side_layout.addWidget(self.stack, 1)
        # NOTE: the stack lives in the right column below; the sidebar
        # only holds navigation.  Move it out of the sidebar layout:
        side_layout.removeWidget(self.stack)
        for key in self.pages:
            self.stack.removeWidget(self.pages[key])
            self.stack.addWidget(self.pages[key])

        palette_hint = QLabel("Ctrl+K command palette", sidebar)
        palette_hint.setObjectName("Dim")
        side_layout.addWidget(palette_hint)
        side_layout.addStretch(1)

        # Status bar ----------------------------------------------------- #
        status_bar = QFrame(right)
        status_bar.setObjectName("GlassPanel")
        status_layout = QHBoxLayout(status_bar)
        status_layout.setContentsMargins(12, 8, 12, 8)
        status_layout.setSpacing(10)
        self.model_pill = QLabel("No model", status_bar)
        self.model_pill.setObjectName("Card")
        status_layout.addWidget(self.model_pill)
        self.vram_label = QLabel(self._vram_text, status_bar)
        self.vram_label.setObjectName("Dim")
        status_layout.addWidget(self.vram_label)
        self.ram_label = QLabel(self._ram_text, status_bar)
        self.ram_label.setObjectName("Dim")
        status_layout.addWidget(self.ram_label)
        hotkey_text = str((self.config.get("hotkey") or {}).get("toggle_command") or "ctrl+alt+space")
        self.hotkey_label = QLabel(hotkey_text.upper().replace("+", "+"), status_bar)
        self.hotkey_label.setObjectName("Dim")
        status_layout.addWidget(self.hotkey_label)
        self.routing_status_label = QLabel("", status_bar)
        self.routing_status_label.setObjectName("Dim")
        status_layout.addWidget(self.routing_status_label)
        status_layout.addWidget(_DragHandle(self, status_bar), 1)
        self.palette_btn = QPushButton("Ctrl+K", status_bar)
        self.palette_btn.clicked.connect(self.open_command_palette)
        status_layout.addWidget(self.palette_btn)
        self.stop_button = QPushButton("Stop", status_bar)
        self.stop_button.setObjectName("Danger")
        self.stop_button.setIcon(app_icon("stop", color="#E35D5D"))
        self.stop_button.setEnabled(False)
        self.stop_button.clicked.connect(self.stop_task)
        status_layout.addWidget(self.stop_button)
        self.min_btn = QPushButton("—", status_bar)
        self.min_btn.setMaximumWidth(36)
        self.min_btn.clicked.connect(self.showMinimized)
        status_layout.addWidget(self.min_btn)
        self.close_btn = QPushButton("✕", status_bar)
        self.close_btn.setObjectName("Danger")
        self.close_btn.setMaximumWidth(36)
        self.close_btn.clicked.connect(self.close)
        status_layout.addWidget(self.close_btn)
        right_layout.addWidget(status_bar)
        right_layout.addWidget(self.stack, 1)
        central_layout.addWidget(right, 1)

        # --- signal wiring ---------------------------------------------- #
        self.home_page.submitted.connect(self.submit_command)
        self.home_page.stop_requested.connect(self.stop_task)
        self.home_page.open_models_requested.connect(lambda: self.show_page("models"))
        self.home_page.clear_btn.clicked.connect(self._new_session)

        self.models_page.load_requested.connect(self._load_slot)
        self.models_page.unload_requested.connect(self._unload_model)
        self.models_page.test_requested.connect(self._test_slot)
        self.models_page.rescan_requested.connect(self._rescan_models)
        self.models_page.assign_requested.connect(self._assign_slot)
        self.models_page.vision_toggled.connect(self._set_vision_enabled)
        self.models_page.import_finished.connect(
            lambda _results: (self._rescan_models(), show_toast("Model import finished — rescanned.", "success"))
        )

        self.notes_page.sticky_requested.connect(self._show_sticky)
        self.notes_page.notes_changed.connect(lambda: self.refresh_status())

        self.skills_page.skill_run_requested.connect(
            lambda text: (self.show_page("home"), self.submit_command(text))
        )
        self.skills_page.skills_changed.connect(lambda: self._persist_config())

        self.settings_page.settings_applied.connect(self._apply_settings)
        self.settings_page.reset_first_run_requested.connect(self.show_onboarding)
        self.settings_page.clear_data_requested.connect(self._clear_history_and_audit)

        self._relay.step.connect(self._on_agent_step)
        self._relay.token.connect(self.home_page.append_stream)
        self._relay.state.connect(self._on_agent_state)
        self._relay.progress.connect(self.models_page.set_load_progress)
        self._relay.decision.connect(self.home_page.show_routing)

        QShortcut(QKeySequence("Ctrl+K"), self, activated=self.open_command_palette)

        # --- timers ----------------------------------------------------- #
        self._status_timer = QTimer(self)
        self._status_timer.timeout.connect(self.refresh_status)
        self._status_timer.start(1000)
        self._system_timer = QTimer(self)
        self._system_timer.timeout.connect(self._poll_system)
        self._system_timer.start(5000)
        QTimer.singleShot(600, self._poll_system)

        self._nav_buttons["home"].setChecked(True)
        self.refresh_status()
        if show_onboarding and not bool((self.config.get("app") or {}).get("first_run_completed")):
            QTimer.singleShot(450, self.show_onboarding)

    # ------------------------------------------------------------------ #
    # Small helpers
    # ------------------------------------------------------------------ #
    def _confirmation_timeout(self) -> float:
        try:
            return float((self.manager.config.get("safety") or {}).get("confirmation_timeout_sec", 300))
        except Exception:  # noqa: BLE001
            return 300.0

    def _record_audit(self, event: dict) -> None:
        try:
            self.storage.record_audit(event)
        except Exception:  # noqa: BLE001
            pass

    def _animations_enabled(self) -> bool:
        return bool((self.config.get("ui") or {}).get("animations_enabled", True))

    def _restore_geometry(self) -> None:
        if not bool((self.config.get("ui") or {}).get("remember_window_geometry", True)):
            return
        geometry = self._settings.value("main_window_geometry")
        if geometry is not None:
            try:
                self.restoreGeometry(geometry)
            except Exception:  # noqa: BLE001
                pass

    def closeEvent(self, event) -> None:  # noqa: N802
        if bool((self.config.get("ui") or {}).get("remember_window_geometry", True)):
            try:
                self._settings.setValue("main_window_geometry", self.saveGeometry())
            except Exception:  # noqa: BLE001
                pass
        self._bridge.cancel_pending()
        super().closeEvent(event)

    # ------------------------------------------------------------------ #
    # Navigation
    # ------------------------------------------------------------------ #
    def show_page(self, key: str) -> None:
        page = self.pages.get(key)
        if page is None:
            return
        self.stack.setCurrentWidget(page)
        button = self._nav_buttons.get(key)
        if button is not None and not button.isChecked():
            button.setChecked(True)
        if key == "notes":
            self.notes_page.refresh()
        elif key == "history":
            self.history_page.refresh()
        elif key == "models":
            self.models_page.refresh()
        elif key == "home":
            self.home_page.focus_input()
        if self._animations_enabled():
            animate_fade(page, 170)

    # ------------------------------------------------------------------ #
    # Status / overlay state
    # ------------------------------------------------------------------ #
    def get_overlay_state(self) -> str:
        """Orb state name for ``main.py`` (manager state is orb-shaped)."""
        try:
            return str(self.manager.get_status().get("state") or "IDLE")
        except Exception:  # noqa: BLE001
            return "IDLE"

    def refresh_status(self) -> None:
        try:
            status = self.manager.get_status()
        except Exception:  # noqa: BLE001
            status = {}
        slot = status.get("current_slot")
        state = str(status.get("state") or "IDLE")
        if slot:
            layers = status.get("active_gpu_layers")
            suffix = f" · {layers} layers" if isinstance(layers, int) else ""
            self.model_pill.setText(f"{str(slot).upper()} · {state}{suffix}")
        elif state == "LOADING":
            self.model_pill.setText("LOADING…")
        else:
            self.model_pill.setText("No model · UI-only")
        self.vram_label.setText(self._vram_text)
        self.ram_label.setText(self._ram_text)
        decision = status.get("last_routing_decision") or {}
        if isinstance(decision, dict) and decision.get("slot"):
            self.routing_status_label.setText(
                f"→ {str(decision.get('slot')).upper()}: {decision.get('reason') or ''}"
            )
            self.routing_status_label.setToolTip(str(decision))
        busy = bool(status.get("task_running")) or self._agent_worker is not None
        self.stop_button.setEnabled(busy)
        self.home_page.set_has_model(
            bool(status.get("slot_paths")) and any((status.get("slot_paths") or {}).values())
            or bool(slot)
        )
        if status.get("last_error") and state == "ERROR":
            self.model_pill.setToolTip(str(status.get("last_error")))

    def _poll_system(self) -> None:
        if self._worker_running(self._poll_worker):
            return
        worker = FunctionWorker(_system_usage, parent=self)
        self._poll_worker = worker

        def done(result: object) -> None:
            data = result if isinstance(result, dict) else {}
            self._vram_text = str(data.get("vram") or self._vram_text)
            self._ram_text = str(data.get("ram") or self._ram_text)
            self.vram_label.setText(self._vram_text)
            self.ram_label.setText(self._ram_text)

        worker.result_ready.connect(done)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    # ------------------------------------------------------------------ #
    # Agent submission
    # ------------------------------------------------------------------ #
    def _new_session(self) -> None:
        self._session_id = None

    def _ensure_session(self, first_text: str) -> str:
        if self._session_id:
            return self._session_id
        try:
            self._session_id = self.storage.create_session(title=(first_text or "New chat")[:60])
        except Exception:  # noqa: BLE001
            self._session_id = "local-no-storage"
        return self._session_id

    @staticmethod
    def _worker_running(worker: Optional[FunctionWorker]) -> bool:
        try:
            return worker is not None and worker.isRunning()
        except RuntimeError:
            # The C++ object was deleted after finishing (deleteLater).
            return False

    @property
    def agent_busy(self) -> bool:
        return self._worker_running(self._agent_worker)

    def submit_command(self, text: str) -> None:
        command = (text or "").strip()
        if not command:
            return
        if self.agent_busy:
            show_toast("Ember is already working — press Stop first.", "warning")
            return
        session_id = self._ensure_session(command)
        try:
            self.storage.add_message(session_id, "user", command)
        except Exception:  # noqa: BLE001
            pass
        self.show_page("home")
        self.home_page.append_user(command)
        self.home_page.begin_assistant()
        self.home_page.set_busy(True, "Thinking…")
        self.task_state_changed.emit(True)

        worker = FunctionWorker(lambda: self.agent.run(command, {}), parent=self)
        self._agent_worker = worker
        worker.result_ready.connect(self._on_agent_finished)
        worker.failed.connect(self._on_agent_failed)
        worker.finished.connect(worker.deleteLater)
        worker.start()
        self.refresh_status()

    def _on_agent_step(self, info: dict) -> None:
        if not isinstance(info, dict):
            return
        kind = str(info.get("type") or "")
        if kind == "routing":
            decision = info.get("decision") or {}
            if isinstance(decision, dict):
                self.home_page.show_routing(decision)
        elif kind == "tool_result":
            tool = str(info.get("tool") or "tool")
            result = info.get("result") or {}
            ok = bool(result.get("ok")) if isinstance(result, dict) else False
            output = ""
            if isinstance(result, dict):
                output = str(result.get("output") or result.get("error") or "")[:500]
            title = f"{'✓' if ok else '✗'} {tool} (step {info.get('step', '?')})"
            self.home_page.add_tool_card(title, output, "tool" if ok else "error")
        elif kind == "parse_error":
            self.home_page.add_tool_card(
                "⚠ Model response needed a repair",
                str(info.get("error") or "")[:400],
                "error",
            )
        # model_response steps are covered by token streaming.

    def _on_agent_state(self, label: str) -> None:
        if label:
            self.home_page.status_label.setText(label)
            self.routing_status_label.setText(label)

    def _finish_agent_ui(self, result: Optional[Dict], error_text: str = "") -> None:
        result = result or {}
        self.agent_finished.emit(dict(result))
        reply = str(result.get("reply") or error_text or "Ember finished with no reply.")
        self.home_page.finish_assistant(reply)
        self.home_page.set_busy(False)
        self.task_state_changed.emit(False)
        if self._session_id:
            try:
                self.storage.add_message(
                    self._session_id,
                    "assistant",
                    reply,
                    metadata={
                        "slot": result.get("slot"),
                        "steps": result.get("steps"),
                        "error": result.get("error"),
                        "ok": result.get("ok"),
                    },
                )
                self.storage.update_session(
                    self._session_id,
                    status="complete" if result.get("ok") else "error",
                    model_slot=result.get("slot"),
                    steps=int(result.get("steps") or 0),
                )
            except Exception:  # noqa: BLE001
                pass
        self._agent_worker = None
        try:
            self.history_page.refresh()
            self.notes_page.refresh()
        except Exception:  # noqa: BLE001
            pass
        self.refresh_status()

    def _on_agent_finished(self, result: object) -> None:
        data = result if isinstance(result, dict) else {"reply": str(result or "")}
        self._finish_agent_ui(data)

    def _on_agent_failed(self, message: str) -> None:
        self._finish_agent_ui({"ok": False, "error": "worker_failed"}, f"Ember hit an error: {message}")

    def stop_task(self) -> None:
        try:
            self.agent.request_stop()
        except Exception:  # noqa: BLE001
            pass
        self._bridge.cancel_pending()
        try:
            self.manager.request_cancel()
        except Exception:  # noqa: BLE001
            pass
        show_toast("Stop requested — Ember will halt at the next safe point.", "warning")
        self.home_page.set_busy(False, "Stopped")
        self.refresh_status()

    # ------------------------------------------------------------------ #
    # Model operations (off the GUI thread)
    # ------------------------------------------------------------------ #
    def _start_op(self, fn: Callable, on_result: Callable[[object], None], failure_prefix: str) -> None:
        if self._worker_running(self._op_worker):
            show_toast("Another model operation is running.", "warning")
            return
        worker = FunctionWorker(fn, parent=self)
        self._op_worker = worker

        def failed(message: str) -> None:
            show_toast(f"{failure_prefix}: {message}", "error")
            self.refresh_status()

        worker.result_ready.connect(on_result)
        worker.failed.connect(failed)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _load_slot(self, slot: str) -> None:
        if self.manager.task_running:
            self.manager.queue_switch(slot, reason="ui-load")
            show_toast(f"{slot.upper()} will load after the current task finishes.", "info")
            return
        show_toast(f"Loading {slot.upper()}…", "info")
        self._start_op(
            lambda: self.manager.load_slot(slot, reason="main-window load"),
            lambda ok: (
                show_toast(f"{slot.upper()} loaded." if ok else "Load failed — see Models warnings.", "success" if ok else "error"),
                self.models_page.refresh(),
                self.refresh_status(),
            ),
            "Load failed",
        )

    def _test_slot(self, slot: str) -> None:
        self.models_page.set_test_result(slot, "Testing…")
        self._start_op(
            lambda: self.manager.test_slot(slot, timeout_sec=120),
            lambda result: self._show_test_result(slot, result),
            "Test failed",
        )

    def _show_test_result(self, slot: str, result: object) -> None:
        data = result if isinstance(result, dict) else {}
        if data.get("ok"):
            rate = data.get("tokens_per_second")
            speed = f" · {float(rate):.1f} tok/s" if isinstance(rate, (int, float)) and rate else ""
            text = f"✓ {slot}: “{str(data.get('text') or '')[:160].strip()}”{speed}"
            kind = "success"
        else:
            text = f"✗ {slot}: {data.get('error') or 'test failed'}"
            kind = "error"
        self.models_page.set_test_result(slot, text)
        show_toast(text, kind)
        self.models_page.refresh()
        self.refresh_status()

    def _unload_model(self) -> None:
        self._start_op(
            lambda: self.manager.unload_all(),
            lambda ok: (
                show_toast("Model unloaded." if ok else "Could not unload while a task is running.", "success" if ok else "warning"),
                self.models_page.refresh(),
                self.refresh_status(),
            ),
            "Unload failed",
        )

    def _rescan_models(self) -> None:
        self._start_op(
            lambda: self.manager.scan(),
            lambda status: (
                self.models_page.refresh(status if isinstance(status, dict) else None),
                self.refresh_status(),
            ),
            "Rescan failed",
        )

    def _assign_slot(self, slot: str, filename: str) -> None:
        try:
            assigned = self.manager.assign_slot(slot, filename)
        except Exception as exc:  # noqa: BLE001
            show_toast(f"Assignment failed: {exc}", "error")
            return
        if assigned:
            show_toast(f"{slot.upper()} ← {filename}", "success")
        else:
            show_toast(f"Could not assign {slot.upper()}.", "warning")
        self._rescan_models()

    def _set_vision_enabled(self, enabled: bool) -> None:
        try:
            self.manager.set_slot_enabled("vision", bool(enabled))
        except Exception as exc:  # noqa: BLE001
            show_toast(f"Vision toggle failed: {exc}", "error")
            return
        show_toast(
            "Vision slot enabled." if enabled else "Vision slot disabled (default).",
            "info",
        )
        self.models_page.refresh()

    # ------------------------------------------------------------------ #
    # Notes / data helpers
    # ------------------------------------------------------------------ #
    def _show_sticky(self, text: str) -> None:
        note = StickyNote(text)
        self._stickies.append(note)
        note.show()
        note.raise_()

    def _clear_history_and_audit(self) -> None:
        try:
            self.storage.clear_history()
            self.storage.clear_audit()
        except Exception:  # noqa: BLE001
            pass
        self._session_id = None
        self.history_page.refresh()
        show_toast("History and audit log cleared.", "success")

    # ------------------------------------------------------------------ #
    # Config persistence / propagation
    # ------------------------------------------------------------------ #
    def _propagate_config(self) -> None:
        """Copy the user config into the manager's live config in place."""
        snapshot = copy.deepcopy(self.config)
        self.manager.config.clear()
        self.manager.config.update(snapshot)
        try:
            self.router.config = self.manager.config
            self.router.refresh_config()
        except Exception:  # noqa: BLE001
            pass
        self._bridge.set_timeout(self._confirmation_timeout())

    def _persist_config(self, _config: Optional[dict] = None) -> None:
        try:
            save_user_config(self.paths, self.config)
        except Exception as exc:  # noqa: BLE001
            show_toast(f"Could not save settings: {exc}", "error")
            return
        self._propagate_config()

    def _apply_settings(self) -> None:
        self._persist_config()
        theme = str((self.config.get("ui") or {}).get("theme") or "dark")
        self.setStyleSheet(build_stylesheet(theme))
        self.theme_changed.emit(theme)
        hotkey = self.config.get("hotkey") or {}
        self.hotkey_label.setText(
            str(hotkey.get("toggle_command") or "ctrl+alt+space").upper()
        )
        self.hotkey_changed.emit(
            str(hotkey.get("toggle_command") or "ctrl+alt+space"),
            str(hotkey.get("command_palette") or "ctrl+k"),
        )
        self.startup_changed.emit(bool((self.config.get("updates") or {}).get("start_with_windows")))
        self.settings_page.reload_from_config()
        self._rescan_models()
        self.refresh_status()
        show_toast("Settings saved.", "success")

    # ------------------------------------------------------------------ #
    # Onboarding + palette
    # ------------------------------------------------------------------ #
    def show_onboarding(self) -> None:
        wizard = OnboardingWizard(
            self.manager,
            self.paths,
            self.config,
            save_callback=self._persist_config,
            parent=self,
        )
        self._onboarding = wizard
        wizard.exec()
        self._onboarding = None
        self.models_page.refresh()
        self.refresh_status()
        self.settings_page.reload_from_config()

    def _palette_actions(self) -> List[Tuple[str, Callable[[], None]]]:
        actions: List[Tuple[str, Callable[[], None]]] = []
        for key, label, _icon in _PAGES:
            actions.append((f"Go to {label}", lambda k=key: self.show_page(k)))
        for slot in ("orchestrator", "coder", "backup"):
            actions.append((f"Load {slot} model", lambda s=slot: self._load_slot(s)))
            actions.append((f"Test {slot} speed", lambda s=slot: self._test_slot(s)))
        actions.extend(
            [
                ("Unload current model", self._unload_model),
                ("Rescan models", self._rescan_models),
                ("Stop current task", self.stop_task),
                ("Second opinion on current task", lambda: self.submit_command("Ember, second opinion: review the current situation carefully.")),
                ("New note", lambda: (self.show_page("notes"), self.notes_page.new_note())),
                ("Run first-run setup", self.show_onboarding),
                ("Clear chat", lambda: (self.home_page.clear_chat(), self._new_session())),
                ("Ask Ember anything…", lambda: (self.show_page("home"), self.home_page.focus_input())),
            ]
        )
        return actions

    def open_command_palette(self) -> None:
        dialog = _CommandPalette(self._palette_actions(), parent=self)
        dialog.exec()
