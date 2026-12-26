"""
core/router.py
==============
Decides which model slot Ember should use for a command and screen context,
then asks the ModelManager to make that slot active.

Routing priority
----------------
1. Explicit user overrides:
       "ember code mode"      -> Coder
       "ember general mode"   -> Orchestrator
       "ember backup" /
       "ember second opinion" -> Backup
2. Backup phrases (configured), or an explicit failure-recovery request.
3. Coding-intent score from configured phrases + active IDE window title.
4. Orchestrator as the default.

Lifecycle
---------
* ``route()`` begins a manager task when it is called at task start.
* ``on_task_finished()`` ends that task.  Only then does the 90-second Coder
  idle countdown begin, so the timer can never unload Coder mid-task.
* If the idle check nevertheless finds a task running (for example a manual
  generation outside the agent loop), it defers itself instead of switching.
* Failure recovery may switch to Backup inside the running task.  A normal
  return to Orchestrator during a task is queued by the manager.
"""

from __future__ import annotations

import re
import threading
from dataclasses import asdict, dataclass, field
from typing import Callable, Dict, List, Optional

try:
    from .model_manager import SLOTS, ModelManager, ModelState
except ImportError:  # pragma: no cover - direct script execution fallback
    from model_manager import SLOTS, ModelManager, ModelState  # type: ignore


@dataclass(frozen=True)
class RoutingDecision:
    """A visible, serializable explanation for a routing choice."""

    slot: str
    reason: str
    coding_score: int = 0
    threshold: int = 2
    window_title: str = ""
    explicit_override: bool = False
    matched_keywords: List[str] = field(default_factory=list)
    matched_ide_titles: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


_STRONG_CODING_PHRASES = {
    "write code",
    "write a function",
    "write function",
    "debug",
    "fix error",
    "fix the bug",
    "refactor",
    "explain code",
    "python script",
    "blender script",
    "traceback",
    "syntax error",
    "compile error",
}


def _phrase_present(text: str, phrase: str) -> bool:
    """Phrase match on word boundaries (no substring false positives)."""

    needle = re.escape(phrase.strip().lower())
    if not needle:
        return False
    return re.search(rf"(?<![a-z0-9]){needle}(?![a-z0-9])", text) is not None


