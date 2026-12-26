"""
core/model_manager.py
======================
Loads local .gguf models in-process via llama-cpp-python (CUDA) and manages a
single-model VRAM lifecycle for a 6 GB RTX 3050.

Hard rules enforced here:
  * Only ONE large model is resident in VRAM at a time.
  * On switch: del model -> gc.collect() -> reload (clean VRAM hand-off).
  * Default n_gpu_layers=-1; on CUDA/VRAM OOM, automatically retry with the
    configured partial offload values and report which mode is active.
  * Auto-scans ./models/ for *.gguf, fuzzy-detects roles, ignores "name (1).gguf"
    duplicates gracefully, and persists the resolved slot mapping to config.json.

States: IDLE, LOADING, ORCHESTRATOR_ACTIVE, CODER_ACTIVE, BACKUP_ACTIVE,
        SWITCHING, ERROR.
"""

from __future__ import annotations

import gc
import json
import os
import re
import threading
from enum import Enum
from typing import Callable, Dict, List, Optional


class ModelState(str, Enum):
    IDLE = "IDLE"
    LOADING = "LOADING"
    ORCHESTRATOR_ACTIVE = "ORCHESTRATOR_ACTIVE"
    CODER_ACTIVE = "CODER_ACTIVE"
    BACKUP_ACTIVE = "BACKUP_ACTIVE"
    SWITCHING = "SWITCHING"
    ERROR = "ERROR"


SLOTS = ("orchestrator", "coder", "backup")
STATE_FOR_SLOT = {
    "orchestrator": ModelState.ORCHESTRATOR_ACTIVE,
    "coder": ModelState.CODER_ACTIVE,
    "backup": ModelState.BACKUP_ACTIVE,
}

# Matches Windows-style duplicate suffixes like " (1)", " (2)" at end of stem.
_DUP_SUFFIX_RE = re.compile(r"\s*\(\d+\)\s*$")


def _human_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} GB"


def detect_role(filename: str) -> Optional[str]:
    """Fuzzy role detection from filename (case-insensitive).

    Order matters:
      * contains "coder"                       -> coder
      * contains "phi"/"mini"/"backup"         -> backup
      * contains "qwen" (and not coder)        -> orchestrator
      * otherwise                              -> None (manual assign)
    """
    n = filename.lower()
    if "coder" in n:
        return "coder"
    if "phi" in n or "mini" in n or "backup" in n:
        return "backup"
    if "qwen" in n:
        return "orchestrator"
    return None


