"""\
main.py — Water Flow 🍁 entry point (v0.2).

Boot sequence:

1. Per-Monitor DPI awareness (before any window exists).
2. User config + storage under ``%APPDATA%/WaterFlow`` (factory defaults
   copied from the repo ``config.json`` on first run).
3. ``ModelManager`` + ``Router``; the ``MainWindow`` builds its own
   agent/tools/observer wiring on top of them.
4. Desktop orb + command bubble, system tray, and a global hotkey thread
   using ``RegisterHotKey`` (default **Ctrl+Alt+Space**) — no low-level
   keyboard hook.  Registration failure shows a toast instead of failing
   silently.
5. Orchestrator auto-loads in a worker thread.  Closing the main window
   hides it to the tray; quit from the tray menu or the orb menu.

The model always runs in a spawned ``model_host`` worker process owned by
``ModelManager`` — never in this GUI process (unless the explicit
``WATERFLOW_ALLOW_INPROCESS_MODEL=1`` opt-in is set).

Windows 10/11 · Python 3.11 · PySide6.  Run with:  python main.py
"""

from __future__ import annotations

import argparse
import ctypes
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, Optional, Tuple

from PySide6.QtCore import QObject, QSettings, QThread, QTimer, Signal
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from core.logger import configure_logging, get_logger
from core.model_manager import ModelManager
from core.observer import set_per_monitor_dpi_awareness
from core.router import Router
from core.storage import Storage, StoragePaths, ensure_user_config, install_crash_hook
from ui.main_window import MainWindow
from ui.overlay import CircularOverlay, CommandBubble, show_toast
from ui.theme import build_stylesheet, make_ember_icon
from ui.workers import FunctionWorker
from version import APP_NAME, __version__

logger = get_logger("main")
_IS_WINDOWS = sys.platform == "win32"

# --------------------------------------------------------------------------- #
# Global hotkey via RegisterHotKey (no WH_KEYBOARD_LL hook)
# --------------------------------------------------------------------------- #

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012

_KEY_NAMES: Dict[str, int] = {
    "space": 0x20,
    "tab": 0x09,
    "esc": 0x1B,
    "escape": 0x1B,
    "enter": 0x0D,
    "return": 0x0D,
    "backspace": 0x08,
    "delete": 0x2E,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pgup": 0x21,
    "pagedown": 0x22,
    "pgdn": 0x22,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    "caps": 0x14,
    "capslock": 0x14,
    "insert": 0x2D,
}
for _i in range(1, 25):
    _KEY_NAMES[f"f{_i}"] = 0x70 + (_i - 1)


def parse_hotkey(spec: str) -> Tuple[int, int]:
    """Parse ``\"ctrl+alt+space\"`` into ``(modifiers, virtual_key)``."""
    tokens = [t.strip().lower() for t in str(spec or "").split("+") if t.strip()]
    if not tokens:
        raise ValueError("Empty hotkey specification.")
    modifiers = MOD_NOREPEAT
    virtual_key: Optional[int] = None
    for token in tokens:
        if token in ("ctrl", "control"):
            modifiers |= MOD_CONTROL
        elif token == "alt":
            modifiers |= MOD_ALT
        elif token == "shift":
            modifiers |= MOD_SHIFT
        elif token in ("win", "windows", "meta"):
            modifiers |= MOD_WIN
        elif len(token) == 1 and token.isalnum():
            virtual_key = ord(token.upper())
        elif token in _KEY_NAMES:
            virtual_key = _KEY_NAMES[token]
        else:
            raise ValueError(f"Unknown hotkey key: {token!r}")
    if virtual_key is None:
        raise ValueError(f"Hotkey {spec!r} has no main key.")
    return modifiers, virtual_key