class Router:
    def __init__(
        self,
        manager: ModelManager,
        config: Optional[dict] = None,
        on_decision: Optional[Callable[[dict], None]] = None,
        on_log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.manager = manager
        self.config = config if config is not None else manager.config
        self.on_decision = on_decision
        self.on_log = on_log

        self._coder_idle_timer: Optional[threading.Timer] = None
        self._lock = threading.Lock()
        self.last_decision: Optional[RoutingDecision] = None
        self.refresh_config()

    # ------------------------------------------------------------------ #
    # Configuration (read live so Settings changes need no reconstruction)
    # ------------------------------------------------------------------ #
    def refresh_config(self) -> None:
        routing = self.config.get("routing", {}) or {}
        self.coding_keywords: List[str] = [
            str(k).lower() for k in routing.get("coding_keywords", []) if str(k).strip()
        ]
        self.ide_window_titles: List[str] = [
            str(t).lower() for t in routing.get("ide_window_titles", []) if str(t).strip()
        ]
        self.backup_keywords: List[str] = [
            str(k).lower() for k in routing.get("backup_keywords", []) if str(k).strip()
        ]
        self.explicit_overrides: Dict[str, List[str]] = {
            slot: [str(p).lower() for p in phrases if str(p).strip()]
            for slot, phrases in (routing.get("explicit_overrides", {}) or {}).items()
        }
        if not self.explicit_overrides:
            self.explicit_overrides = {
                "coder": ["ember code mode", "ember, code mode", "code mode"],
                "orchestrator": [
                    "ember general mode",
                    "ember, general mode",
                    "general mode",
                ],
                "backup": [
                    "ember backup",
                    "ember, backup",
                    "ember second opinion",
                    "ember, second opinion",
                    "second opinion",
                ],
            }
        try:
            self.coder_idle_timeout: float = float(
                routing.get("coder_idle_timeout_sec", 90)
            )
        except (TypeError, ValueError):
            self.coder_idle_timeout = 90.0
        try:
            self.coding_score_threshold: int = int(
                routing.get("coding_score_threshold", 2)
            )
        except (TypeError, ValueError):
            self.coding_score_threshold = 2
        try:
            self.ide_window_score: int = int(routing.get("ide_window_score", 2))
        except (TypeError, ValueError):
            self.ide_window_score = 2
        try:
            self.coding_keyword_score: int = int(
                routing.get("coding_keyword_score", 1)
            )
        except (TypeError, ValueError):
            self.coding_keyword_score = 1

    # ------------------------------------------------------------------ #
    # Decision
    # ------------------------------------------------------------------ #
    def _publish(self, decision: RoutingDecision) -> RoutingDecision:
        self.last_decision = decision
        payload = decision.to_dict()
        payload["active_slot"] = self.manager.current_slot
        try:
            self.manager.last_routing_decision = payload
        except Exception:
            pass
        if self.on_decision:
            try:
                self.on_decision(payload)
            except Exception:
                pass
        self._log(
            f"Routing -> {decision.slot} ({decision.reason}; "
            f"coding_score={decision.coding_score}/{decision.threshold})"
        )
        return decision

    def _log(self, message: str) -> None:
        if self.on_log:
            try:
                self.on_log(message)
            except Exception:
                pass

    def decide(self, command: str, window_title: str = "") -> RoutingDecision:
        self.refresh_config()
        cmd = (command or "").lower()
        title = (window_title or "").lower()
        threshold = self.coding_score_threshold

        # 1) Explicit overrides win over every other signal.  Backup is
        # checked first so "ember second opinion" can never be captured by a
        # coding phrase in the same sentence.
        for slot in ("backup", "coder", "orchestrator"):
            for phrase in self.explicit_overrides.get(slot, []):
                if _phrase_present(cmd, phrase):
                    return RoutingDecision(
                        slot=slot,
                        reason=f"explicit user override: '{phrase}'",
                        coding_score=0,
                        threshold=threshold,
                        window_title=window_title or "",
                        explicit_override=True,
                        matched_keywords=[phrase],
                    )

        # 2) Backup intent (phrases only; a bare file-backup request such as
        # "backup the photos" does not select the Backup model).
        matched_backup = [k for k in self.backup_keywords if _phrase_present(cmd, k)]
        if matched_backup:
            return RoutingDecision(
                slot="backup",
                reason=f"backup phrase: '{matched_backup[0]}'",
                coding_score=0,
                threshold=threshold,
                window_title=window_title or "",
                matched_keywords=matched_backup,
            )

        # 3) Coding-intent score.
        matched_keywords: List[str] = []
        score = 0
        for keyword in self.coding_keywords:
            if _phrase_present(cmd, keyword):
                matched_keywords.append(keyword)
                score += 2 if keyword in _STRONG_CODING_PHRASES else self.coding_keyword_score

        matched_ides = [t for t in self.ide_window_titles if _phrase_present(title, t)]
        if matched_ides:
            score += self.ide_window_score

        if score >= threshold and threshold > 0:
            reasons: List[str] = []
            if matched_keywords:
                reasons.append("coding phrases: " + ", ".join(matched_keywords))
            if matched_ides:
                reasons.append("IDE window: " + (window_title or matched_ides[0]))
            return RoutingDecision(
                slot="coder",
                reason="; ".join(reasons) or "coding intent",
                coding_score=score,
                threshold=threshold,
                window_title=window_title or "",
                matched_keywords=matched_keywords,
                matched_ide_titles=matched_ides,
            )

        return RoutingDecision(
            slot="orchestrator",
            reason="default general routing",
            coding_score=score,
            threshold=threshold,
            window_title=window_title or "",
            matched_keywords=matched_keywords,
            matched_ide_titles=matched_ides,
        )

    def decide_slot(self, command: str, window_title: str = "") -> str:
        """Backward-compatible API returning only the chosen slot."""

        return self.decide(command, window_title).slot

    # ------------------------------------------------------------------ #
    # Activation / switching
    # ------------------------------------------------------------------ #
    def activate(self, slot: str, reason: str = "", *, force: bool = False) -> bool:
        """Ensure ``slot`` is loaded, falling back to the active model first."""

        if slot not in SLOTS or slot == "vision":
            self._log(f"Routing rejected unknown/non-routable slot '{slot}'.")
            return False
        if self.manager.load_slot(slot, reason=reason, force=force):
            return self.manager.current_slot == slot
        if self.manager.current_slot is not None:
            # load_slot() validates before stopping the host, so the current
            # model is still usable when the requested slot is unavailable.
            self._log(
                f"Slot '{slot}' unavailable; keeping active model "
                f"'{self.manager.current_slot}'."
            )
            return True
        if slot != "orchestrator":
            return self.manager.load_slot(
                "orchestrator", reason="fallback-after-failure", force=force
            )
        return False

    def route(self, command: str, window_title: str = "") -> str:
        """Decide and activate the slot for a new task.

        Marks the manager task as running.  The caller must eventually call
        ``on_task_finished()`` (the v0.2 agent loop also clears the task on
        every error/stop path).
        """

        decision = self.decide(command, window_title)
        if self.manager.task_running:
            self._publish(
                RoutingDecision(
                    slot=self.manager.current_slot or decision.slot,
                    reason="rejected: another task is already running",
                    coding_score=decision.coding_score,
                    threshold=decision.threshold,
                    window_title=window_title or "",
                    explicit_override=decision.explicit_override,
                    matched_keywords=list(decision.matched_keywords),
                    matched_ide_titles=list(decision.matched_ide_titles),
                )
            )
            return self.manager.current_slot or "orchestrator"

        self.manager.begin_task("router.route")
        self.activate(decision.slot, reason=f"router: {decision.reason}", force=True)
        active = self.manager.current_slot or "orchestrator"
        self._publish(decision)

        if self.manager.current_slot is None:
            # No model could be activated, so no agent task actually starts.
            # Release the task guard instead of leaving it stuck for the
            # current (v0.1) agent loop's UI-only error path.
            self.manager.end_task()
        if active == "coder":
            self._schedule_coder_idle()
        else:
            self._cancel_coder_idle()
        return active

    # ------------------------------------------------------------------ #
    # Coder idle return (never during a task)
    # ------------------------------------------------------------------ #
    def _schedule_coder_idle(self, delay: Optional[float] = None) -> None:
        wait = self.coder_idle_timeout if delay is None else float(delay)
        with self._lock:
            if self._coder_idle_timer is not None:
                self._coder_idle_timer.cancel()
            timer = threading.Timer(wait, self._coder_idle_check)
            timer.daemon = True
            timer.name = "WaterFlowCoderIdle"
            self._coder_idle_timer = timer
            timer.start()

    def _cancel_coder_idle(self) -> None:
        with self._lock:
            if self._coder_idle_timer is not None:
                self._coder_idle_timer.cancel()
                self._coder_idle_timer = None

    def _coder_idle_check(self) -> None:
        with self._lock:
            self._coder_idle_timer = None
        if self.manager.current_slot != "coder":
            return
        if self.manager.task_running:
            # Defer rather than switching under active work.  The finish
            # handler also restarts the full countdown.
            self._schedule_coder_idle(delay=5)
            return
        if self.manager.state == ModelState.CODER_ACTIVE:
            self.activate("orchestrator", reason="coder-idle-timeout")

    def _return_to_orchestrator(self) -> None:
        self._coder_idle_check()

    def mark_coding_active(self) -> None:
        """Reset the Coder idle countdown after coding activity."""

        if self.manager.current_slot == "coder":
            self._schedule_coder_idle()

    # ------------------------------------------------------------------ #
    # Backup / recovery
    # ------------------------------------------------------------------ #
    def second_opinion(self, reason: str = "explicit second-opinion request") -> bool:
        """Switch to Backup inside the current task for a second opinion."""

        decision = RoutingDecision(
            slot="backup",
            reason=reason,
            threshold=self.coding_score_threshold,
        )
        self._publish(decision)
        ok = self.activate("backup", reason="second-opinion", force=True)
        return ok and self.manager.current_slot == "backup"

    def handle_failure(self) -> bool:
        """Switch to Backup for one recovery attempt after a failure."""

        return self.second_opinion("tool/parse/verification failure recovery")

    def return_to_orchestrator(self, *, force: bool = False) -> bool:
        """Return to Orchestrator, queueing the switch if a task is active."""

        self._cancel_coder_idle()
        if self.manager.task_running and not force:
            return self.manager.queue_switch(
                "orchestrator", "return-to-orchestrator requested during task"
            )
        return self.activate("orchestrator", reason="return-to-orchestrator", force=force)

    def on_task_finished(self) -> None:
        """End the router-owned task and start the Coder idle countdown."""

        was_running = self.manager.task_running
        if was_running:
            self.manager.end_task()
        if self.manager.current_slot == "coder":
            self._schedule_coder_idle()
        else:
            self._cancel_coder_idle()

    # Compatibility alias for callers that use the fuller name.
    def on_task_complete(self) -> None:
        self.on_task_finished()

    def shutdown(self) -> None:
        self._cancel_coder_idle()