class ModelManager:
    def __init__(
        self,
        config_path: str = "config.json",
        on_state_change: Optional[Callable[[ModelState, dict], None]] = None,
        on_log: Optional[Callable[[str], None]] = None,
    ):
        self.config_path = config_path
        self.config = self._load_config()
        self.on_state_change = on_state_change
        self.on_log = on_log

        self.state: ModelState = ModelState.IDLE
        self.current_slot: Optional[str] = None
        self.model = None  # llama_cpp.Llama instance
        self.active_gpu_layers: Optional[int] = None
        self.offload_mode: Optional[str] = None  # "full" | "partial"

        # Scan results
        self.slot_paths: Dict[str, str] = {s: "" for s in SLOTS}
        self.discovered: List[dict] = []
        self.duplicates: List[dict] = []
        self.unassigned: List[dict] = []
        self.warnings: List[str] = []
        self.last_error: Optional[str] = None

        self._lock = threading.Lock()

    # ------------------------------------------------------------------ #
    # Config helpers
    # ------------------------------------------------------------------ #
    def _load_config(self) -> dict:
        try:
            with open(self.config_path, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except FileNotFoundError:
            self._safe_log(f"config.json not found at {self.config_path}; using defaults.")
            return {
                "model_dir": "models",
                "slots": {s: {"path": "", "auto_detected": True} for s in SLOTS},
                "inference": {
                    "n_ctx": 4096,
                    "n_ctx_max": 8192,
                    "n_gpu_layers": -1,
                    "fallback_gpu_layers": [24, 16],
                    "n_threads": 6,
                    "temperature": 0.7,
                    "top_p": 0.9,
                    "max_tokens": 1024,
                },
                "routing": {"coder_idle_timeout_sec": 90},
            }
        except json.JSONDecodeError as exc:
            self._safe_log(f"config.json is invalid JSON ({exc}); using defaults.")
            return {"model_dir": "models",
                    "slots": {s: {"path": "", "auto_detected": True} for s in SLOTS}}

    def _save_config(self) -> None:
        try:
            with open(self.config_path, "w", encoding="utf-8") as fh:
                json.dump(self.config, fh, indent=2)
        except OSError as exc:
            self._safe_log(f"Could not persist config.json: {exc}")

    def _safe_log(self, msg: str) -> None:
        if self.on_log:
            try:
                self.on_log(msg)
            except Exception:
                pass

    def _set_state(self, state: ModelState) -> None:
        self.state = state
        if self.on_state_change:
            try:
                self.on_state_change(state, self.get_status())
            except Exception:
                pass

    # ------------------------------------------------------------------ #
    # Scanning / role detection / duplicate handling
    # ------------------------------------------------------------------ #
    def scan(self) -> dict:
        """Scan ./models/ for *.gguf, resolve slots, persist to config.json."""
        model_dir = self.config.get("model_dir", "models")
        os.makedirs(model_dir, exist_ok=True)

        raw_files: List[str] = []
        for entry in os.listdir(model_dir):
            if entry.lower().endswith(".gguf"):
                full = os.path.join(model_dir, entry)
                if os.path.isfile(full):
                    raw_files.append(full)

        # ---- group by base name to catch "name (1).gguf" duplicates ----
        groups: Dict[str, List[tuple]] = {}
        for full in raw_files:
            stem = os.path.splitext(os.path.basename(full))[0]
            base = _DUP_SUFFIX_RE.sub("", stem)
            groups.setdefault(base, []).append((full, stem))

        kept: List[str] = []
        duplicates: List[dict] = []
        for base, items in groups.items():
            plain = [it for it in items if it[1] == base]
            chosen = plain[0] if plain else items[0]
            kept.append(chosen[0])
            if len(items) > 1:
                ignored = [it[0] for it in items if it[0] != chosen[0]]
                duplicates.append({
                    "kept": os.path.basename(chosen[0]),
                    "ignored": [os.path.basename(p) for p in ignored],
                })
                self._safe_log(
                    f"Duplicate detected: keeping '{os.path.basename(chosen[0])}', "
                    f"ignoring {[os.path.basename(p) for p in ignored]}"
                )

        # ---- role detection on kept files ----
        role_candidates: Dict[str, List[dict]] = {s: [] for s in SLOTS}
        discovered: List[dict] = []
        unassigned: List[dict] = []
        for full in kept:
            name = os.path.basename(full)
            role = detect_role(name)
            rec = {
                "path": full,
                "name": name,
                "size": os.path.getsize(full),
                "size_human": _human_size(os.path.getsize(full)),
                "role": role,
            }
            if role:
                role_candidates[role].append(rec)
            else:
                unassigned.append(rec)
            discovered.append(rec)

        # ---- resolve slots: manual override > auto-detect ----
        overrides = self.config.get("slots", {})
        resolved: Dict[str, str] = {}
        auto_flags: Dict[str, bool] = {}
        warnings: List[str] = []
        for slot in SLOTS:
            ov = overrides.get(slot, {}) or {}
            ov_path = ov.get("path", "") or ""
            if ov_path and os.path.isfile(ov_path):
                resolved[slot] = ov_path
                auto_flags[slot] = False
            elif role_candidates[slot]:
                resolved[slot] = role_candidates[slot][0]["path"]
                auto_flags[slot] = True
                if len(role_candidates[slot]) > 1:
                    warnings.append(
                        f"Multiple candidates for '{slot}'; using "
                        f"'{os.path.basename(resolved[slot])}'."
                    )
            else:
                resolved[slot] = ""
                auto_flags[slot] = True
                if ov_path:
                    warnings.append(
                        f"Manual override for '{slot}' not found: {ov_path}"
                    )

        self.slot_paths = resolved
        self.discovered = discovered
        self.duplicates = duplicates
        self.unassigned = unassigned
        self.warnings = warnings

        # ---- persist resolved mapping ----
        slots_cfg = self.config.setdefault("slots", {})
        for slot in SLOTS:
            slots_cfg[slot] = {
                "path": resolved[slot],
                "auto_detected": auto_flags[slot],
            }
        self._save_config()

        return self.get_status()

    def assign_slot(self, slot: str, path: str) -> bool:
        """Manually assign a model file to a slot (user override). Persists."""
        if slot not in SLOTS:
            return False
        if not os.path.isfile(path):
            self._safe_log(f"Cannot assign: file not found: {path}")
            return False
        self.config.setdefault("slots", {})[slot] = {
            "path": path,
            "auto_detected": False,
        }
        self.slot_paths[slot] = path
        self._save_config()
        self._safe_log(f"Slot '{slot}' manually assigned to {os.path.basename(path)}.")
        return True

    # ------------------------------------------------------------------ #
    # Loading / unloading / switching
    # ------------------------------------------------------------------ #
    def _load_model(self, path: str):
        """Load a GGUF into a Llama instance with OOM fallback offload."""
        from llama_cpp import Llama  # imported lazily so module stays importable

        inf = self.config.get("inference", {})
        n_ctx = min(int(inf.get("n_ctx", 4096)), int(inf.get("n_ctx_max", 8192)))
        n_threads = int(inf.get("n_threads", 6))
        attempts = [int(inf.get("n_gpu_layers", -1))] + list(
            inf.get("fallback_gpu_layers", [24, 16])
        )

        last_err: Optional[Exception] = None
        model = None
        for ngl in attempts:
            try:
                self._safe_log(
                    f"Loading {os.path.basename(path)} "
                    f"(n_gpu_layers={ngl}, n_ctx={n_ctx}) ..."
                )
                model = Llama(
                    model_path=path,
                    n_ctx=n_ctx,
                    n_gpu_layers=ngl,
                    n_threads=n_threads,
                    verbose=False,
                    seed=-1,
                )
                self.active_gpu_layers = ngl
                self.offload_mode = "full" if ngl == -1 else "partial"
                self._safe_log(
                    f"Loaded with n_gpu_layers={ngl} ({self.offload_mode} GPU offload)."
                )
                return model
            except Exception as exc:  # noqa: BLE001 - we inspect and retry
                last_err = exc
                msg = str(exc).lower()
                # Free any partially-created CUDA context before retrying.
                try:
                    del model
                except Exception:
                    pass
                model = None
                gc.collect()
                oomish = ("out of memory" in msg) or ("cuda" in msg) or ("ggml" in msg)
                if oomish and ngl != attempts[-1]:
                    self._safe_log(
                        f"Load failed (CUDA/VRAM): {exc}. Retrying with fewer GPU layers."
                    )
                    continue
                self._safe_log(f"Load failed: {exc}")
                break
        raise RuntimeError(
            f"Failed to load {path} after {len(attempts)} attempt(s): {last_err}"
        )

    def _unload(self) -> None:
        """Delete model object, collect garbage, and clear VRAM cleanly."""
        if self.model is not None:
            try:
                del self.model
            except Exception:
                pass
            self.model = None
        self.current_slot = None
        self.active_gpu_layers = None
        self.offload_mode = None
        gc.collect()
        # Best-effort CUDA cache release if torch happens to be installed.
        try:
            import torch  # type: ignore
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass

    def load_slot(self, slot: str, reason: str = "") -> bool:
        """Ensure the model for `slot` is the only one resident in VRAM."""
        if slot not in SLOTS:
            raise ValueError(f"Unknown slot: {slot}")
        path = self.slot_paths.get(slot, "")
        if not path or not os.path.isfile(path):
            self.last_error = f"No model assigned to slot '{slot}'."
            self._set_state(ModelState.ERROR)
            return False

        with self._lock:
            # Already active?
            if self.current_slot == slot and self.model is not None:
                return True

            self._set_state(
                ModelState.SWITCHING if self.model is not None else ModelState.LOADING
            )
            self._safe_log(
                f"Switching to '{slot}'{(' (' + reason + ')') if reason else ''} ..."
            )
            self._unload()
            try:
                self.model = self._load_model(path)
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc)
                self._set_state(ModelState.ERROR)
                return False

            self.current_slot = slot
            self._set_state(STATE_FOR_SLOT[slot])
            return True

    def unload_all(self) -> None:
        """Unload current model and return to IDLE (UI-only mode)."""
        with self._lock:
            self._unload()
            self._set_state(ModelState.IDLE)

    def startup(self) -> bool:
        """Scan models and load the Orchestrator if present.

        Returns True if an Orchestrator is active; False means UI-only mode.
        The app stays usable either way (never crashes on missing models).
        """
        self.scan()
        if not self.slot_paths.get("orchestrator"):
            self._safe_log(
                "No Orchestrator model found. Running in UI-only mode — "
                "drop a Qwen GGUF into ./models/ and Rescan."
            )
            self._set_state(ModelState.IDLE)
            return False
        ok = self.load_slot("orchestrator", reason="startup")
        if not ok:
            self._safe_log("Orchestrator failed to load; running in UI-only mode.")
        return ok

    # ------------------------------------------------------------------ #
    # Inference
    # ------------------------------------------------------------------ #
    def generate(
        self,
        prompt: str,
        system: Optional[str] = None,
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
    ) -> str:
        if self.model is None:
            raise RuntimeError("No model is currently loaded.")

        inf = self.config.get("inference", {})
        max_tokens = max_tokens if max_tokens is not None else int(inf.get("max_tokens", 1024))
        temperature = temperature if temperature is not None else float(inf.get("temperature", 0.7))
        top_p = top_p if top_p is not None else float(inf.get("top_p", 0.9))

        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        out = self.model.create_chat_completion(
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
            top_p=top_p,
        )
        return out["choices"][0]["message"]["content"]

    # ------------------------------------------------------------------ #
    # Status
    # ------------------------------------------------------------------ #
    def get_status(self) -> dict:
        return {
            "state": self.state.value,
            "current_slot": self.current_slot,
            "offload_mode": self.offload_mode,
            "active_gpu_layers": self.active_gpu_layers,
            "slot_paths": dict(self.slot_paths),
            "duplicates": list(self.duplicates),
            "unassigned": list(self.unassigned),
            "warnings": list(self.warnings),
            "last_error": self.last_error,
            "model_dir": self.config.get("model_dir", "models"),
            "has_orchestrator": bool(self.slot_paths.get("orchestrator")),
            "has_coder": bool(self.slot_paths.get("coder")),
            "has_backup": bool(self.slot_paths.get("backup")),
        }


if __name__ == "__main__":
    import sys

    mm = ModelManager(config_path=sys.argv[1] if len(sys.argv) > 1 else "config.json")
    status = mm.scan()
    print(json.dumps(status, indent=2))