class HotkeyThread(QThread):
    """Dedicated message-loop thread owning the RegisterHotKey bindings."""

    pressed = Signal(int)
    registration_failed = Signal(str)

    def __init__(
        self,
        bindings: Dict[int, Tuple[int, int]],
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self._bindings = dict(bindings)
        self._thread_id = 0

    def run(self) -> None:  # noqa: D401 - QThread entry point
        if not _IS_WINDOWS:
            self.registration_failed.emit("Global hotkeys are only available on Windows.")
            return
        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        self._thread_id = int(kernel32.GetCurrentThreadId())
        failures = []
        registered = []
        for hotkey_id, (modifiers, vk) in sorted(self._bindings.items()):
            ok = user32.RegisterHotKey(None, ctypes.c_int(hotkey_id), ctypes.c_uint(modifiers), ctypes.c_uint(vk))
            if ok:
                registered.append(hotkey_id)
            else:
                failures.append(hotkey_id)
        if failures:
            self.registration_failed.emit(
                "Hotkey already registered by another application (id(s): "
                + ", ".join(str(x) for x in failures)
                + "). Ember will keep running; use the tray/orb instead."
            )
        if not registered:
            return
        class _Msg(ctypes.Structure):
            _fields_ = [
                ("hwnd", ctypes.c_void_p),
                ("message", ctypes.c_uint),
                ("wParam", ctypes.c_size_t),
                ("lParam", ctypes.c_size_t),
                ("time", ctypes.c_uint),
                ("pt_x", ctypes.c_long),
                ("pt_y", ctypes.c_long),
            ]

        msg = _Msg()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == WM_HOTKEY:
                self.pressed.emit(int(msg.wParam))
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        for hotkey_id in registered:
            user32.UnregisterHotKey(None, ctypes.c_int(hotkey_id))

    def stop(self) -> None:
        if _IS_WINDOWS and self._thread_id:
            try:
                ctypes.windll.user32.PostThreadMessageW(  # type: ignore[attr-defined]
                    ctypes.c_uint(self._thread_id), ctypes.c_uint(WM_QUIT), ctypes.c_size_t(0), ctypes.c_size_t(0)
                )
            except Exception:  # noqa: BLE001
                pass


class HotkeyManager(QObject):
    """Owns the hotkey thread; ids 1 = toggle orb command, 2 = palette."""

    toggle_pressed = Signal()
    palette_pressed = Signal()
    registration_failed = Signal(str)

    ID_TOGGLE = 1
    ID_PALETTE = 2

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._thread: Optional[HotkeyThread] = None

    def start(self, toggle_spec: str, palette_spec: str) -> None:
        bindings: Dict[int, Tuple[int, int]] = {}
        for hotkey_id, spec in ((self.ID_TOGGLE, toggle_spec), (self.ID_PALETTE, palette_spec)):
            try:
                bindings[hotkey_id] = parse_hotkey(spec)
            except ValueError as exc:
                self.registration_failed.emit(f"Invalid hotkey {spec!r}: {exc}")
        if not bindings:
            return
        self.stop()
        thread = HotkeyThread(bindings, parent=self)
        self._thread = thread
        thread.pressed.connect(self._on_pressed)
        thread.registration_failed.connect(self.registration_failed.emit)
        thread.finished.connect(thread.deleteLater)
        thread.start()

    def reconfigure(self, toggle_spec: str, palette_spec: str) -> None:
        logger.info("Re-registering hotkeys: toggle=%s palette=%s", toggle_spec, palette_spec)
        self.start(toggle_spec, palette_spec)

    def _on_pressed(self, hotkey_id: int) -> None:
        if hotkey_id == self.ID_TOGGLE:
            self.toggle_pressed.emit()
        elif hotkey_id == self.ID_PALETTE:
            self.palette_pressed.emit()

    def stop(self) -> None:
        thread = self._thread
        self._thread = None
        if thread is not None:
            try:
                thread.pressed.disconnect()
                thread.registration_failed.disconnect()
            except Exception:  # noqa: BLE001
                pass
            thread.stop()
            thread.wait(2000)


# --------------------------------------------------------------------------- #
# Start-with-Windows (HKCU Run key)
# --------------------------------------------------------------------------- #

_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_RUN_VALUE = "Water Flow"


def _startup_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    python = Path(sys.executable)
    pythonw = python.with_name("pythonw.exe")
    exe = pythonw if pythonw.exists() else python
    main_py = Path(__file__).resolve().parent / "main.py"
    return f'"{exe}" "{main_py}"'


def apply_startup_setting(enabled: bool) -> bool:
    """Add/remove the HKCU Run entry.  Returns True on success (or non-Windows no-op)."""
    if not _IS_WINDOWS:
        logger.info("Start-with-Windows setting ignored on this platform.")
        return False
    try:
        import winreg

        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE)
        try:
            if enabled:
                winreg.SetValueEx(key, _RUN_VALUE, 0, winreg.REG_SZ, _startup_command())
            else:
                try:
                    winreg.DeleteValue(key, _RUN_VALUE)
                except FileNotFoundError:
                    pass
        finally:
            winreg.CloseKey(key)
        logger.info("Start-with-Windows %s", "enabled" if enabled else "disabled")
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not update startup registration: %s", exc)
        return False


# --------------------------------------------------------------------------- #
# Hide-main-window-to-tray filter
# --------------------------------------------------------------------------- #


