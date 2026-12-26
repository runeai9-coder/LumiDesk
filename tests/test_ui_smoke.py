"""Headless UI smoke tests (offscreen Qt): window, pages, notes, settings."""

from __future__ import annotations

import time

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _pump(app, seconds=0.6):
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        time.sleep(0.02)


@pytest.fixture()
def window(qapp, tmp_path, repo_config):
    from core.model_manager import ModelManager
    from core.router import Router
    from core.storage import Storage, StoragePaths, ensure_user_config
    from ui.main_window import MainWindow

    paths = StoragePaths.from_config(None, tmp_path / "appdata").ensure()
    loaded = ensure_user_config(paths)
    config = loaded.config
    storage = Storage(paths)
    manager = ModelManager(config_path=str(paths.config_path), config=config)
    manager.scan()
    router = Router(manager)
    win = MainWindow(manager, router, storage, paths, config, show_onboarding=False)
    win.show()
    _pump(qapp, 0.8)
    yield win
    win.close()
    _pump(qapp, 0.2)
    storage.close()


def test_window_builds_with_all_pages(qapp, window):
    assert set(window.pages) == {"home", "models", "notes", "history", "skills", "settings"}
    # Headless offscreen screens may be smaller than a desktop display;
    # the window requests 1180x760 and must at least be usable.
    assert window.width() >= 800 and window.height() >= 500
    for key in window.pages:
        window.show_page(key)
        _pump(qapp, 0.15)
        assert window.stack.currentWidget() is window.pages[key]


def test_notes_page_crud(qapp, window):
    window.show_page("notes")
    window.notes_page.new_note()
    window.notes_page.editor.setPlainText("smoke test note")
    window.notes_page.save_current()
    _pump(qapp, 0.3)
    notes = window.storage.list_notes()
    assert any("smoke test note" in n["text"] for n in notes)


def test_settings_save_propagates_to_manager(qapp, window):
    window.show_page("settings")
    window.settings_page.n_ctx_spin.setValue(8192)
    window.settings_page._save()
    _pump(qapp, 0.5)
    assert window.config["inference"]["n_ctx"] == 8192
    assert window.manager.config["inference"]["n_ctx"] == 8192
    # Restore the factory default for hygiene.
    window.settings_page.n_ctx_spin.setValue(4096)
    window.settings_page._save()
    _pump(qapp, 0.3)


def test_note_fast_path_through_agent_worker(qapp, window):
    window.submit_command("note to self: via agent worker")
    for _ in range(60):
        _pump(qapp, 0.1)
        if not window.agent_busy:
            break
    assert window.agent_busy is False
    texts = [n["text"] for n in window.storage.list_notes()]
    assert any("via agent worker" in t for t in texts)
    sessions = window.storage.list_sessions()
    assert sessions and sessions[0]["status"] == "complete"


def test_overlay_states_render(qapp, window):
    from ui.overlay import CircularOverlay

    overlay = CircularOverlay()
    overlay.show()
    _pump(qapp, 0.3)
    for state in (
        "IDLE",
        "LOADING",
        "ORCHESTRATOR_ACTIVE",
        "CODER_ACTIVE",
        "BACKUP_ACTIVE",
        "VISION_ACTIVE",
        "SWITCHING",
        "ERROR",
    ):
        overlay.set_state(state, window.manager.get_status())
        _pump(qapp, 0.05)
    assert overlay.width() == 64 and overlay.height() == 64
    overlay.close()


def test_hotkey_parsing():
    import main as entry

    modifiers, vk = entry.parse_hotkey("ctrl+alt+space")
    assert modifiers & entry.MOD_CONTROL
    assert modifiers & entry.MOD_ALT
    assert modifiers & entry.MOD_NOREPEAT
    assert vk == 0x20
    with pytest.raises(ValueError):
        entry.parse_hotkey("ctrl+banana")
