"""
core/tools.py
=============
The small, Windows-only tool set Ember may call.

Every tool returns ``{"ok": bool, "output": str, "error": str|None, ...}`` and
is wrapped by :meth:`ToolBox.dispatch`, which also writes an audit record
(when an audit callback is wired by storage/main).

Safety model (enforced here, never delegated to the model):

* Destructive shell commands are classified by denylist patterns.  A small
  set of catastrophic commands is always denied; other risky commands require
  confirmation showing the *exact* command text.
* A model-supplied ``requires_confirmation=False`` argument is ignored.
* If confirmation is disabled in config, risky actions are denied rather
  than auto-approved.  If no UI callback is wired, they are also denied.
* Overwriting an existing file requires confirmation and a backup copy made
  before the atomic replace.
* Every dispatch emits an audit event through ``audit_callback`` when set.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

try:
    from .observer import Observer, screen_to_physical
except ImportError:  # pragma: no cover - direct execution fallback
    from observer import Observer, screen_to_physical  # type: ignore


# --------------------------------------------------------------------------- #
# Result helpers
# --------------------------------------------------------------------------- #
def _ok(output: str = "", **extra: Any) -> Dict[str, Any]:
    return {"ok": True, "output": output, "error": None, **extra}


def _err(error: str, output: str = "", **extra: Any) -> Dict[str, Any]:
    return {"ok": False, "output": output, "error": error, **extra}


def _truncate_output(text: str, limit: int) -> str:
    text = str(text or "")
    if limit <= 0 or len(text) <= limit:
        return text
    if limit < 40:
        return text[:limit]
    head = limit // 2
    tail = limit - head - 32
    return f"{text[:head]}\n...[truncated {len(text) - limit} chars]...\n{text[-tail:]}"


@dataclass(frozen=True)
class SafetyAssessment:
    level: str  # "safe" | "confirmation_required" | "denied"
    reasons: List[str] = field(default_factory=list)
    matched_patterns: List[str] = field(default_factory=list)

    @property
    def requires_confirmation(self) -> bool:
        return self.level == "confirmation_required"

    @property
    def denied(self) -> bool:
        return self.level == "denied"

    def to_dict(self) -> dict:
        return {
            "level": self.level,
            "requires_confirmation": self.requires_confirmation,
            "denied": self.denied,
            "reasons": list(self.reasons),
            "matched_patterns": list(self.matched_patterns),
        }


# Catastrophic commands Ember must never run, even with approval.
_HARD_DENY_RULES: Tuple[Tuple[str, str], ...] = (
    (r"\bformat\s+(?:[a-z]:|/)", "disk format"),
    (r"\bdiskpart\b", "diskpart"),
    (r"\bbcdedit\b", "boot configuration edit"),
    (r"\bmkfs\b", "filesystem creation"),
    (r"vssadmin\s+delete\s+shadows\b", "shadow-copy deletion"),
    (r"set-mppreference\b[^|\n]*-disablerealtimemonitoring\b", "disabling antivirus realtime protection"),
    (r":\s*\(\s*\)\s*\{", "fork bomb"),
    (r"\bwmic\s+os\s+call\s+shutdown\b", "shutdown via WMIC"),
)

_CONFIRM_RULES: Tuple[Tuple[str, str], ...] = (
    (r"(?:^|[;&|]\s*)(?:del|erase|rd|rmdir|remove-item|ri)\b", "file/directory deletion"),
    (r"\brm\s+-[a-z]*r[a-z]*\b", "recursive delete"),
    (r"\b(move-item|mv|move)\b", "possible file overwrite/move"),
    (r"\b(set-content|out-file|tee-object)\b", "file overwrite"),
    (r"\b(taskkill|stop-process|kill)\b", "process termination"),
    (r"\b(shutdown|restart-computer|stop-computer|logoff)\b", "power/session control"),
    (r"\breg\s+(delete|add|import|load)\b", "registry modification"),
    (r"\bnet\s+(stop|user|localgroup)\b", "account/service control"),
    (r"\bsc\s+(stop|delete|config)\b", "service control"),
    (r"\b(curl|wget|invoke-webrequest|invoke-restmethod|bitsadmin|certutil)\b", "network download"),
    (r"\b(invoke-expression|iex)\b", "dynamic command execution"),
    (r"-encodedcommand\b|-enc\b", "encoded command"),
    (r"start-process\b[^|\n]*(-verb\s+runas|-runas)", "elevated process"),
    (r"\breg\s+delete\b", "registry deletion"),
)


def classify_shell_command(
    cmd: str,
    configured_patterns: Optional[Sequence[str]] = None,
) -> SafetyAssessment:
    """Classify a shell command without executing anything."""

    command = str(cmd or "")
    lowered = command.lower()
    for pattern, label in _HARD_DENY_RULES:
        if re.search(pattern, lowered):
            return SafetyAssessment(
                level="denied",
                reasons=[f"Always denied: {label}."],
                matched_patterns=[pattern],
            )

    reasons: List[str] = []
    matched: List[str] = []
    for pattern in configured_patterns or ():
        needle = str(pattern).lower()
        if needle and needle in lowered:
            matched.append(str(pattern))
            reasons.append(f"Configured denylist pattern: {pattern}")
    for pattern, label in _CONFIRM_RULES:
        if re.search(pattern, lowered):
            matched.append(pattern)
            reasons.append(f"Risky operation: {label}")

    # PowerShell/cmd redirection over an existing file is an overwrite.
    for match in re.finditer(r"(?<![><])>(?![>=])\s*\"?([^\"\s&|;]+)", command):
        target = match.group(1)
        expanded = os.path.expandvars(os.path.expanduser(target))
        if os.path.exists(expanded):
            matched.append(">")
            reasons.append(f"Shell redirection overwrites existing file: {target}")
            break

    if reasons:
        return SafetyAssessment("confirmation_required", reasons, matched)
    return SafetyAssessment("safe", [], [])


def classify_file_write(path: str) -> SafetyAssessment:
    """Classify a file write by existence and sensitivity of the location."""

    target = Path(os.path.expandvars(os.path.expanduser(str(path or ""))))
    absolute = target if target.is_absolute() else Path.cwd() / target
    reasons: List[str] = []
    if absolute.is_file():
        reasons.append(f"Overwrites existing file: {absolute}")
    lowered = str(absolute).lower().replace("/", "\\")
    system_markers = (
        "\\windows\\",
        "\\program files\\",
        "\\program files (x86)\\",
        "\\appdata\\microsoft\\windows\\start menu\\programs\\startup\\",
    )
    if any(marker in lowered for marker in system_markers):
        reasons.append(f"System location: {absolute}")
    if absolute.suffix.lower() in {".bat", ".cmd", ".ps1", ".vbs", ".js", ".exe", ".dll", ".msi"}:
        reasons.append(f"Executable/script file: {absolute}")
    if reasons:
        return SafetyAssessment("confirmation_required", reasons, [])
    return SafetyAssessment("safe", [], [])


def _default_app_data_dir() -> Path:
    override = os.environ.get("WATERFLOW_APPDATA")
    if override:
        return Path(override)
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "WaterFlow"
    if os.name == "nt":
        return Path.home() / "AppData" / "Roaming" / "WaterFlow"
    return Path.home() / ".local" / "share" / "WaterFlow"


# --------------------------------------------------------------------------- #
# Tool schemas exposed to the model (strict JSON; kept deliberately small)
# --------------------------------------------------------------------------- #
def _schema(properties: Dict[str, Any], required: Sequence[str]) -> Dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


TOOL_SCHEMAS: List[Dict[str, Any]] = [
    {
        "name": "open_app",
        "description": "Open a desktop app or file by name or path.",
        "parameters": _schema(
            {"name_or_path": {"type": "string"}}, ["name_or_path"]
        ),
    },
    {
        "name": "open_url",
        "description": "Open an http/https URL in the default browser.",
        "parameters": _schema({"url": {"type": "string"}}, ["url"]),
    },
    {
        "name": "type_text",
        "description": "Type text into the currently focused control.",
        "parameters": _schema({"text": {"type": "string"}}, ["text"]),
    },
    {
        "name": "press_key",
        "description": "Press one key or a combination such as ctrl+s.",
        "parameters": _schema({"key": {"type": "string"}}, ["key"]),
    },
    {
        "name": "click",
        "description": "Click screen coordinates. Use bounds_physical from the observation unless coordinate_space is logical.",
        "parameters": _schema(
            {
                "x": {"type": "number"},
                "y": {"type": "number"},
                "coordinate_space": {"type": "string", "enum": ["physical", "logical"]},
            },
            ["x", "y"],
        ),
    },
    {
        "name": "run_shell",
        "description": "Run a bounded Windows shell command. Risky commands require user confirmation.",
        "parameters": _schema({"cmd": {"type": "string"}}, ["cmd"]),
    },
    {
        "name": "write_file",
        "description": "Write a text file atomically. Existing files are backed up after confirmation.",
        "parameters": _schema(
            {"path": {"type": "string"}, "content": {"type": "string"}},
            ["path", "content"],
        ),
    },
    {
        "name": "read_file",
        "description": "Read a local UTF-8 text file with a size bound.",
        "parameters": _schema(
            {"path": {"type": "string"}, "max_chars": {"type": "integer"}},
            ["path"],
        ),
    },
    {
        "name": "create_note",
        "description": "Create a desktop sticky note with the given text.",
        "parameters": _schema({"text": {"type": "string"}}, ["text"]),
    },
    {
        "name": "blender_run_script",
        "description": "Run a bpy Python script with Blender in background mode.",
        "parameters": _schema({"script": {"type": "string"}}, ["script"]),
    },
]

TOOL_SCHEMA_MAP: Dict[str, Dict[str, Any]] = {
    str(schema["name"]): schema for schema in TOOL_SCHEMAS
}

TOOL_SPEC = "\n".join(
    f"- {schema['name']}: {schema['description']}" for schema in TOOL_SCHEMAS
)


def _type_matches(expected: str, value: Any) -> bool:
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return (isinstance(value, int) and not isinstance(value, bool)) or (
            isinstance(value, float) and value.is_integer()
        )
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    return True


def validate_tool_arguments(name: str, arguments: Any) -> Tuple[bool, str]:
    """Validate one strict JSON tool call against ``TOOL_SCHEMAS``."""

    schema = TOOL_SCHEMA_MAP.get(name)
    if schema is None:
        return False, f"Unknown tool '{name}'."
    if not isinstance(arguments, dict):
        return False, f"Arguments for '{name}' must be a JSON object."
    properties = schema["parameters"].get("properties", {})
    for required in schema["parameters"].get("required", []):
        if required not in arguments:
            return False, f"Tool '{name}' is missing required argument '{required}'."
    for key, value in arguments.items():
        if key not in properties:
            return False, f"Tool '{name}' does not accept argument '{key}'."
        expected = properties[key].get("type")
        if expected and not _type_matches(expected, value):
            return False, f"Argument '{key}' for '{name}' must be {expected}."
        allowed = properties[key].get("enum")
        if allowed is not None and value not in allowed:
            return False, f"Argument '{key}' for '{name}' must be one of {allowed}."
    return True, ""


# --------------------------------------------------------------------------- #
# ToolBox
# --------------------------------------------------------------------------- #
class ToolBox:
    def __init__(
        self,
        confirm: Optional[Callable[[str], bool]] = None,
        on_create_note: Optional[Callable[[str], Any]] = None,
        config: Optional[dict] = None,
        observer: Optional[Observer] = None,
        audit_callback: Optional[Callable[[dict], None]] = None,
        backup_callback: Optional[Callable[[str], Optional[str]]] = None,
        backup_dir: Optional[str] = None,
        app_data_dir: Optional[str] = None,
        blender_path: Optional[str] = None,
        notes_dir: Optional[str] = None,
        screenshots_dir: Optional[str] = None,
    ) -> None:
        self.confirm = confirm
        self.on_create_note = on_create_note
        self.config = config or {}
        self.observer = observer
        self.audit_callback = audit_callback
        self.backup_callback = backup_callback
        self.backup_dir = backup_dir
        self.app_data_dir = app_data_dir
        self.blender_path = blender_path
        self.notes_dir = notes_dir
        self.screenshots_dir = screenshots_dir

        safety = self.config.get("safety", {}) or {}
        self.confirm_risky = bool(safety.get("confirm_risky_actions", True))
        # "never_auto_approve" is intentionally not optional at runtime.
        self.configured_denylist: List[str] = [
            str(p) for p in safety.get("denylist_patterns", []) if str(p).strip()
        ]

        agent_cfg = self.config.get("agent", {}) or {}
        self.tool_output_max_chars = int(agent_cfg.get("tool_output_max_chars", 4000))
        tools_cfg = self.config.get("tools", {}) or {}
        self.shell_timeout_sec = int(tools_cfg.get("shell_timeout_sec", 120))
        self.blender_timeout_sec = int(tools_cfg.get("blender_timeout_sec", 300))
        if not self.blender_path:
            self.blender_path = str(tools_cfg.get("blender_path", "") or "") or None

        self._thread_state = threading.local()

    # ------------------------------------------------------------------ #
    # Audit / confirmation plumbing
    # ------------------------------------------------------------------ #
    def _audit(self, tool: str, args: dict, result: dict, duration: float) -> None:
        if not callable(self.audit_callback):
            return
        safe_args: Dict[str, Any] = {}
        for key, value in (args or {}).items():
            if isinstance(value, str) and len(value) > 2000:
                safe_args[key] = f"<{len(value)} chars>"
            else:
                safe_args[key] = value
        event = {
            "tool": tool,
            "arguments": safe_args,
            "ok": bool(result.get("ok")),
            "error": result.get("error"),
            "confirmation_status": getattr(self._thread_state, "confirmation_status", "not_required"),
            "duration_sec": round(float(duration), 3),
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "result_preview": _truncate_output(str(result.get("output") or result.get("error") or ""), 500),
        }
        try:
            self.audit_callback(event)
        except Exception:
            pass

    def _confirm(self, summary: str) -> Tuple[bool, str]:
        if not self.confirm_risky:
            self._thread_state.confirmation_status = "denied_policy_disabled"
            return False, "denied_policy_disabled"
        if not callable(self.confirm):
            self._thread_state.confirmation_status = "denied_no_ui"
            return False, "denied_no_ui"
        try:
            approved = bool(self.confirm(summary))
        except Exception:
            self._thread_state.confirmation_status = "denied_callback_error"
            return False, "denied_callback_error"
        status = "approved" if approved else "denied"
        self._thread_state.confirmation_status = status
        return approved, status

    # ------------------------------------------------------------------ #
    # Dispatch
    # ------------------------------------------------------------------ #
    def dispatch(self, name: str, **kwargs: Any) -> Dict[str, Any]:
        self._thread_state.confirmation_status = "not_required"
        started = time.perf_counter()
        method = getattr(self, name, None)
        if name.startswith("_") or not callable(method):
            result = _err(f"Unknown tool: {name}")
            self._audit(name, kwargs, result, time.perf_counter() - started)
            return result
        try:
            result = method(**kwargs)
            if not isinstance(result, dict):
                result = _ok(str(result))
        except TypeError as exc:
            result = _err(f"Bad arguments for '{name}': {exc}")
        except Exception as exc:  # noqa: BLE001 - a tool must never crash the loop
            result = _err(f"Tool '{name}' failed: {exc}")

        if isinstance(result.get("output"), str) and len(result["output"]) > 50000:
            result = dict(result)
            result["output"] = _truncate_output(result["output"], 50000)
            result["truncated"] = True
        self._audit(name, kwargs, result, time.perf_counter() - started)
        return result

    def _get_observer(self) -> Observer:
        if self.observer is None:
            self.observer = Observer(self.config)
        return self.observer

    # ------------------------------------------------------------------ #
    # App / URL
    # ------------------------------------------------------------------ #
    def open_app(self, name_or_path: str) -> Dict[str, Any]:
        target = str(name_or_path or "").strip()
        if not target:
            return _err("open_app requires a name or path")
        try:
            if os.path.isdir(target):
                os.startfile(target)  # type: ignore[attr-defined]
                return _ok(f"Opened folder: {target}")
            if os.path.isfile(target):
                os.startfile(target)  # type: ignore[attr-defined]
                return _ok(f"Opened file: {target}")
            if any(char in target for char in "&|<>^%\n\r\"'`"):
                return _err("open_app name contains shell metacharacters; use a plain app name or file path.")
            resolved = shutil.which(target)
            if resolved:
                subprocess.Popen([resolved])
                return _ok(f"Launched: {target}")
            if os.sep in target or (os.altsep and os.altsep in target):
                return _err(f"App/file not found: {target}")
            # Start-menu lookup for names such as "Visual Studio Code".  The
            # metacharacter check above is what makes this fallback safe.
            subprocess.Popen(["cmd", "/c", "start", "", target])
            return _ok(f"Launched via Start menu search: {target}")
        except Exception as exc:  # noqa: BLE001
            return _err(f"open_app failed: {exc}")

    def open_url(self, url: str) -> Dict[str, Any]:
        value = str(url or "").strip()
        try:
            from urllib.parse import urlparse

            parsed = urlparse(value)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                return _err("open_url requires an http:// or https:// URL.")
            import webbrowser

            webbrowser.open(value)
            return _ok(f"Opened URL: {value}")
        except Exception as exc:  # noqa: BLE001
            return _err(f"open_url failed: {exc}")

    # ------------------------------------------------------------------ #
    # Input simulation
    # ------------------------------------------------------------------ #
    def type_text(self, text: str) -> Dict[str, Any]:
        if text is None:
            return _err("type_text requires text")
        value = str(text)
        if len(value) > 20000:
            return _err("type_text refuses text longer than 20000 characters.")
        try:
            import pyautogui

            pyautogui.write(value, interval=0.01)
            return _ok(f"Typed {len(value)} chars")
        except Exception as exc:  # noqa: BLE001
            return _err(f"type_text failed: {exc}")

    def press_key(self, key: str) -> Dict[str, Any]:
        value = str(key or "").strip().lower()
        if not value or not re.fullmatch(r"[a-z0-9_+\-\[\]\s]+", value):
            return _err("press_key requires a simple key name or combination such as ctrl+s.")
        try:
            import pyautogui

            if "+" in value:
                pyautogui.hotkey(*[part.strip() for part in value.split("+") if part.strip()])
            else:
                pyautogui.press(value)
            return _ok(f"Pressed: {key}")
        except Exception as exc:  # noqa: BLE001
            return _err(f"press_key failed: {exc}")

    def click(self, x, y, coordinate_space: str = "physical") -> Dict[str, Any]:
        try:
            space = str(coordinate_space or "physical").lower()
            if space == "logical":
                physical_x, physical_y = screen_to_physical(float(x), float(y))
            elif space == "physical":
                physical_x, physical_y = int(round(float(x))), int(round(float(y)))
            else:
                return _err("click coordinate_space must be 'physical' or 'logical'.")
            import pyautogui

            try:
                width, height = pyautogui.size()
                if not (-width <= physical_x <= width * 2 and -height <= physical_y <= height * 2):
                    return _err(f"Click coordinates outside the virtual screen: ({physical_x}, {physical_y}).")
            except Exception:
                pass
            pyautogui.click(physical_x, physical_y)
            return _ok(f"Clicked physical ({physical_x}, {physical_y})")
        except Exception as exc:  # noqa: BLE001
            return _err(f"click failed: {exc}")

    # ------------------------------------------------------------------ #
    # Shell
    # ------------------------------------------------------------------ #
    def run_shell(
        self,
        cmd: str,
        requires_confirmation: Optional[bool] = None,  # ignored: policy owns this
    ) -> Dict[str, Any]:
        del requires_confirmation  # a model can never disable confirmation
        command = str(cmd or "").strip()
        if not command:
            return _err("run_shell requires a command")

        assessment = classify_shell_command(command, self.configured_denylist)
        self._thread_state.confirmation_status = "not_required"
        if assessment.denied:
            self._thread_state.confirmation_status = "denied_hard_denylist"
            return _err(
                "Command denied by the always-deny safety policy.",
                output=command,
                denied=True,
                safety=assessment.to_dict(),
            )
        if assessment.requires_confirmation:
            summary = (
                "Ember requests permission to run this shell command:\n\n"
                f"{command}\n\nReasons: {'; '.join(assessment.reasons)}"
            )
            approved, _status = self._confirm(summary)
            if not approved:
                return _err(
                    "Command denied by safety confirmation.",
                    output="DENIED",
                    denied=True,
                    confirmation_denied=True,
                    safety=assessment.to_dict(),
                )

        try:
            if os.name == "nt":
                argv: Sequence[str] = ["cmd.exe", "/d", "/s", "/c", command]
                proc = subprocess.run(
                    argv,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=self.shell_timeout_sec,
                )
            else:  # development fallback only; production target is Windows
                proc = subprocess.run(
                    command,
                    shell=True,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=self.shell_timeout_sec,
                )
            out = _truncate_output(
                (proc.stdout or "") + (proc.stderr or ""), self.tool_output_max_chars
            )
            if proc.returncode != 0:
                return _err(
                    f"Command exited with code {proc.returncode}",
                    output=out,
                    safety=assessment.to_dict(),
                )
            return _ok(out or "(no output)", safety=assessment.to_dict())
        except subprocess.TimeoutExpired:
            return _err(f"Command timed out ({self.shell_timeout_sec}s)", safety=assessment.to_dict())
        except Exception as exc:  # noqa: BLE001
            return _err(f"run_shell failed: {exc}", safety=assessment.to_dict())

    # ------------------------------------------------------------------ #
    # Files
    # ------------------------------------------------------------------ #
    def _backup_dir_resolved(self) -> Path:
        if self.backup_dir:
            return Path(self.backup_dir)
        base = Path(self.app_data_dir) if self.app_data_dir else _default_app_data_dir()
        return base / "backups"

    def _backup_existing_file(self, path: Path) -> str:
        if callable(self.backup_callback):
            destination = self.backup_callback(str(path))
            if not destination:
                raise RuntimeError("Backup callback did not return a backup path.")
            return str(destination)
        directory = self._backup_dir_resolved()
        directory.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        micro = f"{time.time_ns() % 1_000_000:06d}"
        safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", path.name) or "file"
        destination = directory / f"{stamp}-{micro}-{safe_name}"
        shutil.copy2(path, destination)
        return str(destination)

    @staticmethod
    def _atomic_write_text(path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.parent / f".{path.name}.waterflow-{os.getpid()}-{threading.get_ident()}.tmp"
        try:
            with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            try:
                if temporary.exists():
                    temporary.unlink()
            except OSError:
                pass

    def write_file(self, path: str, content: str) -> Dict[str, Any]:
        if not path:
            return _err("write_file requires a path")
        target = Path(os.path.expandvars(os.path.expanduser(str(path))))
        if not target.is_absolute():
            target = Path.cwd() / target
        assessment = classify_file_write(str(target))
        backup: Optional[str] = None

        if assessment.requires_confirmation:
            summary = (
                "Ember requests permission to write this file:\n\n"
                f"Path: {target}\n"
                f"Content size: {len(str(content or ''))} chars\n"
                f"Reasons: {'; '.join(assessment.reasons)}\n\n"
                "A timestamped backup of the current file will be created first."
            )
            approved, _status = self._confirm(summary)
            if not approved:
                return _err(
                    "File write denied by safety confirmation.",
                    denied=True,
                    confirmation_denied=True,
                    safety=assessment.to_dict(),
                )
            if target.is_file():
                try:
                    backup = self._backup_existing_file(target)
                except Exception as exc:  # noqa: BLE001
                    return _err(f"Refusing to overwrite without a backup: {exc}", safety=assessment.to_dict())

        try:
            self._atomic_write_text(target, str(content or ""))
            return _ok(
                f"Wrote {len(str(content or ''))} chars to {target}",
                path=str(target),
                backup=backup,
                overwritten=bool(backup),
                safety=assessment.to_dict(),
            )
        except Exception as exc:  # noqa: BLE001
            return _err(f"write_file failed: {exc}", safety=assessment.to_dict())

    def read_file(self, path: str, max_chars: int = 20000) -> Dict[str, Any]:
        if not path:
            return _err("read_file requires a path")
        target = Path(os.path.expandvars(os.path.expanduser(str(path))))
        if not target.is_file():
            return _err(f"File not found: {path}")
        try:
            limit = max(0, int(max_chars))
            with open(target, "r", encoding="utf-8", errors="replace") as handle:
                data = handle.read(limit)
            truncated = target.stat().st_size > limit
            return _ok(
                data + ("\n...[truncated]" if truncated else ""),
                path=str(target),
                truncated=truncated,
            )
        except Exception as exc:  # noqa: BLE001
            return _err(f"read_file failed: {exc}")

    # ------------------------------------------------------------------ #
    # Notes
    # ------------------------------------------------------------------ #
    def _notes_file(self) -> Path:
        if self.notes_dir:
            return Path(self.notes_dir) / "notes.txt"
        base = Path(self.app_data_dir) if self.app_data_dir else _default_app_data_dir()
        return base / "notes" / "notes.txt"

    def create_note(self, text: str) -> Dict[str, Any]:
        value = str(text or "")
        if not value.strip():
            return _err("create_note requires text")
        if len(value) > 10000:
            return _err("create_note refuses text longer than 10000 characters.")
        if callable(self.on_create_note):
            try:
                result = self.on_create_note(value)
                if isinstance(result, dict) and result.get("ok") is False:
                    return _err(str(result.get("error") or "create_note callback failed."))
                if result is False:
                    return _err("create_note callback declined the note.")
                return _ok("Sticky note created on desktop")
            except Exception as exc:  # noqa: BLE001
                return _err(f"create_note (UI) failed: {exc}")
        try:
            path = self._notes_file()
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(f"- {time.strftime('%Y-%m-%d %H:%M')}: {value}\n")
            return _ok(f"Note saved to {path}", path=str(path))
        except Exception as exc:  # noqa: BLE001
            return _err(f"create_note failed: {exc}")

    # ------------------------------------------------------------------ #
    # Blender
    # ------------------------------------------------------------------ #
    def _find_blender(self) -> Optional[str]:
        candidates: List[str] = []
        if self.blender_path:
            candidates.append(str(self.blender_path))
        from shutil import which

        found = which("blender")
        if found:
            candidates.append(found)
        program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
        foundation = Path(program_files) / "Blender Foundation"
        try:
            for path in sorted(foundation.glob("Blender*/blender.exe"), reverse=True):
                candidates.append(str(path))
        except Exception:
            pass
        candidates.extend(
            [
                r"C:\Program Files\Blender Foundation\Blender\blender.exe",
                r"C:\Program Files\Blender Foundation\Blender 4.3\blender.exe",
                r"C:\Program Files\Blender Foundation\Blender 4.2\blender.exe",
                r"C:\Program Files\Blender Foundation\Blender 4.1\blender.exe",
                r"C:\Program Files\Blender Foundation\Blender 4.0\blender.exe",
            ]
        )
        for candidate in candidates:
            if candidate and os.path.isfile(candidate):
                return candidate
        return None

    def blender_run_script(self, script: str) -> Dict[str, Any]:
        value = str(script or "")
        if not value.strip():
            return _err("blender_run_script requires a script")
        if len(value) > 1_000_000:
            return _err("blender_run_script refuses scripts longer than 1,000,000 characters.")
        blender = self._find_blender()
        if not blender:
            return _err(
                "Blender executable not found. Install Blender, add blender.exe "
                "to PATH, or set its path in Settings (tools.blender_path).",
                blender_found=False,
            )
        handle, temp_name = tempfile.mkstemp(
            prefix="waterflow-blender-", suffix=".py", dir=tempfile.gettempdir()
        )
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as file_handle:
                file_handle.write(value)
            proc = subprocess.run(
                [blender, "--background", "--python", temp_name],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.blender_timeout_sec,
            )
            combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
            output = _truncate_output(combined.strip(), max(self.tool_output_max_chars, 4000))
            if proc.returncode != 0:
                return _err(
                    f"Blender exited with code {proc.returncode}",
                    output=output or "Blender produced no output.",
                    blender_found=True,
                    blender_path=blender,
                )
            return _ok(output or "(no output)", blender_found=True, blender_path=blender)
        except subprocess.TimeoutExpired:
            return _err(f"Blender script timed out ({self.blender_timeout_sec}s)")
        except Exception as exc:  # noqa: BLE001
            return _err(f"blender_run_script failed: {exc}")
        finally:
            try:
                os.remove(temp_name)
            except OSError:
                pass

    # ------------------------------------------------------------------ #
    # Observe helpers (compatibility/internal; not exposed to the model)
    # ------------------------------------------------------------------ #
    def observe_screen(self, max_elements: Optional[int] = None) -> Dict[str, Any]:
        observation = self._get_observer().observe(max_elements=max_elements)
        return _ok(
            _truncate_output(json.dumps(observation, ensure_ascii=False), 20000),
            observation=observation,
        )

    def capture_screenshot(self) -> Dict[str, Any]:
        observer = self._get_observer()
        output_path: Optional[str] = None
        if self.screenshots_dir:
            directory = Path(self.screenshots_dir)
            directory.mkdir(parents=True, exist_ok=True)
            output_path = str(
                directory / f"shot-{time.strftime('%Y%m%d-%H%M%S')}-{threading.get_ident()}.png"
            )
        path = observer.capture_screenshot(output_path=output_path)
        if not path:
            return _err("capture_screenshot failed: screenshot backend unavailable.")
        return _ok(f"Screenshot saved locally: {path}", path=path)

    def get_active_window_title(self) -> Dict[str, Any]:
        try:
            title = self._get_observer().get_active_window_title()
            return _ok(title or "(no active window)", title=title)
        except Exception as exc:  # noqa: BLE001
            return _err(f"get_active_window_title failed: {exc}")

    def list_windows(self) -> Dict[str, Any]:
        try:
            titles = self._get_observer().list_windows()
            return _ok("; ".join(titles), titles=titles)
        except Exception as exc:  # noqa: BLE001
            return _err(f"list_windows failed: {exc}")


# --------------------------------------------------------------------------- #
# Strict JSON argument parsing (kept name for compatibility; no regex fallback)
# --------------------------------------------------------------------------- #
def parse_args(argstr: str) -> Dict[str, Any]:
    """Parse a JSON object string strictly; raise ValueError if invalid."""

    text = str(argstr or "").strip()
    if not text:
        return {}
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("Tool arguments must be a JSON object.")
    return parsed
