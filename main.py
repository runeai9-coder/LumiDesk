"""
main.py
=======
Water Flow 🍁 entry point.

Wires together:
  * core.ModelManager   (scan / load / switch / VRAM cleanup / OOM fallback)
  * core.Router         (orchestrator / coder / backup routing)
  * core.AgentLoop      (observe -> plan -> act, max 15 steps)
  * core.ToolBox        (Windows actions + safety gate)
  * ui.overlay          (circular overlay, command bubble, sticky notes, models panel)

Plus: system tray, global hotkey (Ctrl+PageUp), and threaded workers so the
heavy model loads / inference never block the UI thread.

Windows-only app. Run with:  python main.py
"""

from __future__ import annotations

import sys
import threading
from typing import List, Optional

from PySide6.QtCore import QObject, QThread, Qt, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication, QMessageBox, QSystemTrayIcon, QMenu,
)

from core.agent_loop import AgentLoop
from core.model_manager import ModelManager
from core.router import Router
from core.tools import ToolBox
from ui.overlay import (
    CircularOverlay, CommandBubble, ModelsPanel, StickyNote, copy_model_files,
)


# --------------------------------------------------------------------------- #
# Bridges: let worker threads talk to the UI thread safely
# --------------------------------------------------------------------------- #
class ModelBridge(QObject):
    model_state = Signal(object, dict)
    agent_state = Signal(str)
    log = Signal(str)


class ConfirmBridge(QObject):
    request = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self._event = threading.Event()
        self._result = False

    def ask(self, text: str) -> bool:
        self._event.clear()
        self._result = False
        self.request.emit(text)
        self._event.wait(120)
        return self._result

    def _on_request(self, text: str) -> None:
        box = QMessageBox(
            QMessageBox.Icon.Question, "Ember safety check", text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        self._result = box.exec() == QMessageBox.StandardButton.Yes
        self._event.set()


class NoteBridge(QObject):
    create = Signal(str)


# --------------------------------------------------------------------------- #
# Worker: run a callable in a background thread, emit its result
# --------------------------------------------------------------------------- #
class Worker(QThread):
    task_done = Signal(object)

    def __init__(self, target, *args, **kwargs) -> None:
        super().__init__()
        self._target = target
        self._args = args
        self._kwargs = kwargs

    def run(self) -> None:  # noqa: D401
        try:
            result = self._target(*self._args, **self._kwargs)
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "error": str(exc)}
        self.task_done.emit(result)


# --------------------------------------------------------------------------- #
# Global hotkey (Ctrl+PageUp) via low-level keyboard hook (Windows)
# --------------------------------------------------------------------------- #
try:
    import ctypes
    from ctypes import wintypes
    _HAS_WIN = hasattr(ctypes, "windll")
except Exception:  # noqa: BLE001
    _HAS_WIN = False

WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
VK_PRIOR = 0x21
VK_CONTROL = 0x11


class GlobalHotkey(QObject):
    toggled = Signal()

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._hook = None
        self._ctrl = False
        self._prior_down = False
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if not _HAS_WIN:
            return
        HOOKPROC = ctypes.WINFUNCTYPE(  # type: ignore[attr-defined]
            ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM
        )

        def proc(n_code, w_param, l_param):  # noqa: ANN001
            try:
                if n_code >= 0:
                    vk = ctypes.cast(l_param, ctypes.POINTER(wintypes.DWORD))[0]  # type: ignore[arg-type]
                    if w_param == WM_KEYDOWN:
                        if vk == VK_CONTROL:
                            self._ctrl = True
                        elif vk == VK_PRIOR and self._ctrl and not self._prior_down:
                            self._prior_down = True
                            self.toggled.emit()
                    elif w_param == WM_KEYUP:
                        if vk == VK_CONTROL:
                            self._ctrl = False
                        elif vk == VK_PRIOR:
                            self._prior_down = False
            except Exception:  # noqa: BLE001
                pass
            return ctypes.windll.user32.CallNextHookEx(0, n_code, w_param, l_param)  # type: ignore[attr-defined]

        self._proc = HOOKPROC(proc)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        self._hook = user32.SetWindowsHookExW(13, self._proc, None, 0)
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), 0, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        if self._hook:
            user32.UnhookWindowsHookEx(self._hook)


