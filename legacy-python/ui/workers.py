"""Background-worker helpers for the Water Flow UI.

Everything that can block — model loading/testing, agent runs, GPU/RAM
polls, filesystem scans, GGUF copies — runs through ``FunctionWorker`` so
the GUI thread never freezes.  Workers report through Qt signals, which
are queued safely back to the GUI thread.
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from PySide6.QtCore import QObject, QThread, Signal


class SignalRelay(QObject):
    """Thread-safe relay turning plain callbacks into Qt signals.

    Core objects (``ModelManager``, ``AgentLoop``, ``Router``) accept plain
    Python callbacks that may fire on worker threads.  Passing
    ``relay.<signal>.emit`` as such a callback marshals the payload to the
    GUI thread automatically.
    """

    progress = Signal(dict)
    step = Signal(dict)
    token = Signal(str)
    state = Signal(str)
    log = Signal(str)
    decision = Signal(dict)


class FunctionWorker(QThread):
    """Run one callable (optionally progress-aware) off the GUI thread."""

    result_ready = Signal(object)
    failed = Signal(str)
    progress = Signal(dict)

    def __init__(
        self,
        fn: Callable[..., Any],
        *,
        args: tuple = (),
        kwargs: Optional[dict] = None,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self._fn = fn
        self._args = args
        self._kwargs = dict(kwargs or {})

    def run(self) -> None:  # noqa: D401 - QThread entry point
        try:
            if "on_progress" in self._kwargs:
                payload = self._kwargs["on_progress"]
                if callable(payload):
                    self._kwargs["on_progress"] = self.progress.emit
            result = self._fn(*self._args, **self._kwargs)
        except Exception as exc:  # noqa: BLE001 - surfaced to the UI
            self.failed.emit(f"{type(exc).__name__}: {exc}")
            return
        self.result_ready.emit(result)
