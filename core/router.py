"""
core/router.py
==============
Decides which model slot Ember should use for a given command and screen context,
and drives the ModelManager to perform the switch.

Routing rules (see ARCHITECTURE.md):
  * backup keywords ("second opinion", "backup", ...)  -> Backup
  * coding keywords OR active IDE window title         -> Coder
  * otherwise                                          -> Orchestrator

Lifecycle rules:
  * After a Coder task, an idle timer (default 90s) unloads Coder and reloads
    Orchestrator.
  * On task failure / verification failure, or when the user asks for a backup,
    Ember switches to Backup, handles it, then returns to Orchestrator.
"""

from __future__ import annotations

import threading
from typing import Callable, List, Optional

from .model_manager import ModelManager, ModelState, SLOTS


class Router:
    def __init__(self, manager: ModelManager, config: Optional[dict] = None):
        self.manager = manager
        self.config = config if config is not None else manager.config

        routing = self.config.get("routing", {})
        self.coding_keywords: List[str] = [
            k.lower() for k in routing.get("coding_keywords", [])
        ]
        self.ide_window_titles: List[str] = [
            t.lower() for t in routing.get("ide_window_titles", [])
        ]
        self.backup_keywords: List[str] = [
            k.lower() for k in routing.get("backup_keywords", [])
        ]
        self.coder_idle_timeout: int = int(
            routing.get("coder_idle_timeout_sec", 90)
        )

        self._coder_idle_timer: Optional[threading.Timer] = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ #
    # Decision
    # ------------------------------------------------------------------ #
    def decide_slot(self, command: str, window_title: str = "") -> str:
        cmd = (command or "").lower()
        title = (window_title or "").lower()

        if any(k in cmd for k in self.backup_keywords):
            return "backup"

        coding_by_cmd = any(k in cmd for k in self.coding_keywords)
        coding_by_window = any(t in title for t in self.ide_window_titles)
        if coding_by_cmd or coding_by_window:
            return "coder"

        return "orchestrator"

    # ------------------------------------------------------------------ #
    # Activation / switching
    # ------------------------------------------------------------------ #
    def activate(self, slot: str, reason: str = "") -> bool:
        """Ensure `slot` is loaded. Falls back to Orchestrator on failure."""
        if slot not in SLOTS:
            return False
        ok = self.manager.load_slot(slot, reason=reason)
        if not ok and slot != "orchestrator":
            # Recover gracefully: if the requested slot is missing/broken,
            # attempt to keep the app alive on the Orchestrator.
            self.manager.load_slot("orchestrator", reason="fallback-after-failure")
        return self.manager.current_slot is not None

    def route(self, command: str, window_title: str = "") -> str:
        """Decide the slot for a command, activate it, manage coder idle timer."""
        slot = self.decide_slot(command, window_title)
        self.activate(slot, reason="router")

        # Manage the coder idle -> orchestrator return.
        if slot == "coder":
            self._schedule_coder_idle()
        else:
            self._cancel_coder_idle()

        return self.manager.current_slot or "orchestrator"

    # ------------------------------------------------------------------ #
    # Coder idle return
    # ------------------------------------------------------------------ #
    def _schedule_coder_idle(self) -> None:
        with self._lock:
            if self._coder_idle_timer is not None:
                self._coder_idle_timer.cancel()
            timer = threading.Timer(self.coder_idle_timeout, self._return_to_orchestrator)
            timer.daemon = True
            self._coder_idle_timer = timer
            timer.start()

    def _cancel_coder_idle(self) -> None:
        with self._lock:
            if self._coder_idle_timer is not None:
                self._coder_idle_timer.cancel()
                self._coder_idle_timer = None

    def _return_to_orchestrator(self) -> None:
        with self._lock:
            self._coder_idle_timer = None
        # Only return if we are still idling on the Coder.
        if self.manager.current_slot == "coder" and self.manager.state == ModelState.CODER_ACTIVE:
            self.activate("orchestrator", reason="coder-idle-timeout")

    def mark_coding_active(self) -> None:
        """Call whenever a new coding command arrives, to reset the idle timer."""
        self._schedule_coder_idle()

    # ------------------------------------------------------------------ #
    # Backup / recovery
    # ------------------------------------------------------------------ #
    def second_opinion(self) -> bool:
        """Switch to Backup for a second opinion.

        Returns True if Backup is now active (caller should generate, then call
        return_to_orchestrator()).
        """
        ok = self.activate("backup", reason="second-opinion")
        return ok and self.manager.current_slot == "backup"

    def handle_failure(self) -> bool:
        """Called when a task fails verification: switch to Backup for recovery."""
        return self.second_opinion()

    def return_to_orchestrator(self) -> bool:
        """Return Ember to the Orchestrator after a backup/secondary task."""
        self._cancel_coder_idle()
        return self.activate("orchestrator", reason="return-to-orchestrator")

    def on_task_finished(self) -> None:
        """Called by the agent loop when a task completes.

        If we are on Coder, (re)start the idle countdown back to Orchestrator.
        """
        if self.manager.current_slot == "coder":
            self._schedule_coder_idle()
