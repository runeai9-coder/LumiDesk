"""
core/model_manager.py
======================
Owns the model-slot lifecycle for Water Flow.

v0.2 architecture
-----------------
* llama.cpp runs in a spawned child process (``core.model_host``).  The
  manager terminates and waits for that process before loading another 7B
  model, so CUDA/VRAM is genuinely released between switches.
* Only one host RPC is in flight at a time; generation streams token events.
* A switch requested while a task is running is refused/queued instead of
  unloading the model under the agent.
* Scan validates GGUF magic bytes and minimum size, groups Windows duplicate
  names case-insensitively, preserves manual assignments, and persists slots
  with atomic config writes.

States: IDLE, LOADING, ORCHESTRATOR_ACTIVE, CODER_ACTIVE, BACKUP_ACTIVE,
VISION_ACTIVE, SWITCHING, ERROR.
"""

from __future__ import annotations

import copy
import json
import multiprocessing
import os
import re
import threading
import time
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Tuple

try:  # Normal package import (python -m core.model_manager / main.py).
    from .model_host import (
        DEFAULT_MIN_GGUF_BYTES,
        ModelHost,
        ModelHostError,
        run_host,
        validate_gguf_file,
    )
except ImportError:  # pragma: no cover - direct script execution fallback
    from model_host import (  # type: ignore
        DEFAULT_MIN_GGUF_BYTES,
        ModelHost,
        ModelHostError,
        run_host,
        validate_gguf_file,
    )


class ModelState(str, Enum):
    IDLE = "IDLE"
    LOADING = "LOADING"
    ORCHESTRATOR_ACTIVE = "ORCHESTRATOR_ACTIVE"
    CODER_ACTIVE = "CODER_ACTIVE"
    BACKUP_ACTIVE = "BACKUP_ACTIVE"
    VISION_ACTIVE = "VISION_ACTIVE"
    SWITCHING = "SWITCHING"
    ERROR = "ERROR"


SLOTS = ("orchestrator", "coder", "backup", "vision")
STATE_FOR_SLOT = {
    "orchestrator": ModelState.ORCHESTRATOR_ACTIVE,
    "coder": ModelState.CODER_ACTIVE,
    "backup": ModelState.BACKUP_ACTIVE,
    "vision": ModelState.VISION_ACTIVE,
}

_DUP_SUFFIX_RE = re.compile(r"\s*\(\d+\)\s*$")
INPROCESS_ENV_VAR = "WATERFLOW_ALLOW_INPROCESS_MODEL"


class ModelHostRpcError(RuntimeError):
    """Raised when the model-host process returns an error event."""

    def __init__(self, message: str, kind: str = "runtime", details: Optional[dict] = None):
        super().__init__(message)
        self.kind = kind
        self.details = details or {}


def _human_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} GB"


def detect_role(filename: str) -> Optional[str]:
    """Fuzzy role detection from a filename (case-insensitive).

    ``coder`` wins over ``qwen``; ``phi``/``mini``/``backup`` select Backup;
    any other ``qwen`` file selects the Orchestrator.  Vision is never
    auto-assigned from a filename.
    """

    name = (filename or "").lower()
    if "coder" in name:
        return "coder"
    if "phi" in name or "mini" in name or "backup" in name:
        return "backup"
    if "qwen" in name:
        return "orchestrator"
    return None


def validate_gguf(path: str, minimum_bytes: Optional[int] = None) -> Tuple[bool, str]:
    """Return ``(is_valid, error_message)`` for a candidate GGUF file."""

    return validate_gguf_file(
        path,
        DEFAULT_MIN_GGUF_BYTES if minimum_bytes is None else int(minimum_bytes),
    )


def is_gguf_file(path: str, minimum_bytes: Optional[int] = None) -> bool:
    return validate_gguf(path, minimum_bytes)[0]


def _default_config() -> dict:
    return {
        "schema_version": 2,
        "model_dir": "models",
        "slots": {
            slot: {"path": "", "auto_detected": True} for slot in SLOTS
        },
        "models": {
            "minimum_gguf_bytes": DEFAULT_MIN_GGUF_BYTES,
            "gguf_magic": "GGUF",
        },
        "inference": {
            "n_ctx": 4096,
            "n_ctx_max": 8192,
            "n_gpu_layers": -1,
            "fallback_gpu_layers": [32, 24, 16, 0],
            "n_batch": 512,
            "n_ubatch": 512,
            "n_threads": 6,
            "flash_attn": True,
            "use_mmap": True,
            "use_mlock": False,
            "chat_format": None,
            "prefer_embedded_chat_template": True,
            "temperature": 0.7,
            "top_p": 0.9,
            "max_tokens": 1024,
            "stream_tokens": True,
        },
        "routing": {
            "coder_idle_timeout_sec": 90,
            "coding_score_threshold": 2,
            "ide_window_score": 2,
            "coding_keyword_score": 1,
            "explicit_overrides": {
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
            },
            "coding_keywords": [
                "write code",
                "debug",
                "fix error",
                "refactor",
                "explain code",
                "write a function",
                "python script",
                "bpy",
                "blender script",
                "traceback",
                "syntax error",
            ],
            "ide_window_titles": [
                "visual studio code",
                "vscode",
                "cursor",
                "pycharm",
                "intellij",
                "blender",
                "notepad++",
                "sublime text",
            ],
            "backup_keywords": ["second opinion", "backup model", "verify this"],
        },
        "agent": {
            "max_steps": 15,
            "per_step_timeout_sec": 180,
            "generation_timeout_sec": 120,
            "tool_output_max_chars": 4000,
            "transcript_max_chars": 16000,
            "parse_repair_attempts": 1,
            "backup_on_parse_failure": True,
            "require_confirmation": True,
            "audit_enabled": True,
        },
        "hotkey": {"toggle_command": "ctrl+alt+space"},
        "ui": {"overlay_radius_px": 32, "overlay_diameter_px": 64},
        "system_prompts": {},
    }