# --------------------------------------------------------------------------- #
# App icon
# --------------------------------------------------------------------------- #
def make_icon() -> QIcon:
    pm = QPixmap(32, 32)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setBrush(QColor("#E8A33D"))
    p.setPen(Qt.NoPen)
    p.drawEllipse(2, 2, 28, 28)
    p.setPen(QColor("#1c140a"))
    p.setFont(QFont("Segoe UI", 14, QFont.Bold))
    p.drawText(pm.rect(), Qt.AlignCenter, "🍁")
    p.end()
    return QIcon(pm)


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main() -> None:
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("Water Flow")

    # ---- core ----
    manager = ModelManager(config_path="config.json")
    router = Router(manager, manager.config)
    tools = ToolBox(
        confirm=None,  # set below after bridges exist
        on_create_note=None,  # set below
    )
    agent_loop = None  # created after bridges (needs callbacks)

    # ---- bridges ----
    model_bridge = ModelBridge()
    confirm_bridge = ConfirmBridge()
    note_bridge = NoteBridge()

    tools.confirm = confirm_bridge.ask
    tools.on_create_note = lambda text: note_bridge.create.emit(text)
    # Show the confirmation dialog on the UI thread (ask() is called from a
    # worker thread and blocks on the event until the user answers).
    confirm_bridge.request.connect(confirm_bridge._on_request)

    # ---- UI ----
    cfg_ui = manager.config.get("ui", {})
    radius = int(cfg_ui.get("overlay_radius_px", 34))
    overlay = CircularOverlay(radius=radius)
    bubble = CommandBubble()
    models_panel = ModelsPanel(manager)
    tray = QSystemTrayIcon(make_icon(), app)
    tray.setToolTip("Water Flow — Ember")

    agent_loop = AgentLoop(
        manager, router, tools, manager.config,
        on_step=lambda info: model_bridge.log.emit(
            f"[step {info.get('step')}] {info.get('tool', info.get('slot', ''))}"
        ),
        on_state=lambda s: model_bridge.agent_state.emit(s),
    )

    # ---- model callbacks -> UI ----
    manager.on_state_change = lambda s, st: model_bridge.model_state.emit(s, st)
    manager.on_log = lambda m: model_bridge.log.emit(m)

    ACTIVE_WORKERS: List[Worker] = []

    def spawn(target, *args, **kwargs) -> Worker:
        w = Worker(target, *args, **kwargs)
        ACTIVE_WORKERS.append(w)
        w.task_done.connect(lambda *_: ACTIVE_WORKERS.remove(w) if w in ACTIVE_WORKERS else None)
        w.start()
        return w

    # ---- state routing ----
    def on_model_state(state, status: dict) -> None:
        name = state.value if hasattr(state, "value") else str(state)
        overlay.set_state(name, status)
        models_panel.refresh()

    def on_agent_state(label: str) -> None:
        overlay.set_agent_state(label)

    model_bridge.model_state.connect(on_model_state)
    model_bridge.agent_state.connect(on_agent_state)
    model_bridge.log.connect(lambda m: print(f"[ember] {m}"))

    def on_create_note(text: str) -> None:
        note = StickyNote(text)
        note.show()
        note.raise_()

    note_bridge.create.connect(on_create_note)

    # ---- command bubble ----
    def toggle_command() -> None:
        # Re-show the circle first if Esc x2 hid it.
        if not overlay.isVisible():
            overlay.show()
            overlay.raise_()
        if bubble.isVisible():
            bubble.hide()
        else:
            bubble._position_under_overlay()
            bubble.show()
            bubble.raise_()
            bubble.activateWindow()

    def stop_everything() -> None:
        if agent_loop is not None:
            agent_loop.request_stop()
        bubble.hide()
        overlay.hide()

    bubble.on_stop = stop_everything  # type: ignore[attr-defined]

    def on_submit(text: str) -> None:
        bubble.set_reply("Thinking…")
        ctx = {"window_title": tools.get_active_window_title().get("output", "")}
        spawn(agent_loop.run, text, ctx).task_done.connect(
            lambda r: _on_agent_done(r)
        )

    def _on_agent_done(r: dict) -> None:
        reply = r.get("reply", "(no reply)")
        bubble.set_reply(reply)
        overlay.set_agent_state("IDLE")
        print(f"[ember] reply ({r.get('slot')}, {r.get('steps')} steps): {reply[:200]}")

    bubble.submitted.connect(on_submit)
    overlay.command_toggled.connect(toggle_command)
    overlay.stop_requested.connect(stop_everything)
    overlay.quit_requested.connect(app.quit)

    # ---- drag-drop .gguf onto overlay ----
    def on_files_dropped(paths: List[str]) -> None:
        results = copy_model_files(
            paths, manager.config.get("model_dir", "models")
        )
        for name, ok, msg in results:
            print(f"[drop] {name}: {'OK' if ok else 'skip'} ({msg})")
        on_rescan()
        # Open/update the Models panel so the new assignment is visible.
        models_panel.refresh()
        models_panel.show()
        models_panel.raise_()

    overlay.files_dropped.connect(on_files_dropped)

    # ---- models panel ----
    def on_rescan() -> None:
        manager.scan()
        if manager.slot_paths.get("orchestrator") and manager.current_slot is None:
            spawn(manager.load_slot, "orchestrator", "rescan")
        else:
            models_panel.refresh()

    def on_assign(slot: str, path: str) -> None:
        manager.assign_slot(slot, path)
        if slot == "orchestrator" and manager.current_slot is None:
            spawn(manager.load_slot, "orchestrator", "manual-assign")
        models_panel.refresh()

    models_panel.rescan_requested.connect(on_rescan)
    models_panel.assign_requested.connect(on_assign)
    overlay.models_requested.connect(
        lambda: (models_panel.refresh(), models_panel.show(), models_panel.raise_())
    )
    overlay.rescan_requested.connect(on_rescan)

    # ---- tray ----
    menu = QMenu()
    act_toggle = menu.addAction("Toggle Ember (Ctrl+PageUp)")
    act_models = menu.addAction("Models…")
    act_rescan = menu.addAction("Rescan models")
    menu.addSeparator()
    act_quit = menu.addAction("Quit")
    act_toggle.triggered.connect(toggle_command)
    act_models.triggered.connect(lambda: (models_panel.refresh(), models_panel.show(), models_panel.raise_()))
    act_rescan.triggered.connect(on_rescan)
    act_quit.triggered.connect(app.quit)
    tray.setContextMenu(menu)
    tray.activated.connect(lambda reason: toggle_command() if reason == QSystemTrayIcon.Trigger else None)
    tray.show()

    # ---- global hotkey ----
    hotkey = GlobalHotkey()
    hotkey.toggled.connect(toggle_command)
    hotkey.start()

    # ---- startup: scan + load orchestrator (in worker) ----
    overlay.set_state("LOADING")
    spawn(manager.startup).task_done.connect(
        lambda r: models_panel.refresh()
    )

    overlay.show()
    sys.exit(app.exec())



if __name__ == "__main__":
    main()