class _HideOnCloseFilter(QObject):
    def __init__(self, window: MainWindow, state: SimpleNamespace, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._window = window
        self._state = state

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        from PySide6.QtCore import QEvent

        if watched is self._window and event.type() == QEvent.Close and not self._state.quitting:
            config = getattr(self._window, "config", {}) or {}
            if bool((config.get("ui") or {}).get("remember_window_geometry", True)):
                try:
                    QSettings("WaterFlow", "WaterFlow").setValue(
                        "main_window_geometry", self._window.saveGeometry()
                    )
                except Exception:  # noqa: BLE001
                    pass
            self._window.hide()
            show_toast("Water Flow keeps running in the tray. Right-click the tray icon to quit.", "info")
            return True
        return super().eventFilter(watched, event)


# --------------------------------------------------------------------------- #
# App assembly
# --------------------------------------------------------------------------- #


def _rescan_async(window: MainWindow, manager: ModelManager) -> None:
    worker = FunctionWorker(lambda: manager.scan(), parent=window)

    def done(result: object) -> None:
        status = result if isinstance(result, dict) else None
        window.models_page.refresh(status)
        window.refresh_status()

    worker.result_ready.connect(done)
    worker.failed.connect(lambda msg: show_toast(f"Rescan failed: {msg}", "error"))
    worker.finished.connect(worker.deleteLater)
    worker.start()


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(prog="water-flow", description="Water Flow — Ember desktop assistant")
    parser.add_argument("--skip-onboarding", action="store_true", help="Do not show first-run setup")
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {__version__}")
    args = parser.parse_args(argv)

    # Per-Monitor DPI awareness must be set before QApplication/window creation.
    try:
        set_per_monitor_dpi_awareness()
    except Exception as exc:  # noqa: BLE001
        print(f"[waterflow] DPI awareness failed: {exc}", file=sys.stderr)

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName(APP_NAME)
    app.setOrganizationName("WaterFlow")
    app.setApplicationVersion(__version__)

    paths = StoragePaths.from_config().ensure()
    loaded = ensure_user_config(paths)
    config: dict = loaded.config
    for warning in loaded.warnings:
        print(f"[waterflow] config: {warning}", file=sys.stderr)
    logging_cfg = config.get("logging") or {}
    configure_logging(
        paths,
        level=str(logging_cfg.get("level") or "INFO"),
        max_bytes=int(logging_cfg.get("max_bytes") or 5 * 1024 * 1024),
        backup_count=int(logging_cfg.get("backup_count") or 5),
    )
    install_crash_hook(paths)
    app.setStyleSheet(build_stylesheet(str((config.get("ui") or {}).get("theme") or "dark")))

    storage = Storage(paths)
    manager = ModelManager(config_path=str(paths.config_path), config=config)
    manager.scan()  # header-only scan so slot paths exist for the first paint
    router = Router(manager, manager.config)

    state = SimpleNamespace(quitting=False)
    window = MainWindow(
        manager,
        router,
        storage,
        paths,
        config,
        show_onboarding=not args.skip_onboarding,
    )
    window.setWindowTitle(f"{APP_NAME} 🍁")
    hide_filter = _HideOnCloseFilter(window, state, parent=window)
    window.installEventFilter(hide_filter)

    ui_cfg = config.get("ui") or {}
    radius = int(ui_cfg.get("overlay_radius_px") or 32)
    overlay = CircularOverlay(radius=radius)
    bubble = CommandBubble()

    # ---- bubble <-> main window --------------------------------------- #
    def toggle_command() -> None:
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

    def submit_from_bubble(text: str) -> None:
        bubble.set_reply("Working…")
        bubble.set_task_active(True)
        window.submit_command(text)

    bubble.submitted.connect(submit_from_bubble)
    bubble.stop_requested.connect(window.stop_task)
    window.agent_finished.connect(
        lambda result: bubble.set_reply(
            str((result or {}).get("reply") or "Ember finished with no reply.")
        )
    )
    window.task_state_changed.connect(lambda busy: bubble.set_task_active(bool(busy)))

    # ---- orb ------------------------------------------------------------ #
    def show_main() -> None:
        window.show()
        window.raise_()
        window.activateWindow()

    overlay.command_toggled.connect(toggle_command)
    overlay.open_main_requested.connect(show_main)
    overlay.models_requested.connect(lambda: (window.show_page("models"), show_main()))
    overlay.rescan_requested.connect(lambda: _rescan_async(window, manager))
    overlay.stop_requested.connect(window.stop_task)
    overlay.quit_requested.connect(app.quit)

    def on_files_dropped(paths_list) -> None:
        show_toast("Model import finished — rescanning.", "success")
        _rescan_async(window, manager)

    overlay.files_dropped.connect(on_files_dropped)

    # ---- tray ------------------------------------------------------------ #
    tray = QSystemTrayIcon(make_ember_icon(64), app)
    tray.setToolTip(f"{APP_NAME} 🍁 — Ember")
    menu = QMenu()
    hotkey_cfg = config.get("hotkey") or {}
    toggle_spec = str(hotkey_cfg.get("toggle_command") or "ctrl+alt+space")
    palette_spec = str(hotkey_cfg.get("command_palette") or "ctrl+k")
    act_open = menu.addAction(f"Open {APP_NAME}")
    act_toggle = menu.addAction(f"Toggle Ember ({toggle_spec.upper()})")
    act_models = menu.addAction("Models…")
    act_rescan = menu.addAction("Rescan models")
    act_stop = menu.addAction("Stop Ember")
    menu.addSeparator()
    act_quit = menu.addAction("Quit")
    act_open.triggered.connect(show_main)
    act_toggle.triggered.connect(toggle_command)
    act_models.triggered.connect(lambda: (window.show_page("models"), show_main()))
    act_rescan.triggered.connect(lambda: _rescan_async(window, manager))
    act_stop.triggered.connect(window.stop_task)
    act_quit.triggered.connect(app.quit)
    tray.setContextMenu(menu)
    tray.activated.connect(
        lambda reason: toggle_command() if reason == QSystemTrayIcon.Trigger else None
    )
    tray.show()

    # ---- hotkeys --------------------------------------------------------- #
    hotkeys = HotkeyManager(app)

    def on_hotkey_failed(message: str) -> None:
        logger.warning(message)
        show_toast(message, "warning")

    hotkeys.registration_failed.connect(on_hotkey_failed)
    hotkeys.toggle_pressed.connect(toggle_command)
    hotkeys.palette_pressed.connect(lambda: (show_main(), window.open_command_palette()))
    hotkeys.start(toggle_spec, palette_spec)

    def on_hotkeys_changed(new_toggle: str, new_palette: str) -> None:
        act_toggle.setText(f"Toggle Ember ({new_toggle.upper()})")
        hotkeys.reconfigure(new_toggle, new_palette)

    window.hotkey_changed.connect(on_hotkeys_changed)
    window.startup_changed.connect(
        lambda enabled: (
            apply_startup_setting(bool(enabled))
            or show_toast("Could not update the Windows startup entry (see log).", "warning")
        )
    )
    window.theme_changed.connect(lambda theme: app.setStyleSheet(build_stylesheet(theme)))
    if bool((config.get("updates") or {}).get("start_with_windows")):
        apply_startup_setting(True)

    # ---- periodic orb/tray sync ------------------------------------------ #
    def sync_orb() -> None:
        try:
            status = manager.get_status()
        except Exception:  # noqa: BLE001
            status = {}
        overlay.set_state(str(status.get("state") or "IDLE"), status)
        overlay.set_task_active(bool(status.get("task_running")) or window.agent_busy)
        slot = status.get("current_slot")
        tray.setToolTip(f"{APP_NAME} 🍁 — {str(slot).upper() if slot else 'no model loaded'}")

    sync_timer = QTimer(app)
    sync_timer.timeout.connect(sync_orb)
    sync_timer.start(700)
    sync_orb()

    # ---- startup model load (worker thread; UI never blocks) ------------- #
    overlay.set_state("LOADING")
    loader = FunctionWorker(manager.startup, parent=app)

    def on_startup_done(_result: object) -> None:
        window.models_page.refresh()
        window.refresh_status()
        sync_orb()

    loader.result_ready.connect(on_startup_done)
    loader.failed.connect(lambda msg: show_toast(f"Startup load failed: {msg}", "error"))
    loader.finished.connect(loader.deleteLater)
    loader.start()

    def on_quit() -> None:
        state.quitting = True
        hotkeys.stop()
        try:
            router.shutdown()
        except Exception:  # noqa: BLE001
            pass
        try:
            manager.shutdown()
        except Exception:  # noqa: BLE001
            pass
        try:
            storage.close()
        except Exception:  # noqa: BLE001
            pass

    app.aboutToQuit.connect(on_quit)

    overlay.show()
    if not bool((config.get("app") or {}).get("first_run_completed")):
        show_main()
    logger.info("Water Flow %s started (AppData: %s)", __version__, paths.root)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