def _deep_merge(base: Any, override: Any) -> Any:
    if not isinstance(base, dict) or not isinstance(override, dict):
        return copy.deepcopy(override)
    result = copy.deepcopy(base)
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


class ModelManager:
    """Scan, validate, load, switch, and query the active GGUF model."""

    def __init__(
        self,
        config_path: Optional[str] = "config.json",
        config: Optional[dict] = None,
        on_state_change: Optional[Callable[[ModelState, dict], None]] = None,
        on_log: Optional[Callable[[str], None]] = None,
        on_progress: Optional[Callable[[dict], None]] = None,
        allow_inprocess: Optional[bool] = None,
    ) -> None:
        self.config_path = config_path
        self.on_state_change = on_state_change
        self.on_log = on_log
        self.on_progress = on_progress

        if allow_inprocess is None:
            allow_inprocess = os.environ.get(INPROCESS_ENV_VAR) == "1"
        self.allow_inprocess = bool(allow_inprocess)
        self.host_mode = "inprocess" if self.allow_inprocess else "process"

        self._state_lock = threading.RLock()
        self._op_lock = threading.Lock()
        self._host_rpc_lock = threading.Lock()
        self._task_lock = threading.Lock()
        self._cancel_event = threading.Event()

        loaded = self._load_config_file() if config_path else {}
        external = config if config is not None else loaded
        self.config: dict = _deep_merge(_default_config(), external or {})

        self.state: ModelState = ModelState.IDLE
        self.current_slot: Optional[str] = None
        self._loaded_path: Optional[str] = None
        self.model = None  # compatibility attribute (host process mode: always None)
        self.active_gpu_layers: Optional[int] = None
        self.offload_mode: Optional[str] = None
        self.last_error: Optional[str] = None
        self.last_routing_decision: Optional[dict] = None

        self.slot_paths: Dict[str, str] = {slot: "" for slot in SLOTS}
        self.discovered: List[dict] = []
        self.duplicates: List[dict] = []
        self.unassigned: List[dict] = []
        self.invalid_files: List[dict] = []
        self.warnings: List[str] = []

        self._task_running = False
        self._pending_slot: Optional[str] = None

        self._host_process = None
        self._host_conn = None
        self._host_pid: Optional[int] = None
        self._host_next_id = 1
        self._fallback_host: Optional[ModelHost] = None
        if self.allow_inprocess:
            self._fallback_host = ModelHost()

    # ------------------------------------------------------------------ #
    # Config and paths
    # ------------------------------------------------------------------ #
    def _config_base(self) -> str:
        if not self.config_path:
            return os.getcwd()
        return os.path.dirname(os.path.abspath(self.config_path))

    def _resolve_path(self, path: str) -> str:
        if not path:
            return ""
        if os.path.isabs(path):
            return os.path.normpath(path)
        candidate = os.path.normpath(os.path.join(self._config_base(), path))
        if os.path.exists(candidate):
            return candidate
        cwd_candidate = os.path.abspath(path)
        if os.path.exists(cwd_candidate):
            return cwd_candidate
        # Bare filenames (e.g. from the Models page assignment combo) are
        # looked up inside the configured models folder.
        if os.path.basename(path) == path:
            configured = str(self.config.get("model_dir", "models") or "models")
            models_root = (
                configured
                if os.path.isabs(configured)
                else os.path.normpath(os.path.join(self._config_base(), configured))
            )
            models_candidate = os.path.join(models_root, path)
            if os.path.exists(models_candidate):
                return os.path.normpath(models_candidate)
        return candidate

    def _display_path(self, filesystem_path: str) -> str:
        absolute = os.path.abspath(filesystem_path)
        relative = os.path.relpath(absolute, self._config_base())
        if relative.startswith(".." + os.sep) or relative == "..":
            return absolute
        return relative

    def _model_dir_fs(self) -> str:
        configured = str(self.config.get("model_dir", "models") or "models")
        return self._resolve_path(configured)

    def _minimum_gguf_bytes(self) -> int:
        models = self.config.get("models", {}) or {}
        try:
            return max(0, int(models.get("minimum_gguf_bytes", DEFAULT_MIN_GGUF_BYTES)))
        except (TypeError, ValueError):
            return DEFAULT_MIN_GGUF_BYTES

    def validate_model_path(self, path: str) -> Tuple[bool, str]:
        return validate_gguf(self._resolve_path(path), self._minimum_gguf_bytes())

    def _load_config_file(self) -> dict:
        if not self.config_path:
            return {}
        try:
            with open(self.config_path, "r", encoding="utf-8") as handle:
                loaded = json.load(handle)
            if isinstance(loaded, dict):
                return loaded
            self._safe_log(f"Config root in {self.config_path} is not an object; using defaults.")
            return {}
        except FileNotFoundError:
            self._safe_log(f"Config not found at {self.config_path}; using defaults.")
            return {}
        except (OSError, json.JSONDecodeError) as exc:
            self._safe_log(f"Could not load config {self.config_path} ({exc}); using defaults.")
            return {}

    def _save_config(self) -> bool:
        """Persist config atomically (temp file, fsync, replace)."""

        if not self.config_path:
            return False
        destination = os.path.abspath(self.config_path)
        directory = os.path.dirname(destination)
        temporary = os.path.join(
            directory, f".{os.path.basename(destination)}.{os.getpid()}.tmp"
        )
        try:
            os.makedirs(directory, exist_ok=True)
            with open(temporary, "w", encoding="utf-8") as handle:
                json.dump(self.config, handle, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, destination)
            return True
        except OSError as exc:
            self._safe_log(f"Could not persist config {destination}: {exc}")
            try:
                os.remove(temporary)
            except OSError:
                pass
            return False

    # ------------------------------------------------------------------ #
    # Logging, progress, and state
    # ------------------------------------------------------------------ #
    def _safe_log(self, message: str) -> None:
        if self.on_log:
            try:
                self.on_log(str(message))
            except Exception:
                pass

    def _emit_progress(self, payload: dict) -> None:
        callback = self.on_progress
        if callback:
            try:
                callback(dict(payload))
            except Exception:
                pass

    def _set_state(self, state: ModelState) -> None:
        with self._state_lock:
            self.state = state
            snapshot = self._status_locked()
        if self.on_state_change:
            try:
                self.on_state_change(state, snapshot)
            except Exception:
                pass

    def _set_last_error(self, message: Optional[str]) -> None:
        with self._state_lock:
            self.last_error = message

    # ------------------------------------------------------------------ #
    # Task lifecycle and switch queue
    # ------------------------------------------------------------------ #
    @property
    def task_running(self) -> bool:
        with self._task_lock:
            return self._task_running

    @property
    def pending_slot(self) -> Optional[str]:
        with self._task_lock:
            return self._pending_slot

    def begin_task(self, reason: str = "") -> bool:
        with self._task_lock:
            if self._task_running:
                self._safe_log(
                    f"Task start rejected ({reason or 'agent'}): another task is running."
                )
                return False
            self._task_running = True
            return True

    def end_task(self) -> bool:
        with self._task_lock:
            if not self._task_running:
                return False
            self._task_running = False
            pending = self._pending_slot
            self._pending_slot = None
        if pending and pending != self.current_slot:
            self._safe_log(f"Running queued model switch to '{pending}' after task.")
            self.load_slot(pending, reason="queued-after-task")
        return True

    def queue_switch(self, slot: str, reason: str = "") -> bool:
        if slot not in SLOTS:
            return False
        with self._task_lock:
            self._pending_slot = slot
        self._safe_log(f"Queued switch to '{slot}' ({reason or 'deferred'}).")
        return True

    def request_cancel(self) -> None:
        """Ask an in-flight host RPC to stop at its next poll boundary."""

        self._cancel_event.set()

    cancel_current_operation = request_cancel

    # ------------------------------------------------------------------ #
    # Scanning / validation / slot assignment
    # ------------------------------------------------------------------ #
    def scan(self) -> dict:
        """Scan the models directory and resolve all slots.

        Manual assignments are never erased.  A missing or invalid manual
        target produces a warning and an empty resolved slot, but the stored
        manual path is preserved for the next rescan.
        """

        model_dir = self._model_dir_fs()
        os.makedirs(model_dir, exist_ok=True)
        minimum = self._minimum_gguf_bytes()

        entries = sorted(
            (
                entry
                for entry in os.listdir(model_dir)
                if entry.lower().endswith(".gguf")
                and os.path.isfile(os.path.join(model_dir, entry))
            ),
            key=lambda value: (value.lower(), value),
        )

        records: List[dict] = []
        for entry in entries:
            filesystem_path = os.path.join(model_dir, entry)
            valid, error = validate_gguf(filesystem_path, minimum)
            stem = os.path.splitext(entry)[0]
            size = os.path.getsize(filesystem_path)
            records.append(
                {
                    "path": self._display_path(filesystem_path),
                    "fs_path": filesystem_path,
                    "name": entry,
                    "size": size,
                    "size_human": _human_size(size),
                    "role": detect_role(entry),
                    "valid": valid,
                    "error": error,
                    "stem": stem,
                }
            )

        groups: Dict[str, List[dict]] = {}
        for record in records:
            base = _DUP_SUFFIX_RE.sub("", record["stem"])
            groups.setdefault(base.lower(), []).append(record)

        kept: List[dict] = []
        duplicates: List[dict] = []
        for _, items in sorted(groups.items()):
            ordered = sorted(
                items,
                key=lambda item: (
                    not item["valid"],
                    item["stem"] != _DUP_SUFFIX_RE.sub("", item["stem"]),
                    item["name"].lower(),
                ),
            )
            chosen = ordered[0]
            kept.append(chosen)
            if len(ordered) > 1:
                duplicates.append(
                    {
                        "kept": chosen["name"],
                        "ignored": [item["name"] for item in ordered[1:]],
                    }
                )
                self._safe_log(
                    f"Duplicate model files: keeping '{chosen['name']}', ignoring "
                    f"{[item['name'] for item in ordered[1:]]}."
                )

        invalid_files = [
            {
                "path": record["path"],
                "name": record["name"],
                "size": record["size"],
                "size_human": record["size_human"],
                "error": record["error"],
            }
            for record in records
            if not record["valid"]
        ]

        discovered: List[dict] = []
        unassigned: List[dict] = []
        candidates: Dict[str, List[dict]] = {slot: [] for slot in SLOTS}
        for record in kept:
            if not record["valid"]:
                continue
            public = {
                "path": record["path"],
                "fs_path": record["fs_path"],
                "name": record["name"],
                "size": record["size"],
                "size_human": record["size_human"],
                "role": record["role"],
            }
            discovered.append(public)
            if record["role"] in candidates:
                candidates[record["role"]].append(public)
            else:
                unassigned.append(public)

        slots_cfg = self.config.setdefault("slots", {})
        for slot in SLOTS:
            slots_cfg.setdefault(slot, {"path": "", "auto_detected": True})

        # Pre-resolve valid manual assignments so auto-detection does not hand
        # the same file to another slot.
        manual_paths: Dict[str, str] = {}
        manual_filesystem_paths: Dict[str, str] = {}
        for slot in SLOTS:
            entry = slots_cfg.get(slot, {}) or {}
            if entry.get("auto_detected", True) is False and entry.get("path"):
                filesystem_path = self._resolve_path(str(entry["path"]))
                manual_paths[slot] = str(entry["path"])
                manual_filesystem_paths[slot] = filesystem_path

        manually_resolved_files = {
            os.path.normpath(self._resolve_path(path)).lower()
            for slot, path in manual_paths.items()
            if validate_gguf(self._resolve_path(path), minimum)[0]
        }

        resolved: Dict[str, str] = {}
        warnings: List[str] = []
        seen_manual_files: Dict[str, str] = {}

        for slot in SLOTS:
            entry = dict(slots_cfg.get(slot, {}) or {})
            manual_path = manual_paths.get(slot, "")
            if manual_path:
                # Preserve the user's entry exactly (including vision's
                # enabled flag); only report whether it currently resolves.
                slots_cfg[slot] = entry
                filesystem_path = self._resolve_path(manual_path)
                valid, error = validate_gguf(filesystem_path, minimum)
                normalized = os.path.normpath(filesystem_path).lower()
                if normalized in seen_manual_files:
                    warnings.append(
                        f"Slots '{seen_manual_files[normalized]}' and '{slot}' are "
                        f"assigned to the same file: {manual_path}."
                    )
                seen_manual_files[normalized] = slot
                if valid:
                    resolved[slot] = manual_path
                else:
                    resolved[slot] = ""
                    warnings.append(f"Manual model for '{slot}' is unavailable: {error}")
                continue

            usable = []
            if slot != "vision":  # Vision is manual-only by design.
                usable = [
                    candidate
                    for candidate in candidates[slot]
                    if os.path.normpath(candidate["fs_path"]).lower()
                    not in manually_resolved_files
                ]
            chosen = usable[0] if usable else None
            resolved[slot] = chosen["path"] if chosen else ""
            new_entry: Dict[str, Any] = {
                "path": resolved[slot],
                "auto_detected": True,
            }
            if slot == "vision":
                new_entry["enabled"] = bool(entry.get("enabled", False))
            slots_cfg[slot] = new_entry
            if len(usable) > 1:
                names = ", ".join(candidate["name"] for candidate in usable)
                warnings.append(
                    f"Multiple candidates for '{slot}': {names}. "
                    f"Using '{chosen['name'] if chosen else ''}'."
                )

        with self._state_lock:
            self.slot_paths = resolved
            self.discovered = discovered
            self.duplicates = duplicates
            self.unassigned = unassigned
            self.invalid_files = invalid_files
            self.warnings = warnings
            self.last_error = None

        self._save_config()
        return self.get_status()

    def assign_slot(self, slot: str, path: str) -> bool:
        """Manually assign a validated GGUF file to a slot and persist it."""

        if slot not in SLOTS:
            self._safe_log(f"Cannot assign unknown slot '{slot}'.")
            return False
        valid, error = self.validate_model_path(path)
        if not valid:
            self._safe_log(f"Cannot assign '{path}' to '{slot}': {error}")
            return False
        entry = dict(self.config.setdefault("slots", {}).get(slot, {}) or {})
        entry["path"] = path
        entry["auto_detected"] = False
        self.config["slots"][slot] = entry
        with self._state_lock:
            self.slot_paths[slot] = path
        self._save_config()
        self._safe_log(f"Slot '{slot}' manually assigned to {os.path.basename(path)}.")
        return True

    def set_slot_enabled(self, slot: str, enabled: bool) -> bool:
        if slot not in SLOTS:
            return False
        entry = dict(self.config.setdefault("slots", {}).get(slot, {}) or {})
        entry["enabled"] = bool(enabled)
        self.config["slots"][slot] = entry
        self._save_config()
        return True

    def slot_enabled(self, slot: str) -> bool:
        if slot != "vision":
            return True
        entry = (self.config.get("slots", {}) or {}).get("vision", {}) or {}
        return bool(entry.get("enabled", False))

    # ------------------------------------------------------------------ #
    # Model-host process management
    # ------------------------------------------------------------------ #
    def _inference_settings(self) -> dict:
        inference = dict(self.config.get("inference", {}) or {})
        inference["minimum_gguf_bytes"] = self._minimum_gguf_bytes()
        return inference

    def _layer_attempts(self) -> List[int]:
        inference = self.config.get("inference", {}) or {}
        attempts: List[int] = []
        values = [inference.get("n_gpu_layers", -1)]
        fallbacks = inference.get("fallback_gpu_layers") or []
        if isinstance(fallbacks, (list, tuple)):
            values.extend(fallbacks)
        for value in values:
            try:
                layer_count = int(value)
            except (TypeError, ValueError):
                continue
            if layer_count not in attempts:
                attempts.append(layer_count)
        return attempts or [-1]

    def _host_alive(self) -> bool:
        if self.allow_inprocess:
            return self._fallback_host is not None and self._fallback_host.model is not None
        process = self._host_process
        return process is not None and process.is_alive()

    def _start_host(self) -> None:
        if self.allow_inprocess:
            if self._fallback_host is None:
                self._fallback_host = ModelHost()
            return
        if self._host_process is not None and self._host_process.is_alive():
            return

        context = multiprocessing.get_context("spawn")
        parent_conn, child_conn = context.Pipe(duplex=True)
        process = context.Process(
            target=run_host,
            args=(child_conn,),
            daemon=True,
            name="WaterFlowModelHost",
        )
        process.start()
        try:
            child_conn.close()
        except OSError:
            pass
        self._host_process = process
        self._host_conn = parent_conn
        self._host_pid = process.pid
        try:
            self._call_host("ping", {}, timeout=20)
        except Exception:
            self._stop_host(grace=1)
            raise

    def _stop_host(self, grace: float = 5.0) -> None:
        process = self._host_process
        connection = self._host_conn
        self._host_process = None
        self._host_conn = None
        self._host_pid = None

        if self.allow_inprocess:
            if self._fallback_host is not None:
                self._fallback_host.unload()
            if connection is not None:
                try:
                    connection.close()
                except OSError:
                    pass
            return

        if process is not None:
            if connection is not None and grace > 0:
                try:
                    connection.send({"type": "shutdown", "id": 0})
                except (BrokenPipeError, OSError):
                    pass
            process.join(timeout=max(0.0, grace))
            if process.is_alive():
                process.terminate()
                process.join(timeout=3)
            if process.is_alive():
                process.kill()
                process.join(timeout=3)
        if connection is not None:
            try:
                connection.close()
            except OSError:
                pass

    def _restart_host(self) -> None:
        self._stop_host(grace=3)
        self._start_host()

    def _call_host(
        self,
        command_type: str,
        payload: dict,
        timeout: float = 120,
        on_token: Optional[Callable[[str], None]] = None,
        on_progress: Optional[Callable[[dict], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> dict:
        if self._host_conn is None or self._host_process is None:
            raise ModelHostRpcError("Model-host process is not running.", kind="host_crashed")

        with self._host_rpc_lock:
            message_id = self._host_next_id
            self._host_next_id += 1
            message = {"type": command_type, "id": message_id}
            message.update(payload)
            try:
                self._host_conn.send(message)
            except (BrokenPipeError, OSError) as exc:
                raise ModelHostRpcError(
                    f"Could not reach model-host process: {exc}", kind="host_crashed"
                ) from exc

            started = time.monotonic()
            while True:
                if (cancel_event is not None and cancel_event.is_set()) or self._cancel_event.is_set():
                    self._stop_host(grace=1)
                    raise InterruptedError("Model-host operation cancelled.")
                if time.monotonic() - started > float(timeout):
                    raise TimeoutError(
                        f"Model-host command '{command_type}' timed out after {timeout} seconds."
                    )
                if self._host_conn.poll(0.05):
                    try:
                        event = self._host_conn.recv()
                    except (EOFError, OSError) as exc:
                        raise ModelHostRpcError(
                            f"Model-host connection closed: {exc}", kind="host_crashed"
                        ) from exc
                    if not isinstance(event, dict) or event.get("id") != message_id:
                        continue
                    event_type = str(event.get("type", ""))
                    if event_type == "token":
                        if on_token:
                            on_token(str(event.get("text", "")))
                        continue
                    if event_type == "progress":
                        if on_progress:
                            on_progress(event)
                        continue
                    if event_type == "error":
                        raise ModelHostRpcError(
                            str(event.get("message", "Model-host error")),
                            kind=str(event.get("kind", "runtime")),
                            details=dict(event.get("details") or {}),
                        )
                    return event
                if self._host_process is None or not self._host_process.is_alive():
                    raise ModelHostRpcError(
                        "Model-host process exited unexpectedly.", kind="host_crashed"
                    )

    def _host_load_once(
        self,
        filesystem_path: str,
        settings: dict,
        *,
        slot: str,
        reason: str,
        on_progress: Optional[Callable[[dict], None]],
    ) -> dict:
        def progress_callback(**fields: Any) -> None:
            payload = {
                "slot": slot,
                "reason": reason,
                "phase": fields.pop("kind", "loading"),
            }
            payload.update(fields)
            self._emit_progress(payload)
            if on_progress:
                on_progress(dict(payload))

        if self.allow_inprocess:
            assert self._fallback_host is not None
            self._fallback_host.unload()
            return self._fallback_host.load(
                filesystem_path, settings, progress=progress_callback
            )

        self._restart_host()
        return self._call_host(
            "load",
            {"path": filesystem_path, "settings": settings},
            timeout=float(settings.get("load_timeout_sec", 300)),
            on_progress=lambda event: progress_callback(
                **{key: value for key, value in event.items() if key not in {"type", "id"}}
            ),
        )

    # ------------------------------------------------------------------ #
    # Loading / switching / unloading
    # ------------------------------------------------------------------ #
    def load_slot(
        self,
        slot: str,
        reason: str = "",
        *,
        force: bool = False,
        queue_if_busy: bool = True,
        timeout: Optional[float] = None,
        on_progress: Optional[Callable[[dict], None]] = None,
    ) -> bool:
        """Load ``slot`` in a fresh host process, releasing the old model first.

        Returns ``False`` without disturbing the active model if the slot is
        invalid/missing, or if a task is running and this is not a forced
        in-task recovery switch.
        """

        if slot not in SLOTS:
            raise ValueError(f"Unknown slot: {slot}")

        with self._state_lock:
            configured_path = self.slot_paths.get(slot, "")
        if not configured_path:
            message = f"No model assigned to slot '{slot}'."
            self._set_last_error(message)
            self._safe_log(message)
            if self.current_slot is None:
                self._set_state(ModelState.ERROR)
            return False

        filesystem_path = self._resolve_path(configured_path)
        valid, error = validate_gguf(filesystem_path, self._minimum_gguf_bytes())
        if not valid:
            self._set_last_error(error)
            self._safe_log(error)
            if self.current_slot is None:
                self._set_state(ModelState.ERROR)
            return False

        if slot == "vision" and not self.slot_enabled("vision"):
            message = "Vision slot is disabled. Enable it after assigning a vision model."
            self._set_last_error(message)
            self._safe_log(message)
            return False

        with self._task_lock:
            task_active = self._task_running
        if task_active and not force:
            if queue_if_busy:
                self.queue_switch(slot, reason or "load requested during task")
            else:
                self._safe_log(f"Switch to '{slot}' rejected while a task is running.")
            return False

        normalized_path = os.path.normpath(filesystem_path).lower()
        with self._op_lock:
            with self._state_lock:
                already_loaded = (
                    self.current_slot == slot
                    and self._loaded_path is not None
                    and os.path.normpath(self._resolve_path(self._loaded_path)).lower()
                    == normalized_path
                )
            if already_loaded and self._host_alive():
                return True

            switching = self.current_slot is not None
            self._cancel_event.clear()
            self._set_state(ModelState.SWITCHING if switching else ModelState.LOADING)
            self._emit_progress(
                {
                    "slot": slot,
                    "reason": reason,
                    "phase": "switching" if switching else "loading",
                    "percent": 5 if switching else 10,
                    "message": f"{'Switching' if switching else 'Loading'} to {slot}...",
                }
            )
            if on_progress:
                on_progress(
                    {
                        "slot": slot,
                        "reason": reason,
                        "phase": "switching" if switching else "loading",
                        "percent": 5 if switching else 10,
                    }
                )

            attempts = self._layer_attempts()
            base_settings = self._inference_settings()
            last_error: Optional[BaseException] = None

            for attempt_index, n_gpu_layers in enumerate(attempts):
                settings = dict(base_settings)
                settings["n_gpu_layers"] = n_gpu_layers
                settings["fallback_gpu_layers"] = []
                if timeout is not None:
                    settings["load_timeout_sec"] = timeout
                try:
                    result = self._host_load_once(
                        filesystem_path,
                        settings,
                        slot=slot,
                        reason=reason,
                        on_progress=on_progress,
                    )
                except InterruptedError as exc:
                    last_error = exc
                    self._stop_host(grace=1)
                    break
                except ModelHostError as exc:
                    last_error = exc
                    if exc.kind == "oom" and attempt_index < len(attempts) - 1:
                        self._emit_progress(
                            {
                                "slot": slot,
                                "reason": reason,
                                "phase": "oom_retry",
                                "percent": 55,
                                "attempt": attempt_index + 1,
                                "attempts": len(attempts),
                                "n_gpu_layers": n_gpu_layers,
                                "message": f"VRAM full at {n_gpu_layers} layers; retrying with fewer layers.",
                            }
                        )
                        continue
                    break
                except ModelHostRpcError as exc:
                    last_error = exc
                    if exc.kind in {"oom", "host_crashed"} and attempt_index < len(attempts) - 1:
                        self._emit_progress(
                            {
                                "slot": slot,
                                "reason": reason,
                                "phase": "oom_retry",
                                "percent": 55,
                                "attempt": attempt_index + 1,
                                "attempts": len(attempts),
                                "n_gpu_layers": n_gpu_layers,
                                "message": f"Model host failed ({exc.kind}); retrying in a fresh process.",
                            }
                        )
                        continue
                    break
                except Exception as exc:  # noqa: BLE001 - startup must report, not crash
                    last_error = exc
                    break

                with self._state_lock:
                    self.current_slot = slot
                    self._loaded_path = configured_path
                    self.active_gpu_layers = int(result.get("active_gpu_layers", n_gpu_layers))
                    self.offload_mode = str(result.get("offload_mode", "partial"))
                    self.model = (
                        self._fallback_host.model
                        if self.allow_inprocess and self._fallback_host
                        else None
                    )
                    self.last_error = None
                self._emit_progress(
                    {
                        "slot": slot,
                        "reason": reason,
                        "phase": "loaded",
                        "percent": 100,
                        "message": f"{slot} model loaded ({self.offload_mode} GPU offload).",
                        "active_gpu_layers": self.active_gpu_layers,
                        "offload_mode": self.offload_mode,
                    }
                )
                self._set_state(STATE_FOR_SLOT[slot])
                return True

            self._stop_host(grace=2)
            with self._state_lock:
                self.current_slot = None
                self._loaded_path = None
                self.active_gpu_layers = None
                self.offload_mode = None
                self.model = None
            message = f"Failed to load slot '{slot}': {last_error}"
            self._set_last_error(message)
            self._safe_log(message)
            self._set_state(ModelState.ERROR)
            return False

    def request_switch(self, slot: str, reason: str = "", *, force: bool = False) -> bool:
        return self.load_slot(slot, reason=reason, force=force)

    def unload_all(self, *, force: bool = False) -> bool:
        if self.task_running and not force:
            self._safe_log("Unload rejected while a task is running.")
            return False
        with self._op_lock:
            self._stop_host(grace=3)
            with self._state_lock:
                self.current_slot = None
                self._loaded_path = None
                self.active_gpu_layers = None
                self.offload_mode = None
                self.model = None
            self._set_last_error(None)
            self._set_state(ModelState.IDLE)
            return True

    unload = unload_all

    def startup(self) -> bool:
        """Scan models and load the Orchestrator if one is available."""

        self.scan()
        if not self.slot_paths.get("orchestrator"):
            self._safe_log(
                "No Orchestrator model found. Running in UI-only mode — drop a "
                "Qwen GGUF into ./models/ and Rescan."
            )
            self._set_state(ModelState.IDLE)
            return False
        ok = self.load_slot("orchestrator", reason="startup")
        if not ok:
            self._safe_log("Orchestrator failed to load; running in UI-only mode.")
        return ok

    def ping(self, timeout: float = 5) -> bool:
        if self.current_slot is None:
            return False
        if self.allow_inprocess:
            return self._fallback_host is not None and self._fallback_host.model is not None
        if not self._host_alive():
            with self._state_lock:
                self.current_slot = None
                self._loaded_path = None
            self._set_last_error("Model-host process is not running.")
            self._set_state(ModelState.ERROR)
            return False
        try:
            self._call_host("ping", {}, timeout=timeout)
            return True
        except Exception as exc:  # noqa: BLE001
            self._set_last_error(str(exc))
            self._stop_host(grace=1)
            with self._state_lock:
                self.current_slot = None
                self._loaded_path = None
            self._set_state(ModelState.ERROR)
            return False

    def shutdown(self) -> None:
        """Stop the model host. Safe to call during application exit."""

        with self._op_lock:
            self._stop_host(grace=3)

    # ------------------------------------------------------------------ #
    # Inference
    # ------------------------------------------------------------------ #
    def _mark_host_unavailable(self, message: str) -> None:
        self._stop_host(grace=1)
        with self._state_lock:
            self.current_slot = None
            self._loaded_path = None
            self.active_gpu_layers = None
            self.offload_mode = None
            self.model = None
        self._set_last_error(message)
        self._set_state(ModelState.ERROR)

    def _generation_timeout(self, override: Optional[float]) -> float:
        if override is not None:
            return float(override)
        agent = self.config.get("agent", {}) or {}
        try:
            return float(agent.get("generation_timeout_sec", 120))
        except (TypeError, ValueError):
            return 120.0

    def generate(
        self,
        prompt: str,
        system: Optional[str] = None,
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        *,
        messages: Optional[List[Dict[str, str]]] = None,
        on_token: Optional[Callable[[str], None]] = None,
        timeout_sec: Optional[float] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        """Generate a complete reply (tokens are also streamed via callback)."""

        inference = self.config.get("inference", {}) or {}
        params = {
            "max_tokens": int(max_tokens if max_tokens is not None else inference.get("max_tokens", 1024)),
            "temperature": float(temperature if temperature is not None else inference.get("temperature", 0.7)),
            "top_p": float(top_p if top_p is not None else inference.get("top_p", 0.9)),
            "stream": bool(inference.get("stream_tokens", True)),
        }
        if messages is None:
            messages = []
            if system:
                messages.append({"role": "system", "content": system})
            messages.append({"role": "user", "content": prompt})

        with self._op_lock:
            if self.current_slot is None:
                raise RuntimeError("No model is currently loaded.")
            self._cancel_event.clear()
            timeout = self._generation_timeout(timeout_sec)
            if self.allow_inprocess:
                assert self._fallback_host is not None
                result = self._fallback_host.generate(
                    messages,
                    params,
                    token_callback=on_token,
                    should_cancel=lambda: bool(
                        self._cancel_event.is_set()
                        or (cancel_event is not None and cancel_event.is_set())
                    ),
                )
                return str(result.get("text", ""))
            try:
                result = self._call_host(
                    "generate",
                    {"messages": messages, "params": params},
                    timeout=timeout,
                    on_token=on_token,
                    cancel_event=cancel_event,
                )
            except InterruptedError as exc:
                self._mark_host_unavailable(str(exc))
                raise
            except TimeoutError as exc:
                self._mark_host_unavailable(str(exc))
                raise
            except ModelHostRpcError as exc:
                if exc.kind == "host_crashed":
                    self._mark_host_unavailable(str(exc))
                raise
            return str(result.get("text", ""))

    def test_current_model(self, timeout_sec: float = 60) -> dict:
        with self._op_lock:
            if self.current_slot is None:
                return {"ok": False, "slot": None, "error": "No model is loaded."}
            if self.allow_inprocess:
                assert self._fallback_host is not None
                result = self._fallback_host.test()
            else:
                result = self._call_host("test", {}, timeout=timeout_sec)
            slot = self.current_slot
            return {
                "ok": True,
                "slot": slot,
                "path": self._loaded_path,
                "text": str(result.get("text", "")),
                "tokens": result.get("tokens"),
                "seconds": result.get("seconds"),
                "tokens_per_second": result.get("tokens_per_second"),
            }

    def test_slot(self, slot: str, timeout_sec: float = 60) -> dict:
        if slot not in SLOTS:
            return {"ok": False, "slot": slot, "error": f"Unknown slot: {slot}"}
        if self.task_running:
            return {"ok": False, "slot": slot, "error": "Cannot test a model while a task is running."}
        if self.current_slot != slot and not self.load_slot(slot, reason="test-model"):
            return {"ok": False, "slot": slot, "error": self.last_error or "Model failed to load."}
        try:
            result = self.test_current_model(timeout_sec=timeout_sec)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "slot": slot, "error": str(exc)}
        result["ok"] = bool(result.get("ok") and str(result.get("text", "")).strip())
        return result

    # ------------------------------------------------------------------ #
    # Status
    # ------------------------------------------------------------------ #
    def _status_locked(self) -> dict:
        return {
            "state": self.state.value,
            "current_slot": self.current_slot,
            "loaded_path": self._loaded_path,
            "offload_mode": self.offload_mode,
            "active_gpu_layers": self.active_gpu_layers,
            "slot_paths": dict(self.slot_paths),
            "duplicates": list(self.duplicates),
            "unassigned": list(self.unassigned),
            "invalid_files": list(self.invalid_files),
            "discovered": list(self.discovered),
            "warnings": list(self.warnings),
            "last_error": self.last_error,
            "last_routing_decision": copy.deepcopy(self.last_routing_decision),
            "model_dir": self.config.get("model_dir", "models"),
            "model_dir_path": self._model_dir_fs(),
            "has_orchestrator": bool(self.slot_paths.get("orchestrator")),
            "has_coder": bool(self.slot_paths.get("coder")),
            "has_backup": bool(self.slot_paths.get("backup")),
            "has_vision": bool(self.slot_paths.get("vision")),
            "vision_enabled": self.slot_enabled("vision"),
            "task_running": self.task_running,
            "pending_slot": self.pending_slot,
            "host_mode": self.host_mode,
            "host_pid": self._host_pid,
            "host_alive": self._host_alive(),
        }

    def get_status(self) -> dict:
        with self._state_lock:
            return self._status_locked()


if __name__ == "__main__":
    import sys

    manager = ModelManager(
        config_path=sys.argv[1] if len(sys.argv) > 1 else "config.json"
    )
    print(json.dumps(manager.scan(), indent=2))
