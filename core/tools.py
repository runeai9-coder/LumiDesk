"""
core/tools.py
==============
The compact, Windows-only tool set Ember can call. Every tool returns a dict:

    {"ok": bool, "output": <str>, "error": <str|None>}

Tools:
  open_app(name_or_path)            launch an app / open a file
  open_url(url)                     open a URL in the default browser
  type_text(text)                   type keyboard text
  press_key(key)                    press a key or combo ("ctrl+s")
  click(x, y)                       click at screen coordinates
  run_shell(cmd, requires_confirmation=True)
  write_file(path, content)
  read_file(path)
  create_note(text)                 sticky note (UI) or notes file fallback
  blender_run_script(script)        run a bpy script via Blender CLI
  capture_screenshot()              local screenshot (never uploaded)
  get_active_window_title()         current foreground window title
  list_windows()                    open window titles

Safety gate: destructive/risky shell commands are confirmed via a `confirm`
callback before running. Without a wired UI the risky action is denied.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from typing import Callable, Dict, List, Optional

# Heavy / platform-specific imports are lazy so this module always imports.
# (mss, pyautogui, pygetwindow, webbrowser are imported inside the methods.)


COMMON_BLENDER_PATHS = [
    r"C:\Program Files\Blender Foundation\Blender\blender.exe",
    r"C:\Program Files\Blender Foundation\Blender 4.0\blender.exe",
    r"C:\Program Files\Blender Foundation\Blender 4.1\blender.exe",
    r"C:\Program Files\Blender Foundation\Blender 4.2\blender.exe",
    r"C:\Program Files\Blender Foundation\Blender 4.3\blender.exe",
]

# Substrings that mark a shell command as destructive / risky.
RISKY_SHELL_PATTERNS = [
    "del ", "rmdir", "rd ", "format ", "shutdown", "restart", "taskkill",
    "net user", "reg delete", "mkfs", ":(){", "diskpart", "rm -rf", "rm -r ",
    "curl ", "wget ", "> /dev/sd", "bcdedit", "takeown", "icacls",
]


def _ok(output: str = "", **extra) -> Dict:
    return {"ok": True, "output": output, "error": None, **extra}


def _err(error: str, output: str = "") -> Dict:
    return {"ok": False, "output": output, "error": error}


class ToolBox:
    def __init__(
        self,
        confirm: Optional[Callable[[str], bool]] = None,
        on_create_note: Optional[Callable[[str], None]] = None,
        blender_path: Optional[str] = None,
        notes_dir: str = "notes",
        screenshots_dir: str = "screenshots",
    ):
        self.confirm = confirm            # callable(text) -> bool
        self.on_create_note = on_create_note
        self.blender_path = blender_path
        self.notes_dir = notes_dir
        self.screenshots_dir = screenshots_dir

    # ------------------------------------------------------------------ #
    # Dispatch
    # ------------------------------------------------------------------ #
    def dispatch(self, name: str, **kwargs) -> Dict:
        fn = getattr(self, name, None)
        if not callable(fn):
            return _err(f"Unknown tool: {name}")
        try:
            return fn(**kwargs)
        except TypeError as exc:
            return _err(f"Bad arguments for '{name}': {exc}")
        except Exception as exc:  # noqa: BLE001 - never let a tool crash the loop
            return _err(f"Tool '{name}' failed: {exc}")

    # ------------------------------------------------------------------ #
    # Safety gate
    # ------------------------------------------------------------------ #
    def _needs_confirm(self, cmd: str) -> bool:
        low = (cmd or "").lower()
        return any(p in low for p in RISKY_SHELL_PATTERNS)

    def _confirm(self, text: str) -> bool:
        if callable(self.confirm):
            try:
                return bool(self.confirm(text))
            except Exception:
                return False
        # No UI wired: deny risky actions by default.
        return False

    # ------------------------------------------------------------------ #
    # App / URL
    # ------------------------------------------------------------------ #
    def open_app(self, name_or_path: str) -> Dict:
        p = (name_or_path or "").strip()
        if not p:
            return _err("open_app requires a name or path")
        try:
            if os.path.isfile(p):
                os.startfile(p)  # type: ignore[attr-defined]  (Windows only)
                return _ok(f"Opened file: {p}")
            # Treat as a program/command name.
            subprocess.Popen(["cmd", "/c", "start", "/min", "", p], shell=False)
            return _ok(f"Launched: {p}")
        except Exception as exc:  # noqa: BLE001
            return _err(f"open_app failed: {exc}")

    def open_url(self, url: str) -> Dict:
        if not url:
            return _err("open_url requires a url")
        try:
            import webbrowser
            webbrowser.open(url)
            return _ok(f"Opened URL: {url}")
        except Exception as exc:  # noqa: BLE001
            return _err(f"open_url failed: {exc}")

    # ------------------------------------------------------------------ #
    # Input simulation
    # ------------------------------------------------------------------ #
    def type_text(self, text: str) -> Dict:
        if text is None:
            return _err("type_text requires text")
        try:
            import pyautogui
            pyautogui.write(str(text), interval=0.02)
            return _ok(f"Typed {len(str(text))} chars")
        except Exception as exc:  # noqa: BLE001
            return _err(f"type_text failed: {exc}")

    def press_key(self, key: str) -> Dict:
        if not key:
            return _err("press_key requires a key")
        try:
            import pyautogui
            if "+" in key:
                parts = [k.strip().lower() for k in key.split("+")]
                pyautogui.hotkey(*parts)
            else:
                pyautogui.press(key.strip().lower())
            return _ok(f"Pressed: {key}")
        except Exception as exc:  # noqa: BLE001
            return _err(f"press_key failed: {exc}")

    def click(self, x, y) -> Dict:
        try:
            import pyautogui
            pyautogui.click(int(x), int(y))
            return _ok(f"Clicked at ({int(x)}, {int(y)})")
        except Exception as exc:  # noqa: BLE001
            return _err(f"click failed: {exc}")

    # ------------------------------------------------------------------ #
    # Shell
    # ------------------------------------------------------------------ #
    def run_shell(self, cmd: str, requires_confirmation: bool = True) -> Dict:
        if not cmd:
            return _err("run_shell requires a command")
        risky = self._needs_confirm(cmd)
        if risky and requires_confirmation:
            approved = self._confirm(
                f"Ember wants to run this potentially destructive command:\n{cmd}"
            )
            if not approved:
                return _err("Command denied by safety gate", output="DENIED")
        try:
            proc = subprocess.run(
                cmd,
                shell=True,
                capture_output=True,
                text=True,
                timeout=120,
            )
            out = (proc.stdout or "") + (proc.stderr or "")
            if proc.returncode != 0:
                return _err(
                    f"Command exited with code {proc.returncode}",
                    output=out[:4000],
                )
            return _ok(out[:4000] or "(no output)")
        except subprocess.TimeoutExpired:
            return _err("Command timed out (120s)")
        except Exception as exc:  # noqa: BLE001
            return _err(f"run_shell failed: {exc}")

    # ------------------------------------------------------------------ #
    # Files
    # ------------------------------------------------------------------ #
    def write_file(self, path: str, content: str) -> Dict:
        if not path:
            return _err("write_file requires a path")
        try:
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(content or "")
            return _ok(f"Wrote {len(content or '')} chars to {path}")
        except Exception as exc:  # noqa: BLE001
            return _err(f"write_file failed: {exc}")

    def read_file(self, path: str, max_chars: int = 20000) -> Dict:
        if not path or not os.path.isfile(path):
            return _err(f"File not found: {path}")
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                data = fh.read(max_chars)
            truncated = os.path.getsize(path) > max_chars
            return _ok(data + ("\n...[truncated]" if truncated else ""))
        except Exception as exc:  # noqa: BLE001
            return _err(f"read_file failed: {exc}")

    # ------------------------------------------------------------------ #
    # Notes
    # ------------------------------------------------------------------ #
    def create_note(self, text: str) -> Dict:
        if not text:
            return _err("create_note requires text")
        if callable(self.on_create_note):
            try:
                self.on_create_note(str(text))
                return _ok("Sticky note created on desktop")
            except Exception as exc:  # noqa: BLE001
                return _err(f"create_note (UI) failed: {exc}")
        # Fallback: persist to a notes file when no UI is connected.
        try:
            os.makedirs(self.notes_dir, exist_ok=True)
            path = os.path.join(self.notes_dir, "notes.txt")
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(f"- {time.strftime('%Y-%m-%d %H:%M')}: {text}\n")
            return _ok(f"Note saved to {path} (UI note window not connected)")
        except Exception as exc:  # noqa: BLE001
            return _err(f"create_note failed: {exc}")

    # ------------------------------------------------------------------ #
    # Blender
    # ------------------------------------------------------------------ #
    def _find_blender(self) -> Optional[str]:
        if self.blender_path and os.path.isfile(self.blender_path):
            return self.blender_path
        from shutil import which
        found = which("blender")
        if found:
            return found
        for c in COMMON_BLENDER_PATHS:
            if os.path.isfile(c):
                return c
        return None

    def blender_run_script(self, script: str) -> Dict:
        if not script:
            return _err("blender_run_script requires a script")
        blender = self._find_blender()
        if not blender:
            return _err(
                "Blender executable not found. Install Blender or set "
                "ToolBox(blender_path=...)."
            )
        tmp = os.path.join(tempfile.gettempdir(), f"ember_blender_{int(time.time())}.py")
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(script)
            proc = subprocess.run(
                [blender, "--background", "--python", tmp],
                capture_output=True,
                text=True,
                timeout=300,
            )
            out = (proc.stdout or "") + (proc.stderr or "")
            if proc.returncode != 0:
                return _err(f"Blender exited with code {proc.returncode}", output=out[-4000:])
            return _ok(out[-4000:] or "(no output)")
        except subprocess.TimeoutExpired:
            return _err("Blender script timed out (300s)")
        except Exception as exc:  # noqa: BLE001
            return _err(f"blender_run_script failed: {exc}")
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass

    # ------------------------------------------------------------------ #
    # Observe
    # ------------------------------------------------------------------ #
    def capture_screenshot(self) -> Dict:
        try:
            import mss
            from mss.tools import to_png
            os.makedirs(self.screenshots_dir, exist_ok=True)
            path = os.path.join(
                self.screenshots_dir, f"shot_{int(time.time())}.png"
            )
            with mss.mss() as sct:
                mon = sct.monitors[1]  # primary monitor
                img = sct.grab(mon)
                to_png(img.rgb, img.size, output=path)
            return _ok(f"Screenshot saved: {path}", path=path,
                       width=img.size[0], height=img.size[1])
        except Exception as exc:  # noqa: BLE001
            return _err(f"capture_screenshot failed: {exc}")

    def get_active_window_title(self) -> Dict:
        try:
            import pygetwindow as gw
            win = gw.getActiveWindow()
            title = win.title if win is not None else ""
            return _ok(title or "(no active window)", title=title)
        except Exception as exc:  # noqa: BLE001
            return _err(f"get_active_window_title failed: {exc}")

    def list_windows(self) -> Dict:
        try:
            import pygetwindow as gw
            titles = [t for t in gw.getAllTitles() if t.strip()]
            return _ok("; ".join(titles), titles=titles)
        except Exception as exc:  # noqa: BLE001
            return _err(f"list_windows failed: {exc}")


# ---------------------------------------------------------------------- #
# Tool manifest (used by the agent prompt)
# ---------------------------------------------------------------------- #
TOOL_SPEC = (
    "Tools you may CALL (name + args):\n"
    "  open_app(name_or_path)\n"
    "  open_url(url)\n"
    "  type_text(text)\n"
    "  press_key(key)            # e.g. 'enter', 'ctrl+s'\n"
    "  click(x, y)               # screen pixels\n"
    "  run_shell(cmd, requires_confirmation=True)\n"
    "  write_file(path, content)\n"
    "  read_file(path)\n"
    "  create_note(text)\n"
    "  blender_run_script(script)\n"
    "  capture_screenshot()\n"
    "  get_active_window_title()\n"
    "  list_windows()\n"
)


def parse_args(argstr: str) -> Dict:
    """Parse a CALL arg string: prefer JSON, fall back to key=\"val\" parsing."""
    argstr = (argstr or "").strip()
    if not argstr:
        return {}
    try:
        data = json.loads(argstr)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    args: Dict = {}
    for m in re.finditer(r'(\w+)\s*=\s*"([^"]*)"', argstr):
        args[m.group(1)] = m.group(2)
    for m in re.finditer(r"(\w+)\s*=\s*'([^']*)'", argstr):
        args.setdefault(m.group(1), m.group(2))
    return args
